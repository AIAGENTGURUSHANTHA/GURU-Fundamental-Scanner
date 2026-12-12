"""Bullish candlestick scanner data: today's vs yesterday's candle for each symbol, and the three pattern flags.

Source order (same philosophy as every other tab - NSE's own numbers first):
  1. NSE MCP daily history: official, unadjusted OHLC of the last ~22 sessions (one session serves every symbol).
  2. Yahoo Finance `.NS` daily bars, only for symbols the MCP does not know. If Yahoo is a session behind, NSE's
     official latest bar is appended (src/data/last_session.py), so the Trading Day is never silently stale.

"Today" is the latest completed session on or before the Reference Date; "yesterday" is the session before it
(the Apps Script used the last two rows of GOOGLEFINANCE the same way).
"""
from datetime import date, datetime
from typing import Dict, List, Optional

import pandas as pd

from src.data import candle_patterns as cp

_MIN_SESSIONS = 2
_NO_DATA = "No candle data from NSE or Yahoo Finance. Verify the NSE symbol."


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
    def fetch_many(self, symbols: List[str], ref_date: Optional[date] = None, use_yahoo: bool = True) -> List[dict]:
        """One result dict per symbol, in the order given (duplicates removed)."""
        syms = list(dict.fromkeys(s for s in (clean_symbol(x) for x in symbols) if s))
        if not syms:
            return []
        ref = ref_date or datetime.now().date()

        frames: Dict[str, pd.DataFrame] = {}
        source: Dict[str, str] = {}
        try:
            from src.data.nse_mcp import fetch_recent_ohlc
            for sym, df in fetch_recent_ohlc(syms, ref).items():
                if self._usable(df, ref):
                    frames[sym], source[sym] = df, "NSE MCP"
        except Exception:
            pass

        missing = [s for s in syms if s not in frames]
        if missing and use_yahoo:
            for sym, df in self._yahoo_frames(missing, ref).items():
                if self._usable(df, ref):
                    frames[sym], source[sym] = df, "Yahoo Finance"

        return [self.build_record(i, sym, frames.get(sym), ref, source.get(sym, "")) for i, sym in enumerate(syms, start=1)]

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
                "data_source": source, "error": None, "fetched_at": datetime.utcnow().isoformat()}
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
        flags = cp.evaluate(po, pc, to, tc)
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
                            out[sym] = last_session.patch_history(sym, df, ref)   # add NSE's official latest bar if behind
                    except Exception:
                        continue
        except Exception:
            pass
        return out
