"""Fetch 124-session closing-price averages for NSE-listed ETFs."""

from datetime import date, datetime, timedelta
import logging
from typing import Any

import pandas as pd
import yfinance as yf

from src.data import last_session as _last_session
from src.data.etf_magic_sip import calculate_dma124
from src.data.price_adjust import repair_unadjusted

_LOGGER = logging.getLogger(__name__)
_DMA_PERIOD = 124
_HISTORY_DAYS = 280


class ETFMagicSIPFetcher:
    """Fetch NSE historical closes and calculate the 124-session SMA."""

    def fetch(self, symbol: str, ref_date: date | None = None,
              company_code: str = "", official_history: pd.DataFrame | None = None) -> dict[str, Any]:
        """`official_history`: this symbol's daily candles from the NSE MCP (split / bonus adjusted), when the caller already
        loaded them - the same history GURU ETF SHOP uses, so both tabs show the same 124 DMA."""
        sym = symbol.strip().upper()
        as_of = ref_date or date.today()
        nse_error = ""
        history: pd.DataFrame | None = None
        source = ""
        nse_label = "NSE India"

        try:
            if official_history is not None and len(official_history["Close"].dropna()) >= _DMA_PERIOD:
                history = official_history[official_history.index.date <= as_of]
                nse_label = "NSE MCP"
            else:
                history = self._fetch_nse_history(sym, as_of)
                nse_label = "NSE India"
            if history is not None and len(history["Close"].dropna()) >= _DMA_PERIOD:
                # Check if yfinance has more recent data than NSE (NSE can lag by 1 day)
                nse_last = str(history.index[-1].date()) if len(history) else ""
                if nse_last and nse_last < str(as_of):
                    try:
                        yf_hist = self._fetch_yfinance_history(sym, as_of)
                        yf_last = str(yf_hist.index[-1].date()) if len(yf_hist) else ""
                        if yf_last > nse_last and len(yf_hist["Close"].dropna()) >= _DMA_PERIOD:
                            history = yf_hist
                            source = "Yahoo Finance (NSE)"
                        else:
                            source = nse_label
                    except Exception:
                        source = nse_label
                else:
                    source = nse_label
            else:
                nse_error = "NSE history returned fewer than 124 closing prices."
                history = None
        except Exception as exc:
            nse_error = str(exc)

        if history is None:
            try:
                history = self._fetch_yfinance_history(sym, as_of)
                source = "Yahoo Finance (NSE)"
            except Exception as exc:
                history = None
                fallback_error = str(exc)
            else:
                fallback_error = ""
        else:
            fallback_error = ""

        if history is not None and "Close" in history:
            # NSE history / Yahoo can end a session early; add NSE's official latest close
            history = _last_session.patch_history(sym, history, as_of)

        closes = (
            history["Close"].dropna()
            if history is not None and "Close" in history
            else pd.Series(dtype=float)
        )
        if len(closes) < _DMA_PERIOD:
            error = (
                "Could not load at least 124 daily closing prices."
                + (f" NSE: {nse_error}" if nse_error else "")
                + (f" Yahoo Finance: {fallback_error}" if fallback_error else "")
            )
            result = {
                "symbol": sym,
                "dma124": None,
                "history_close": None,
                "history_prev_close": None,
                "ref_date": "",
                "history_source": source,
                "company_code": company_code.strip(),
                "error": error,
            }
        else:
            recent = closes.tail(_DMA_PERIOD)
            result = {
                "symbol": sym,
                "dma124": calculate_dma124(recent),
                "history_close": round(float(closes.iloc[-1]), 2),
                "history_prev_close": (
                    round(float(closes.iloc[-2]), 2) if len(closes) > 1 else None
                ),
                "ref_date": str(pd.Timestamp(closes.index[-1]).date()),
                "history_source": source,
                "company_code": company_code.strip(),
                "error": None,
            }

        if not result["company_code"]:
            result["company_code"] = self._fetch_nse_company_code(sym)
        result["fetched_at"] = datetime.utcnow().isoformat()
        return result

    @staticmethod
    def _fetch_nse_history(symbol: str, ref_date: date) -> pd.DataFrame | None:
        from nsepython import equity_history

        start = ref_date - timedelta(days=_HISTORY_DAYS)
        frame = equity_history(
            symbol,
            "EQ",
            start.strftime("%d-%m-%Y"),
            ref_date.strftime("%d-%m-%Y"),
        )
        if frame is None or frame.empty:
            return None

        date_column = "CH_TIMESTAMP" if "CH_TIMESTAMP" in frame.columns else "Date"
        close_column = (
            "CH_CLOSING_PRICE" if "CH_CLOSING_PRICE" in frame.columns else "Close"
        )
        if date_column not in frame.columns or close_column not in frame.columns:
            return None

        history = pd.DataFrame({
            "Date": pd.to_datetime(frame[date_column], errors="coerce"),
            "Close": pd.to_numeric(frame[close_column], errors="coerce"),
        }).dropna()
        if history.empty:
            return None
        history = history.set_index("Date").sort_index()
        history = history[~history.index.duplicated(keep="last")]   # nsepython's chunks overlap: one row per session, or "the last 124 rows" covers fewer days
        history = repair_unadjusted(history, ("Close",))[0]     # PSUBANK: a 10:1 split made the 124 DMA 178.50 instead of ~86
        return history[history.index.date <= ref_date]

    @staticmethod
    def _fetch_yfinance_history(symbol: str, ref_date: date) -> pd.DataFrame:
        ticker = yf.Ticker(f"{symbol}.NS")
        start = ref_date - timedelta(days=365)
        history = ticker.history(
            start=str(start),
            end=str(ref_date + timedelta(days=1)),
            interval="1d",
            auto_adjust=False,
        )
        if history is None or history.empty or "Close" not in history.columns:
            raise ValueError("No historical prices returned.")
        if history.index.tz is not None:
            history.index = history.index.tz_localize(None)
        history = history.sort_index()
        return history[history.index.date <= ref_date]

    @staticmethod
    def _fetch_nse_company_code(symbol: str) -> str:
        try:
            from nsepython import nse_eq

            quote = nse_eq(symbol)
            info = quote.get("info") or {}
            return str(
                info.get("isin")
                or quote.get("isin")
                or quote.get("companyCode")
                or ""
            ).strip()
        except Exception as exc:
            _LOGGER.warning("Could not fetch NSE company code for %s: %s", symbol, exc)
            return ""
