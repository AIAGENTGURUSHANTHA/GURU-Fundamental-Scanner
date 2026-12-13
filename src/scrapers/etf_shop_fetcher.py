"""GURU ETF SHOP data: for each ETF the CMP, 20 DMA, 124 DMA and the 52-week high / low (with dates).

Everything is fetched in parallel and NSE's own numbers come first:
  * NSE MCP daily history (~13 months, one MCP session for every ETF) -> closes for the 20 / 124 DMA and the CMP
  * NSE quote API (in a second thread, at the same time) -> the official 52-week high / low with dates and the company name
  * Yahoo Finance `.NS` bars only for ETFs the MCP could not answer (NSE's official latest bar is appended when Yahoo is
    a session behind, src/data/last_session.py)
The 52-week figures fall back to the history window (NSE's own rule: same calendar date a year back, later date wins ties)
when the quote API did not answer. The live-price overlay (market hours) is applied by the page, like the other ETF tabs.
"""
from datetime import date, datetime
from typing import Callable, Dict, List, Optional

import pandas as pd

from src.data import etf_shop as E
from src.data.price_adjust import repair_unadjusted
from src.scrapers.candle_fetcher import clean_symbol
from src.scrapers.ha_fetcher import HeikinAshiFetcher

_NO_DATA = "No price history from NSE or Yahoo Finance. Verify the NSE symbol."


