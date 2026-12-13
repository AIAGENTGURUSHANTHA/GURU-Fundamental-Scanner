"""Heikin-Ashi EMA scanner data (the user's Google Apps Script, ported): for each symbol, the HA Close and EMA7/10/20/
22/50/100/200 of the latest completed session and the three signals (EMA7 x EMA22, HA Close above ALL EMAs, HA Close
just above / nearly crossing EMA7).

Source order (NSE's own numbers first, like every other tab):
  1. NSE MCP daily history, ~15 months, adjusted for splits / bonus issues. One MCP session serves every symbol, and
     NSE's quote API (52-week figures, company names) is fetched at the same time in a second thread.
  2. Yahoo Finance `.NS` daily bars, only for symbols the MCP does not know (NSE's official latest bar is appended
     when Yahoo is a session behind, src/data/last_session.py).
The table columns of the NIFTY50 Strategy (52W low/high, zone, previous-week high ...) come from the shared enrichment in
`BullishCandleFetcher._enrich`.
"""
import time
from datetime import date, datetime
from typing import Dict, List, Optional

import pandas as pd

from src.data.price_adjust import repair_unadjusted

from src.data import ha_ema
from src.scrapers.candle_fetcher import BullishCandleFetcher, _round, clean_symbol

HISTORY_DAYS = 460                     # same look-back as the Apps Script (HISTORY_DAYS)
_NO_DATA = "No candle data from NSE or Yahoo Finance. Verify the NSE symbol."


