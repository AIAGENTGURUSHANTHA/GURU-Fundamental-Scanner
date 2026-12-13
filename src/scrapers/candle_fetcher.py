"""Bullish candlestick scanner data: today's vs yesterday's candle for each symbol, and the three pattern flags.

Source order (same philosophy as every other tab - NSE's own numbers first):
  1. NSE MCP daily history: official, unadjusted OHLC of the last ~22 sessions (one session serves every symbol).
  2. Yahoo Finance `.NS` daily bars, only for symbols the MCP does not know. If Yahoo is a session behind, NSE's
     official latest bar is appended (src/data/last_session.py), so the Trading Day is never silently stale.

"Today" is the latest completed session on or before the Reference Date; "yesterday" is the session before it
(the Apps Script used the last two rows of GOOGLEFINANCE the same way).
"""
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Dict, List, Optional

import pandas as pd

from src.data.price_adjust import repair_unadjusted

from src.data import candle_patterns as cp

_MIN_SESSIONS = 2
_NO_DATA = "No candle data from NSE or Yahoo Finance. Verify the NSE symbol."
_NAME_CACHE: Dict[str, str] = {}          # SYMBOL -> company name (Yahoo), kept for the life of the server


def clean_symbol(raw) -> str:
    """'nse:reliance' / ' RELIANCE.NS ' -> 'RELIANCE' (the Apps Script accepted both NSE: prefixed and bare tickers)."""
    s = str(raw or "").strip().upper()
    if ":" in s:
        s = s.split(":")[-1]
    if s.endswith(".NS"):
        s = s[:-3]
    return s.strip()


def _round(v) -> Optional[float]:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