class ETFShopFetcher(HeikinAshiFetcher):
    history_days = 400                       # 52 weeks + a margin; the 124 DMA needs ~6 months
    min_bars = E.DMA_SHORT                   # an ETF younger than 124 sessions still gets its 20 DMA, just no SRTV

    def fetch_many(self, symbols: List[str], ref_date: Optional[date] = None, use_yahoo: bool = True,
                   enrich: bool = True, price_provider: Optional[Callable[[List[str]], dict]] = None,
                   market_open: bool = False) -> List[dict]:
        syms = list(dict.fromkeys(s for s in (clean_symbol(x) for x in symbols) if s))
        if not syms:
            return []
        ref = ref_date or datetime.now().date()
        official = self._start_official(syms, ref)            # NSE quote API: 52-week figures + names, in parallel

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

        short = [s for s in syms if s not in frames or len(frames[s].dropna(subset=["Close"])) < E.DMA_LONG]
        short = [s for s in short if source.get(s) != "NSE MCP"]          # the MCP's history is complete: a short one is a young ETF
        if short and use_yahoo:
            for sym, df in self._nse_website_history(short, ref).items():
                if len(df) > len(frames.get(sym, ())):                   # only when it knows MORE than what we have
                    frames[sym], source[sym] = df, "NSE India"

        off: Dict[str, dict] = {}
        if official is not None:
            try:
                off = official.result() or {}
            except Exception:
                off = {}
        records = [self.build_etf_record(i, sym, frames.get(sym), ref, source.get(sym, ""), off.get(sym))
                   for i, sym in enumerate(syms, 1)]
        if mcp_error:
            for r in records:
                if r["data_source"] == "Yahoo Finance":
                    r["note"] = f"NSE MCP did not answer ({mcp_error[:120]})"
        if price_provider is not None:                         # the page's live-price layer (same one the other ETF tabs use)
            try:
                self.apply_live_prices(records, price_provider([r["symbol"] for r in records if not r["error"]]), market_open)
            except Exception:
                pass                                           # the closing prices are already in place
        return records

    @staticmethod
    def _price_day(lp: dict) -> Optional[date]:
        t = str((lp or {}).get("time") or "").strip()
        for fmt, n in (("%d-%b-%Y %H:%M:%S", 20), ("%d-%b-%Y", 11)):
            try:
                return datetime.strptime(t[:n], fmt).date()
            except ValueError:
                continue
        return None

    @classmethod
    def apply_live_prices(cls, rows: List[dict], prices: dict, market_open: bool) -> None:
        """Put NSE's live price (market hours) / official close on each row like the other ETF tabs do: the CMP and the day it
        belongs to change, the DMAs stay those of the closing history. A price older than the history never replaces it."""
        for r in rows:
            lp = (prices or {}).get(r.get("symbol"))
            if not lp or r.get("error") or not lp.get("price"):
                continue
            day = cls._price_day(lp)
            if day is not None and str(day) < (r.get("ref_date") or ""):
                continue
            r["cmp"] = round(float(lp["price"]), 2)
            if day is not None:
                r["ref_date"] = str(day)
            if lp.get("prev_close"):
                r["prev_close"] = round(float(lp["prev_close"]), 2)
            r["price_source"] = "NSE Live" if market_open else "NSE Close"
            r["nse_live_time"] = lp.get("time")

    # ── NSE website history (nsepython): the second source when the MCP is down and Yahoo has only part of an ETF ─────────────
    @staticmethod
    def _nse_one(sym: str, ref: date) -> Optional[pd.DataFrame]:
        from datetime import timedelta
        from nsepython import equity_history
        start = ref - timedelta(days=400)
        raw = equity_history(sym, "EQ", start.strftime("%d-%m-%Y"), ref.strftime("%d-%m-%Y"))
        if raw is None or raw.empty:
            return None
        col = lambda *names: next((raw[n] for n in names if n in raw.columns), None)
        close = pd.to_numeric(col("CH_CLOSING_PRICE", "Close"), errors="coerce")
        df = pd.DataFrame({
            "Open": pd.to_numeric(col("CH_OPENING_PRICE", "Open"), errors="coerce"),
            "High": pd.to_numeric(col("CH_TRADE_HIGH_PRICE", "High"), errors="coerce"),
            "Low": pd.to_numeric(col("CH_TRADE_LOW_PRICE", "Low"), errors="coerce"),
            "Close": close,
            "Volume": pd.to_numeric(col("CH_TOT_TRADED_QTY", "Volume"), errors="coerce"),
        })
        df.index = pd.to_datetime(raw[next(c for c in ("CH_TIMESTAMP", "Date") if c in raw.columns)], errors="coerce")
        df = df[df.index.notna()].dropna(subset=["Close"]).sort_index()
        df = df[~df.index.duplicated(keep="last")]                        # nsepython's chunks overlap: one row per session
        df = df[df.index.date <= ref]
        return repair_unadjusted(df)[0] if not df.empty else None

    @classmethod
    def _nse_website_history(cls, symbols: List[str], ref: date, workers: int = 6, budget: float = 150.0) -> Dict[str, pd.DataFrame]:
        """{symbol: OHLC history} from NSE's website API for `symbols`, in parallel, within a time budget. Never raises."""
        import concurrent.futures as cf
        out: Dict[str, pd.DataFrame] = {}
        if not symbols:
            return out
        pool = cf.ThreadPoolExecutor(max_workers=workers)
        futs = {pool.submit(cls._nse_one, s, ref): s for s in symbols}
        try:
            for fut in cf.as_completed(futs, timeout=budget):
                try:
                    df = fut.result()
                except Exception:
                    continue
                if df is not None and len(df):
                    out[futs[fut]] = df
        except Exception:                                                 # budget used up: keep what arrived
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return out

    # ── record building (pure) ──────────────────────────────────────────────────────────────────
    @staticmethod
    def build_etf_record(number: int, sym: str, df: Optional[pd.DataFrame], ref: date, source: str,
                         official: Optional[dict] = None) -> dict:
        base = {"number": number, "symbol": sym, "nse_code": f"NSE:{sym}",
                "underlying": E.UNDERLYING.get(sym) or (official or {}).get("company_name") or sym,
                "ref_date": "", "cmp": None, "prev_close": None, "dma20": None, "dma124": None, "dma124_sessions": 0,
                "week52_high": None, "week52_high_date": None, "week52_low": None, "week52_low_date": None,
                "w52_source": "", "price_source": "NSE Close" if source == "NSE MCP" else "", "bars": 0,
                "data_source": source, "error": None, "note": "", "fetched_at": datetime.utcnow().isoformat()}
        if df is None or df.empty:
            return {**base, "error": _NO_DATA}
        d = df.copy()
        d.index = pd.to_datetime(d.index)
        if getattr(d.index, "tz", None) is not None:
            d.index = d.index.tz_localize(None)
        d = d[d.index.date <= ref].dropna(subset=["Close"]).sort_index()
        if len(d) < E.DMA_SHORT:
            return {**base, "error": f"Only {len(d)} trading sessions on or before {ref}; the 20 DMA needs {E.DMA_SHORT}."}
        closes = d["Close"]
        latest = d.index[-1].date()
        out = {**base, "ref_date": str(latest), "cmp": round(float(closes.iloc[-1]), 2),
               "prev_close": round(float(closes.iloc[-2]), 2) if len(closes) > 1 else None,
               "dma20": E.mean_of_last(closes, E.DMA_SHORT), "dma124": E.mean_up_to(closes, E.DMA_LONG),
               "dma124_sessions": min(len(closes.dropna()), E.DMA_LONG), "bars": len(d)}
        # 52-week figures: NSE's official ones when they are for the same session, else rebuilt from the history window
        if official and (not official.get("trade_date") or official["trade_date"] == str(latest)):
            out.update({k: official[k] for k in ("week52_high", "week52_high_date", "week52_low", "week52_low_date")})
            out["w52_source"] = "NSE quote API"
        else:
            from src.data.price_adjust import adjusted_extremes
            rows = [{"date": str(i.date()), "high": float(h), "low": float(l)}
                    for i, h, l in zip(d.index, d["High"], d["Low"])]
            w = adjusted_extremes(rows, [], latest)
            # a young ETF's whole listing history IS its 52-week range - but only NSE's own history is known to be complete
            complete = source in ("NSE MCP", "NSE India") and len(d) < 250
            if w and (w.get("rows_used", 0) >= 150 or (complete and w.get("rows_used", 0) >= E.DMA_SHORT)):
                out.update({k: w[k] for k in ("week52_high", "week52_high_date", "week52_low", "week52_low_date")})
                out["w52_source"] = "NSE history" if source in ("NSE MCP", "NSE India") else "Yahoo Finance history"
        return out