class HeikinAshiFetcher(BullishCandleFetcher):
    """Same interface as BullishCandleFetcher.fetch_many; one record per symbol."""
    history_days = HISTORY_DAYS               # subclasses (GURU ETF SHOP) need a different look-back / minimum
    min_bars = ha_ema.MIN_BARS

    def fetch_many(self, symbols: List[str], ref_date: Optional[date] = None, use_yahoo: bool = True,
                   enrich: bool = True) -> List[dict]:
        syms = list(dict.fromkeys(s for s in (clean_symbol(x) for x in symbols) if s))
        if not syms:
            return []
        ref = ref_date or datetime.now().date()
        official = self._start_official(syms, ref)            # NSE quote API in parallel with the history download

        frames: Dict[str, pd.DataFrame] = {}
        source: Dict[str, str] = {}
        for sym, df in self._mcp_history(syms, ref).items():
            frames[sym], source[sym] = df, "NSE MCP"
        mcp_error = ""
        try:
            from src.data import nse_mcp
            mcp_error = nse_mcp.LAST_ERROR
        except Exception:
            pass
        missing = [s for s in syms if s not in frames]
        if missing and use_yahoo:
            for sym, df in self._yahoo_history(missing, ref).items():
                if self._usable_history(df, ref):
                    frames[sym], source[sym] = df, "Yahoo Finance"

        records = [self.build_ha_record(i, sym, frames.get(sym), ref, source.get(sym, "")) for i, sym in enumerate(syms, 1)]
        if mcp_error:
            for r in records:
                if r["data_source"] == "Yahoo Finance":
                    r["note"] = f"NSE MCP did not answer ({mcp_error[:120]})"
        if enrich:
            self._enrich(records, ref, frames, official)
        return records

    # ── candles ─────────────────────────────────────────────────────────────────────────────────
    @classmethod
    def _usable_history(cls, df: Optional[pd.DataFrame], ref: date) -> bool:
        if df is None or df.empty:
            return False
        return int((pd.to_datetime(df.index).date <= ref).sum()) >= cls.min_bars

    def _mcp_history(self, syms: List[str], ref: date, passes: int = 3, pause: float = 3.0) -> Dict[str, pd.DataFrame]:
        out: Dict[str, pd.DataFrame] = {}
        try:
            from src.data import nse_mcp
            nse_mcp.LAST_ERROR = ""
            for n in range(passes):
                todo = [s for s in syms if s not in out]
                if not todo:
                    break
                for sym, df in nse_mcp.fetch_history_ohlc(todo, ref, days=self.history_days).items():
                    if self._usable_history(df, ref):
                        out[sym] = df
                missing = [s for s in syms if s not in out]
                if len(missing) <= max(1, len(syms) // 10) or n == passes - 1:
                    break
                if not out and n >= 1:                 # it answered nothing twice: down, not bursting - go to Yahoo now
                    break
                time.sleep(pause)
        except Exception:
            pass
        return out

    @staticmethod
    def _yahoo_history(symbols: List[str], ref: date) -> Dict[str, pd.DataFrame]:
        out: Dict[str, pd.DataFrame] = {}
        try:
            import yfinance as yf
            from src.data import last_session
            last_session.prefetch(symbols)             # NSE's official latest bar of every symbol in ONE call (not one call each)
            for i in range(0, len(symbols), 40):
                chunk = symbols[i:i + 40]
                raw = yf.download([f"{s}.NS" for s in chunk], period="2y", interval="1d", auto_adjust=False,
                                  group_by="ticker", progress=False, threads=True)
                if raw is None or raw.empty:
                    continue
                multi = isinstance(raw.columns, pd.MultiIndex)
                for sym in chunk:
                    try:
                        df = (raw[f"{sym}.NS"] if multi else raw).dropna(subset=["Close"])
                        if not df.empty:
                            df.index = pd.to_datetime(df.index)
                            if df.index.tz is not None:
                                df.index = df.index.tz_localize(None)
                            out[sym] = repair_unadjusted(last_session.patch_history(sym, df, ref))[0]
                    except Exception:
                        continue
        except Exception:
            pass
        return out

    # ── record building (pure) ──────────────────────────────────────────────────────────────────
    @staticmethod
    def _is_flagged(r: dict) -> bool:
        return bool(r.get("cross722") or r.get("crossall") or r.get("nearema7"))

    @staticmethod
    def build_ha_record(number: int, sym: str, df: Optional[pd.DataFrame], ref: date, source: str) -> dict:
        base = {"number": number, "symbol": sym, "company_name": "", "ref_date": "", "prev_date": "",
                "today_close": None, "prev_close": None, "pct_change": None,
                "ha_close": None, **{f"ema{p}": None for p in ha_ema.EMA_PERIODS},
                "sig_7_22": "NO DATA", "sig_all": "NO DATA", "sig_e7": "NO DATA", "gap_e7": None,
                "cross722": False, "crossall": False, "nearema7": False, "bars": 0,
                "week52_low": None, "week52_low_date": None, "week52_high": None, "week52_high_date": None, "zone": "—",
                "prev_week_high": None, "prev_week_high_date": None, "prev_week_high_rounded": None,
                "data_source": source, "error": None, "note": "", "fetched_at": datetime.utcnow().isoformat()}
        if df is None or df.empty:
            return {**base, "error": _NO_DATA}
        d = df.copy()
        d.index = pd.to_datetime(d.index)
        if getattr(d.index, "tz", None) is not None:
            d.index = d.index.tz_localize(None)
        d = d[d.index.date <= ref].dropna(subset=["Open", "High", "Low", "Close"]).sort_index()
        if len(d) < ha_ema.MIN_BARS:
            return {**base, "error": f"Fewer than {ha_ema.MIN_BARS} trading sessions on or before {ref} "
                                     f"({len(d)} found) — too little history for the EMAs."}
        res = ha_ema.analyze(d["Open"].tolist(), d["High"].tolist(), d["Low"].tolist(), d["Close"].tolist())
        last, prev = d.iloc[-1], d.iloc[-2]
        pc, tc = float(prev["Close"]), float(last["Close"])
        return {**base,
                "ref_date": str(d.index[-1].date()), "prev_date": str(d.index[-2].date()),
                "today_close": _round(tc), "prev_close": _round(pc),
                "pct_change": round((tc - pc) / pc * 100, 2) if pc else None,
                "ha_close": res["ha_close"], **{f"ema{p}": v for p, v in res["emas"].items()},
                "sig_7_22": res["sig_7_22"], "sig_all": res["sig_all"], "sig_e7": res["sig_e7"], "gap_e7": res["gap_e7"],
                "cross722": res["cross722"], "crossall": res["crossall"], "nearema7": res["nearema7"], "bars": len(d)}