class BullishCandleFetcher:
    """Fetches candles and evaluates Bullish Harami / Bullish Engulfing / Piercing Line for many symbols at once."""

    # ── public ──────────────────────────────────────────────────────────────────────────────────
    def fetch_many(self, symbols: List[str], ref_date: Optional[date] = None, use_yahoo: bool = True,
                   enrich: bool = True) -> List[dict]:
        """One result dict per symbol, in the order given (duplicates removed).

        `enrich` adds the NIFTY50-table columns (52-week low/high, zone, previous-week high, company name) from the same
        sources the Guru Magic BOX page uses."""
        syms = list(dict.fromkeys(s for s in (clean_symbol(x) for x in symbols) if s))
        if not syms:
            return []
        ref = ref_date or datetime.now().date()
        official = self._start_official(syms, ref)          # NSE quote API runs WHILE the candles download

        frames, source = {}, {}
        mcp_error = ""
        for sym, df in self._mcp_frames(syms, ref).items():
            frames[sym], source[sym] = df, "NSE MCP"
        try:
            from src.data import nse_mcp
            mcp_error = nse_mcp.LAST_ERROR
        except Exception:
            pass

        missing = [s for s in syms if s not in frames]
        if missing and use_yahoo:
            for sym, df in self._yahoo_frames(missing, ref).items():
                if self._usable(df, ref):
                    frames[sym], source[sym] = df, "Yahoo Finance"

        records = [self.build_record(i, sym, frames.get(sym), ref, source.get(sym, "")) for i, sym in enumerate(syms, start=1)]
        if mcp_error:                                   # say WHY Yahoo was used instead of NSE's own data
            for r in records:
                if r["data_source"] == "Yahoo Finance":
                    r["note"] = f"NSE MCP did not answer ({mcp_error[:120]})"
        if enrich:
            self._enrich(records, ref, frames, official)
        return records

    # ── NSE MCP candles, asked again when it errors in bursts ───────────────────────────────────
    def _mcp_frames(self, syms: List[str], ref: date, passes: int = 3, pause: float = 3.0) -> Dict[str, pd.DataFrame]:
        out: Dict[str, pd.DataFrame] = {}
        try:
            from src.data import nse_mcp
            nse_mcp.LAST_ERROR = ""
            for n in range(passes):
                todo = [s for s in syms if s not in out]
                if not todo:
                    break
                for sym, df in nse_mcp.fetch_recent_ohlc(todo, ref).items():
                    if self._usable(df, ref):
                        out[sym] = df
                missing = [s for s in syms if s not in out]
                if len(missing) <= max(1, len(syms) // 10) or n == passes - 1:   # a few unknown symbols: not worth waiting
                    break
                if not out and n >= 1:                 # it answered nothing twice: down, not bursting - go to Yahoo now
                    break
                time.sleep(pause)
        except Exception:
            pass
        return out

    # ── NIFTY50-table columns: 52-week figures, zone, previous-week high, company name ─────────────
    @staticmethod
    def _start_official(syms: List[str], ref: date):
        """Begin NSE's own 52-week figures (+ company names) in the background; None when the MCP era does not apply."""
        try:
            from src.data.nse_mcp import mcp_eligible
            from src.data.nse_quote import fetch_official_52w
            if not mcp_eligible(ref):
                return None
            pool = ThreadPoolExecutor(max_workers=1)
            fut = pool.submit(fetch_official_52w, list(syms))
            pool.shutdown(wait=False)
            return fut
        except Exception:
            return None

    @staticmethod
    def _is_flagged(r: dict) -> bool:
        return bool(r.get("harami") or r.get("engulfing") or r.get("piercing"))

    def _enrich(self, records: List[dict], ref: date, frames: Optional[Dict[str, pd.DataFrame]] = None,
                official_future=None) -> None:
        ok = [r for r in records if not r.get("error")]
        if not ok:
            return
        frames = frames or {}
        syms = [r["symbol"] for r in ok]
        bundle: Dict[str, dict] = {}
        official: Dict[str, dict] = {}
        try:
            from src.data.nse_mcp import fetch_darvas_bundle, mcp_eligible, today_ist
            from src.data.nse_quote import fetch_official_52w
            if mcp_eligible(ref):                       # the MCP serves the latest completed session only
                official = official_future.result() if official_future is not None else fetch_official_52w(syms)
                for n in range(3):                      # the MCP errors in bursts: ask again for the ones it skipped
                    todo = [s for s in syms if s not in bundle]
                    if not todo:
                        break
                    if n:
                        if not bundle and n >= 2:       # nothing at all twice: it is down, not bursting
                            break
                        time.sleep(3.0)
                    bundle.update(fetch_darvas_bundle(todo, today_ist(), official=official))
        except Exception:
            pass
        for r in ok:
            b = bundle.get(r["symbol"])
            if b and b.get("ref_date") == r["ref_date"]:
                vals = {k: b.get(k) for k in ("week52_low", "week52_low_date", "week52_high", "week52_high_date",
                                              "prev_week_high", "prev_week_high_date", "prev_week_high_rounded")}
            else:                                        # the MCP never answered: build the same columns from what we hold
                vals = self._fallback_columns(r, official.get(r["symbol"]), frames.get(r["symbol"]))
            r.update(vals)
            hd, ld = r["week52_high_date"] or "", r["week52_low_date"] or ""
            r["zone"] = ("🟢 Green" if ld > hd else "🔴 Red") if (hd and ld) else "—"   # same rule as the Guru Magic tables
        for r in ok:                                     # NSE's own company name (no Yahoo needed)
            nm = (official.get(r["symbol"]) or {}).get("company_name")
            if nm:
                r["company_name"] = nm
        flagged = [r for r in ok if self._is_flagged(r) and not r["company_name"]]
        if flagged:                                      # Yahoo only for flagged stocks NSE gave no name for (Yahoo is slow)
            names = self._company_names([r["symbol"] for r in flagged])
            for r in flagged:
                r["company_name"] = names.get(r["symbol"], "")

    @staticmethod
    def _fallback_columns(rec: dict, off: Optional[dict], df: Optional[pd.DataFrame]) -> dict:
        """52-week figures from NSE's quote API and the previous-week high from the candles already fetched."""
        out = {"week52_low": None, "week52_low_date": None, "week52_high": None, "week52_high_date": None,
               "prev_week_high": None, "prev_week_high_date": None, "prev_week_high_rounded": None}
        if off and (not off.get("trade_date") or off["trade_date"] == rec.get("ref_date")):   # never mix two sessions
            out.update({k: off.get(k) for k in ("week52_low", "week52_low_date", "week52_high", "week52_high_date")})
        if df is not None and not df.empty and rec.get("ref_date"):
            try:
                from src.data.weeks import scan_week_bounds
                mon, fri = scan_week_bounds(date.fromisoformat(rec["ref_date"]))
                d = df.copy()
                d.index = pd.to_datetime(d.index)
                if getattr(d.index, "tz", None) is not None:
                    d.index = d.index.tz_localize(None)
                d = d[(d.index.date >= mon) & (d.index.date <= fri)].dropna(subset=["High"])
                if not d.empty:
                    hi = float(d["High"].max())
                    out["prev_week_high"] = round(hi, 2)
                    out["prev_week_high_date"] = str(d["High"].idxmax().date())
                    out["prev_week_high_rounded"] = math.ceil(hi)
            except Exception:
                pass
        return out

    @staticmethod
    def _company_names(symbols: List[str]) -> Dict[str, str]:
        todo = [s for s in symbols if s not in _NAME_CACHE]

        def one(sym: str):
            name = ""
            try:
                import yfinance as yf
                t = yf.Ticker(f"{sym}.NS")
                try:
                    fi = t.fast_info
                    for attr in ("long_name", "longName", "short_name", "shortName"):
                        name = str(getattr(fi, attr, "") or "")
                        if name:
                            break
                except Exception:
                    name = ""
                if not name:
                    info = t.info or {}
                    name = str(info.get("longName") or info.get("shortName") or "")
            except Exception:
                name = ""
            return sym, name or sym

        if todo:
            with ThreadPoolExecutor(max_workers=8) as ex:
                for sym, name in ex.map(one, todo):
                    _NAME_CACHE[sym] = name
        return {s: _NAME_CACHE.get(s, s) for s in symbols}

    # ── record building (pure) ──────────────────────────────────────────────────────────────────
    @staticmethod
    def _usable(df: Optional[pd.DataFrame], ref: date) -> bool:
        if df is None or df.empty:
            return False
        idx = pd.to_datetime(df.index)
        return int((idx.date <= ref).sum()) >= _MIN_SESSIONS

    @staticmethod
    def build_record(number: int, sym: str, df: Optional[pd.DataFrame], ref: date, source: str) -> dict:
        base = {"number": number, "symbol": sym, "company_name": "", "ref_date": "", "prev_date": "",
                "today_open": None, "today_high": None, "today_low": None, "today_close": None,
                "prev_open": None, "prev_close": None, "pct_change": None, "body_ratio": None,
                "harami": False, "engulfing": False, "piercing": False,
                "week52_low": None, "week52_low_date": None, "week52_high": None, "week52_high_date": None, "zone": "—",
                "prev_week_high": None, "prev_week_high_date": None, "prev_week_high_rounded": None,
                "data_source": source, "error": None, "note": "", "fetched_at": datetime.utcnow().isoformat()}
        if df is None or df.empty:
            return {**base, "error": _NO_DATA}
        d = df.copy()
        d.index = pd.to_datetime(d.index)
        if getattr(d.index, "tz", None) is not None:
            d.index = d.index.tz_localize(None)
        d = d[(d.index.date <= ref)].dropna(subset=["Open", "Close"]).sort_index()
        if len(d) < _MIN_SESSIONS:
            return {**base, "error": f"Fewer than {_MIN_SESSIONS} trading sessions on or before {ref}."}
        prev, today = d.iloc[-2], d.iloc[-1]
        po, pc, to, tc = (float(x) for x in (prev["Open"], prev["Close"], today["Open"], today["Close"]))
        flags = cp.evaluate(po, pc, to, tc, _round(prev.get("High")), _round(prev.get("Low")))
        return {**base,
                "ref_date": str(d.index[-1].date()), "prev_date": str(d.index[-2].date()),
                "today_open": _round(to), "today_high": _round(today.get("High")), "today_low": _round(today.get("Low")),
                "today_close": _round(tc), "prev_open": _round(po), "prev_close": _round(pc),
                "pct_change": _round((tc - pc) / pc * 100) if pc else None,
                "body_ratio": cp.body_ratio(po, pc, to, tc), **flags}

    # ── Yahoo fallback ──────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _yahoo_frames(symbols: List[str], ref: date) -> Dict[str, pd.DataFrame]:
        out: Dict[str, pd.DataFrame] = {}
        try:
            import yfinance as yf
            from src.data import last_session
            last_session.prefetch(symbols)             # NSE's official latest bar of every symbol in ONE call (not one call each)
            for i in range(0, len(symbols), 40):                      # one request per 40 symbols
                chunk = symbols[i:i + 40]
                raw = yf.download([f"{s}.NS" for s in chunk], period="1mo", interval="1d", auto_adjust=False,
                                  group_by="ticker", progress=False, threads=True)
                if raw is None or raw.empty:
                    continue
                multi = isinstance(raw.columns, pd.MultiIndex)
                for sym in chunk:
                    try:
                        df = raw[f"{sym}.NS"] if multi else raw
                        df = df.dropna(subset=["Close"])
                        if not df.empty:
                            df.index = pd.to_datetime(df.index)
                            if df.index.tz is not None:
                                df.index = df.index.tz_localize(None)
                            out[sym] = repair_unadjusted(last_session.patch_history(sym, df, ref))[0]   # add NSE's official latest bar if behind
                    except Exception:
                        continue
        except Exception:
            pass
        return out
