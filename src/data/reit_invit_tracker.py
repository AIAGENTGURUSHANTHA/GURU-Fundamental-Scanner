"""
NSE REIT & InvIT data layer.

Primary source: NSE GetQuoteApi (fast, works on Streamlit Cloud).
  - One HTTP call per symbol → yearHigh, yearLow, yearHightDt, yearLowDt, lastPrice, prevClose
  - No bhavcopy download needed for core 52W + current-price data
  Prev-week: targeted download of only the prev-week bhavcopy files (5 files max).
  Fallback: equity_history (IV/RR) if GetQuoteApi fails for a symbol.

Call load_nse_year()     — 20h-cached bhavcopy DataFrame (feeds live-price Layer 6)
Call fetch_symbols(...)  — primary scanner (GetQuoteApi + 5-file prev-week bhavcopy)
"""

import io
import concurrent.futures
from datetime import datetime, timedelta, date, timezone

import pandas as pd
import requests
import streamlit as st

from src.data import last_session as _last_session
from src.data import weeks as _weeks

BHAVCOPY_URL = (
    "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{date}.csv"
)
BHAVCOPY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "*/*",
}
REIT_INVIT_SERIES = {"RR", "IV", "IL"}

# Maps instrument type → NSE equity_history series
_TYPE_SERIES = {"REIT": "RR", "InvIT": "IV"}

SYMBOL_REGISTRY = [
    {"symbol": "EMBASSY",   "name": "Embassy Office Parks REIT",                  "type": "REIT"},
    {"symbol": "KRT",       "name": "Knowledge Realty Trust",                     "type": "REIT"},
    {"symbol": "BIRET",     "name": "Brookfield India Real Estate Trust",         "type": "REIT"},
    {"symbol": "NXST",      "name": "Nexus Select Trust",                        "type": "REIT"},
    {"symbol": "MINDSPACE", "name": "Mindspace Business Parks REIT",             "type": "REIT"},
    {"symbol": "BAGMANE",   "name": "Bagmane Prime Office REIT",                 "type": "REIT"},
    {"symbol": "INDIGRID",  "name": "IndiGrid Infrastructure Trust",             "type": "InvIT"},
    {"symbol": "CAPINVIT",  "name": "Capital InvIT",                             "type": "InvIT"},
    {"symbol": "CUBEINVIT", "name": "Cube Highways Trust",                       "type": "InvIT"},
    {"symbol": "IRBINVIT",  "name": "IRB InvIT Fund",                            "type": "InvIT"},
    {"symbol": "PGINVIT",   "name": "PowerGrid Infrastructure Investment Trust", "type": "InvIT"},
    {"symbol": "NHIT",      "name": "National Highways Infra Trust",             "type": "InvIT"},
]

COLUMNS = [
    "Symbol", "Company Name", "Type",
    "Current Price", "Previous Close", "% Change",
    "52W Low", "52W Low Date", "52W High", "52W High Date",
    "Current Date", "Zone", "Prev Week High", "Prev Wk High Date",
    "Source",
]
DATE_COLS = ["52W Low Date", "52W High Date", "Current Date", "Prev Wk High Date"]
NUM_COLS  = ["Current Price", "Previous Close", "% Change", "52W Low", "52W High", "Prev Week High"]


# ------------------------------------------------------------------- helpers

def get_zone(low_date, high_date):
    if low_date is None or high_date is None:
        return "N/A"
    if low_date > high_date:
        return "GREEN"
    if high_date > low_date:
        return "RED"
    return "NEUTRAL"


def _get_prev_week_range(ref_date: date):
    """(Mon, Fri) of the most recently completed trading week: the same rule as every Guru Magic tab
    (src/data/weeks.py). On a weekend that is the week that just ended, not the one before it."""
    return _weeks.scan_week_bounds(ref_date)


_IST = timezone(timedelta(hours=5, minutes=30))

# A Yahoo history is only trusted as a "52-week" range when it really spans about a year of sessions.
# (CAPINVIT's thin Yahoo/BSE history produced a 52W low/high that was just ONE day's range.)
_MIN_YF_ROWS = 200


def _now_ist() -> datetime:
    return datetime.now(_IST)


def _market_open_now() -> bool:
    """NSE normal market hours (Mon-Fri 09:15-15:30 IST): live quotes are then worth asking for."""
    n = _now_ist()
    return n.weekday() < 5 and (9, 15) <= (n.hour, n.minute) <= (15, 30)


def _today_ist() -> date:
    """Today in IST — cloud servers run UTC, which lags a day until 05:30 IST."""
    return _now_ist().date()


def _d(v):
    """ISO 'YYYY-MM-DD' string -> date (None if unparsable)."""
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date() if v else None
    except ValueError:
        return None


def make_row(symbol, company_name, kind,
             prev, cur,
             low, low_date, high, high_date,
             prev_week_high, prev_wk_high_date,
             source, today):
    pct = round((cur - prev) / prev * 100, 2) if (prev and cur is not None) else None
    return {
        "Symbol":            symbol,
        "Company Name":      company_name,
        "Type":              kind,
        "Current Price":     cur,
        "Previous Close":    prev,
        "% Change":          pct,
        "52W Low":           low,
        "52W Low Date":      low_date,
        "52W High":          high,
        "52W High Date":     high_date,
        "Current Date":      today,
        "Zone":              get_zone(low_date, high_date),
        "Prev Week High":    prev_week_high,
        "Prev Wk High Date": prev_wk_high_date,
        "Source":            source,
    }


# ------------------------------------------------------- NSE bhavcopy fetch
# Used by load_nse_year() which feeds the holdings live-price Layer 6.

def _fetch_one_bhavcopy(d):
    import time as _time
    date_str = d.strftime("%d%m%Y")
    # Try .com first (known bhavcopy format), fall back to .in
    _urls = [
        BHAVCOPY_URL.format(date=date_str),
        f"https://nsearchives.nseindia.in/products/content/sec_bhavdata_full_{date_str}.csv",
    ]
    for url in _urls:
        for attempt in range(3):
            try:
                r = requests.get(url, timeout=15, headers=BHAVCOPY_HEADERS)
                if r.status_code == 200:
                    df = pd.read_csv(io.StringIO(r.text))
                    df.columns = [c.strip() for c in df.columns]
                    # Validate expected columns (guards against HTML error pages parsed as CSV)
                    if "SYMBOL" not in df.columns or "SERIES" not in df.columns:
                        break  # wrong format — try next domain
                    df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()
                    df["SERIES"] = df["SERIES"].astype(str).str.strip()
                    df = df[df["SERIES"].isin(REIT_INVIT_SERIES)].copy()
                    if df.empty:
                        break  # file valid but no REIT/InvIT data — try next domain
                    for col in ["OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "PREV_CLOSE"]:
                        if col in df.columns:
                            df[col] = pd.to_numeric(df[col], errors="coerce")
                    df["_date"] = d
                    return df
                elif r.status_code == 404:
                    break  # file not on this domain — try next domain
                # 429 or 5xx — retry after a short pause
                _time.sleep(1 + attempt)
            except Exception:
                if attempt == 2:
                    break
                _time.sleep(0.5)
    return None


def _all_weekdays(start: date, end: date):
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


@st.cache_data(ttl=20 * 3600, show_spinner=False)
def load_nse_year() -> pd.DataFrame:
    today    = _today_ist()
    yr_ago   = today - timedelta(days=366)
    weekdays = _all_weekdays(yr_ago, today)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        parts = list(ex.map(_fetch_one_bhavcopy, weekdays))
    frames = [p for p in parts if p is not None]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def _official_from_nse_quote(sym: str, series_order) -> dict | None:
    """NSE's published 52-week figures through src/data/nse_quote (the client the nightly preload and verification use:
    cached sessions, longer timeouts), in this module's wk_* format. The nightly preload answers first."""
    from src.data import nse_quote as _nq
    off = _nq._PRELOADED_REIT.get(sym.strip().upper())
    if not off:
        series = tuple(series_order) + tuple(x for x in _nq._SERIES_REIT if x not in series_order)
        off = _nq.fetch_one(sym, series)
    if not off:
        return None
    return {"wk_high": off["week52_high"], "wk_high_d": date.fromisoformat(off["week52_high_date"]),
            "wk_low": off["week52_low"], "wk_low_d": date.fromisoformat(off["week52_low_date"]),
            "trade_date": date.fromisoformat(off["trade_date"]) if off.get("trade_date") else None}


def _official_52w_patient(sym: str, series_order, waits=(0, 3, 8, 15), sleep=None, getter=None) -> dict | None:
    """NSE's published 52-week figures for one REIT / InvIT, asking again when NSE does not answer.

    The API throttles bursts and, on the nightly GitHub runner, this module's own quote helper failed for the REITs / InvITs
    that Yahoo does not carry (KRT, BAGMANE, CAPINVIT, CUBEINVIT, NHIT) - leaving stale rows (KRT 129.0 vs NSE's 129.07).
    So: the nightly preload first, then this module's helper, then the sturdier src/data/nse_quote client, with pauses between
    rounds. Returns None only when every attempt failed."""
    import time as _t
    sleep = sleep or _t.sleep
    getter = getter or _get_nse_52w

    def usable(o):
        return bool(o and o.get("wk_high") and o.get("wk_low") and o.get("wk_high_d") and o.get("wk_low_d"))
    try:
        pre = _official_from_nse_quote_preloaded(sym)
        if usable(pre):
            return pre
    except Exception:
        pass
    for wait in waits:
        if wait:
            sleep(wait)
        for ser in series_order:
            off = getter(sym, ser)
            if usable(off):
                return off
        try:
            off = _official_from_nse_quote(sym, series_order) if getter is _get_nse_52w else None
        except Exception:
            off = None
        if usable(off):
            return off
    return None


def _official_from_nse_quote_preloaded(sym: str) -> dict | None:
    from src.data import nse_quote as _nq
    off = _nq._PRELOADED_REIT.get(sym.strip().upper())
    if not off:
        return None
    return {"wk_high": off["week52_high"], "wk_high_d": date.fromisoformat(off["week52_high_date"]),
            "wk_low": off["week52_low"], "wk_low_d": date.fromisoformat(off["week52_low_date"])}


# ---------------------------------------- NSE GetQuoteApi — 52W value + date
def _get_nse_52w(sym: str, series: str) -> dict | None:
    """
    Fetch 52W High/Low + current price from NSE.

    NSE only. Two endpoints tried in order per domain:
      1. GetQuoteApi  — returns yearHigh/yearLow/yearHightDt/yearLowDt
      2. quote-equity — returns weekHighLow.max/min/maxDate/minDate (fallback)
    Both tried on nseindia.in first, then nseindia.com.
    """
    def _sf(v):
        try:
            return round(float(str(v).replace(",", "")), 2)
        except Exception:
            return None

    def _pd(raw):
        if not raw:
            return None
        s = str(raw).strip().split(" ")[0].strip()
        for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(s.title(), fmt).date()
            except ValueError:
                pass
        return None

    _h = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }

    for base in ("www.nseindia.in", "www.nseindia.com"):
        try:
            sess = requests.Session()
            sess.get(f"https://{base}", headers=_h, timeout=5)
        except Exception:
            continue

        # ── Attempt 1: GetQuoteApi (yearHigh / yearLow + dates) ──────────────
        try:
            url = (
                f"https://{base}/api/NextApi/apiClient/GetQuoteApi"
                f"?functionName=getSymbolData&marketType=N&series={series}&symbol={sym}"
            )
            r = sess.get(url, headers={**_h, "Referer": f"https://{base}/"}, timeout=8)
            if r.status_code == 200:
                j    = r.json()
                eq   = (j.get("equityResponse") or [{}])[0]
                pi   = eq.get("priceInfo") or {}
                trd  = eq.get("tradeInfo") or {}
                meta = eq.get("metaData") or {}
                wh   = _sf(pi.get("yearHigh"))
                wl   = _sf(pi.get("yearLow"))
                if wh and wl:
                    cur  = (_sf(trd.get("lastPrice"))
                            or _sf(meta.get("closePrice"))
                            or _sf(meta.get("lastPrice")))
                    prev = (_sf(meta.get("previousClose"))
                            or _sf(trd.get("previousPrice")))
                    return {
                        "wk_high":    wh,  "wk_high_d": _pd(pi.get("yearHightDt")),
                        "wk_low":     wl,  "wk_low_d":  _pd(pi.get("yearLowDt")),
                        "cur_price":  cur, "prev_close": prev,
                        "trade_date": _pd(eq.get("lastUpdateTime")),   # real session day, e.g. '09-Dec-2026 16:00:00'
                    }
        except Exception:
            pass

        # ── Attempt 2: quote-equity (weekHighLow.max/min + dates) ────────────
        # Covers REIT (series=RR) / InvIT (series=IV/IL) when GetQuoteApi
        # returns empty equityResponse for these series.
        for _ser_url in (
            f"https://{base}/api/quote-equity?symbol={sym}&series={series}",
            f"https://{base}/api/quote-equity?symbol={sym}",
        ):
            try:
                r2 = sess.get(_ser_url, headers={**_h, "Referer": f"https://{base}/"}, timeout=8)
                if r2.status_code == 200:
                    j2  = r2.json()
                    pi2 = j2.get("priceInfo") or {}
                    whl = pi2.get("weekHighLow") or {}
                    wh2 = _sf(whl.get("max"))
                    wl2 = _sf(whl.get("min"))
                    if wh2 and wl2:
                        cur2  = _sf(pi2.get("lastPrice")) or _sf(pi2.get("close"))
                        prev2 = _sf(pi2.get("previousClose"))
                        return {
                            "wk_high":    wh2,  "wk_high_d": _pd(whl.get("maxDate")),
                            "wk_low":     wl2,  "wk_low_d":  _pd(whl.get("minDate")),
                            "cur_price":  cur2, "prev_close": prev2,
                        }
            except Exception:
                pass

    # NSE only: a Yahoo/BSE result must never pass as NSE data (callers decide on a validated Yahoo fallback)
    return None


# ------------------------------------------------------- equity_history fetch
# Primary data source for the REIT & InvIT Tracker.

def _fetch_equity_history(sym: str, series: str, ref_date: date) -> pd.DataFrame | None:
    """
    Fetch 380 days of equity_history for sym/series ending on ref_date.
    Returns a cleaned DataFrame with columns:
        _dt, Close, Prev, High, Low, Wk52High, Wk52Low
    or None on failure.
    """
    try:
        from nsepython import equity_history
        start = ref_date - timedelta(days=380)
        raw = equity_history(
            sym, series,
            start.strftime("%d-%m-%Y"),
            ref_date.strftime("%d-%m-%Y"),
        )
        if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
            return None
        _wk52_high = pd.to_numeric(raw["CH_52WEEK_HIGH_PRICE"], errors="coerce") \
            if "CH_52WEEK_HIGH_PRICE" in raw.columns else float("nan")
        _wk52_low  = pd.to_numeric(raw["CH_52WEEK_LOW_PRICE"],  errors="coerce") \
            if "CH_52WEEK_LOW_PRICE"  in raw.columns else float("nan")
        df = pd.DataFrame({
            "_dt":      pd.to_datetime(raw["CH_TIMESTAMP"], errors="coerce"),
            "Close":    pd.to_numeric(raw["CH_CLOSING_PRICE"],        errors="coerce"),
            "Prev":     pd.to_numeric(raw["CH_PREVIOUS_CLS_PRICE"],   errors="coerce"),
            "High":     pd.to_numeric(raw["CH_TRADE_HIGH_PRICE"],     errors="coerce"),
            "Low":      pd.to_numeric(raw["CH_TRADE_LOW_PRICE"],      errors="coerce"),
            "Wk52High": _wk52_high,
            "Wk52Low":  _wk52_low,
        }).dropna(subset=["_dt", "Close"]).sort_values("_dt")
        df = df[df["_dt"].dt.date <= ref_date]
        return df if not df.empty else None
    except Exception:
        return None


def _process_equity_df(sym: str, company: str, kind: str,
                        df: pd.DataFrame, ref_date: date,
                        source: str = "NSE India") -> dict:
    """
    Build a make_row dict from a cleaned equity_history DataFrame.
    Uses NSE's own CH_52WEEK_HIGH_PRICE / CH_52WEEK_LOW_PRICE for accuracy.
    """
    last       = df.iloc[-1]
    cur_price  = round(float(last["Close"]), 2)
    prev_close = round(float(last["Prev"]),  2) if not pd.isna(last["Prev"]) else cur_price
    trade_date = last["_dt"].date()

    # 52W window: exactly 365 calendar days (matches NSE 52W calculation)
    # Direct idxmax/idxmin avoids floating-point threshold issues
    one_year_ago = ref_date - timedelta(days=365)
    df_52w = df[df["_dt"].dt.date > one_year_ago]
    if df_52w.empty:
        df_52w = df
    wk_high_idx = df_52w["High"].idxmax()
    wk_low_idx  = df_52w["Low"].idxmin()
    wk_high     = round(float(df_52w.loc[wk_high_idx, "High"]), 2)
    wk_low      = round(float(df_52w.loc[wk_low_idx,  "Low"]),  2)
    wk_high_d   = df_52w.loc[wk_high_idx, "_dt"].date()
    wk_low_d    = df_52w.loc[wk_low_idx,  "_dt"].date()

    # Prev week high
    pw_start, pw_end = _get_prev_week_range(ref_date)
    pw_df = df[(df["_dt"].dt.date >= pw_start) & (df["_dt"].dt.date <= pw_end)]
    if not pw_df.empty:
        pw_idx            = pw_df["High"].idxmax()
        prev_week_high    = round(float(pw_df.loc[pw_idx, "High"]), 2)
        prev_wk_high_date = pw_df.loc[pw_idx, "_dt"].date()
    else:
        prev_week_high, prev_wk_high_date = None, None

    return make_row(
        sym, company, kind,
        prev_close, cur_price,
        wk_low, wk_low_d,
        wk_high, wk_high_d,
        prev_week_high, prev_wk_high_date,
        source, trade_date,
    )


# ---------------------------------------------------------------- demo data

def demo_rows(today):
    d = lambda n: today - timedelta(days=n)
    sample = [
        ("EMBASSY",   "Embassy Office Parks REIT",                  "REIT",  408.5, 412.3, 340.1, d(300), 421.0, d(20)),
        ("KRT",       "Knowledge Realty Trust",                     "REIT",  107.0, 110.5,  92.0, d(200), 118.0, d(15)),
        ("BIRET",     "Brookfield India Real Estate Trust",         "REIT",  326.0, 322.4, 290.0,  d(15), 345.0, d(200)),
        ("NXST",      "Nexus Select Trust",                        "REIT",  151.0, 153.6, 120.0, d(330), 160.0, d(40)),
        ("MINDSPACE", "Mindspace Business Parks REIT",             "REIT",  393.0, 391.2, 330.0, d(280), 405.0, d(10)),
        ("BAGMANE",   "Bagmane Prime Office REIT",                 "REIT",   99.0, 101.5,  85.0, d(180), 112.0, d(30)),
        ("INDIGRID",  "IndiGrid Infrastructure Trust",             "InvIT", 157.0, 156.1, 138.0,  d(12), 165.0, d(150)),
        ("CAPINVIT",  "Capital InvIT",                             "InvIT",  80.5,  79.6,  65.0,   d(5),  88.0, d(60)),
        ("CUBEINVIT", "Cube Highways Trust",                       "InvIT", 147.0, 150.0, 120.0,  d(90), 165.0, d(163)),
        ("IRBINVIT",  "IRB InvIT Fund",                            "InvIT",  61.5,  60.9,  55.0,   d(8),  72.0, d(250)),
        ("PGINVIT",   "PowerGrid Infrastructure Investment Trust", "InvIT",  95.0,  97.2,  85.0, d(260),  99.5,  d(5)),
        ("NHIT",      "National Highways Infra Trust",             "InvIT", 169.0, 169.0, 165.0, d(120), 172.0, d(45)),
    ]
    return [
        make_row(s, n, k,
                 p, c,
                 lo, lod, hi, hid,
                 round(hi * 0.97, 2), d(7),
                 "Demo", today)
        for s, n, k, p, c, lo, lod, hi, hid in sample
    ]


def _fetch_yfinance_bulk(symbols: list) -> dict:
    """
    Single yfinance.download() call for all symbols at once.
    Returns {sym: {wk_high, wk_high_d, wk_low, wk_low_d, cur_price, prev_close}}.
    Far more reliable than 12 separate Ticker.history() calls (no rate-limiting).
    """
    result = {}
    try:
        import yfinance as _yf
        tickers = [f"{s}.NS" for s in symbols]
        raw = _yf.download(
            tickers, period="1y", auto_adjust=False,
            group_by="ticker", progress=False,
        )
        if raw.empty:
            return result

        for sym in symbols:
            ticker = f"{sym}.NS"
            try:
                # yfinance MultiIndex: level-0 = ticker, level-1 = OHLCV
                if isinstance(raw.columns, __import__("pandas").MultiIndex):
                    lvl0 = raw.columns.get_level_values(0).unique()
                    lvl1 = raw.columns.get_level_values(1).unique()
                    if ticker in lvl0:
                        df = raw[ticker].dropna(how="all")
                    elif ticker in lvl1:
                        df = raw.xs(ticker, level=1, axis=1).dropna(how="all")
                    else:
                        continue
                else:
                    df = raw.dropna(how="all")  # single-ticker flat columns

                df = df.dropna(subset=["Close"])
                if df.empty or "High" not in df.columns or "Low" not in df.columns:
                    continue
                if len(df) < _MIN_YF_ROWS:        # too thin to be a 52-week range
                    continue
                hi_idx = df["High"].idxmax()
                lo_idx = df["Low"].idxmin()
                result[sym] = {
                    "wk_high":    round(float(df.loc[hi_idx, "High"]), 2),
                    "wk_high_d":  hi_idx.date() if hasattr(hi_idx, "date") else None,
                    "wk_low":     round(float(df.loc[lo_idx, "Low"]),  2),
                    "wk_low_d":   lo_idx.date() if hasattr(lo_idx, "date") else None,
                    "cur_price":  round(float(df["Close"].iloc[-1]), 2),
                    "prev_close": round(float(df["Close"].iloc[-2]), 2) if len(df) > 1
                                  else round(float(df["Close"].iloc[-1]), 2),
                }
            except Exception:
                pass
    except Exception:
        pass

    # Per-symbol fallback for anything the bulk call missed -- NSE ticker (.NS) only: BSE (.BO) prices are not
    # NSE prices, and its history can be a handful of days
    missing = [s for s in symbols if s.strip().upper() not in result]
    if missing:
        def _single(sym):
            try:
                import yfinance as _yf2
                for _sfx in (".NS",):
                    h = _yf2.Ticker(f"{sym}{_sfx}").history(period="1y", auto_adjust=False)
                    if not h.empty:
                        h = h.dropna(subset=["Close"])
                        if len(h) < _MIN_YF_ROWS:
                            continue
                        hi_idx = h["High"].idxmax()
                        lo_idx = h["Low"].idxmin()
                        return sym, {
                            "wk_high":    round(float(h.loc[hi_idx, "High"]), 2),
                            "wk_high_d":  hi_idx.date() if hasattr(hi_idx, "date") else None,
                            "wk_low":     round(float(h.loc[lo_idx, "Low"]),  2),
                            "wk_low_d":   lo_idx.date() if hasattr(lo_idx, "date") else None,
                            "cur_price":  round(float(h["Close"].iloc[-1]), 2),
                            "prev_close": round(float(h["Close"].iloc[-2]), 2) if len(h) > 1
                                          else round(float(h["Close"].iloc[-1]), 2),
                        }
            except Exception:
                pass
            return sym, None

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as _ex:
            _futs = {_ex.submit(_single, s.strip().upper()): s for s in missing}
            for _f in concurrent.futures.as_completed(_futs, timeout=45):
                try:
                    _sym, _data = _f.result()
                    if _data:
                        result[_sym] = _data
                except Exception:
                    pass

    return result


# ---------------------------------------------------------------- main fetch

FAIL_REASONS: dict = {}          # {symbol: why the last fetch_symbols() could not get a row} - the nightly log prints it


def fetch_symbols(symbols: list, ref_date=None, series_map: dict | None = None) -> tuple:
    """
    Scan REIT/InvIT symbols.
    Step 0: Bulk Yahoo Finance download for all symbols in one call (pre-cache).
    Step 1: Prev-week bhavcopy (5 files, for Prev Week High column).
    Step 2: NSE GetQuoteApi per symbol (concurrent, short timeouts).
            Falls back to pre-cached Yahoo Finance data if NSE is blocked.
    series_map: optional {symbol: series} from uploaded file (overrides type-based defaults).
    Returns (rows: list[dict], failed: list[str], info: str).
    """
    today        = ref_date or _today_ist()
    _cal_today   = _today_ist()
    name_map     = {e["symbol"]: (e["name"], e["type"]) for e in SYMBOL_REGISTRY}
    rows, failed = [], []
    pw_start, pw_end = _get_prev_week_range(ref_date)   # same week rule as the Guru Magic tabs

    # --- Step 0a: official NSE close of the last session for every symbol (one MCP session) ---
    # After the close the quote API's "last price" is the last TRADE, not NSE's official close
    # (CAPINVIT 80.80 vs 80.51); the official bar is what every other tab shows.
    if not _market_open_now():
        try:
            _last_session.prefetch([s.strip().upper() for s in symbols])
        except Exception:
            pass

    # --- Step 0: Bulk Yahoo Finance pre-fetch (single API call, all symbols) ---
    _yf_cache = _fetch_yfinance_bulk([s.strip().upper() for s in symbols])

    # --- Step 1: Download only prev-week bhavcopy (5 files max, fast) ---
    _pw_bhavcopy: pd.DataFrame = pd.DataFrame()
    try:
        pw_weekdays = _all_weekdays(pw_start, pw_end)
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            pw_parts = list(ex.map(_fetch_one_bhavcopy, pw_weekdays))
        pw_frames = [p for p in pw_parts if p is not None]
        if pw_frames:
            _pw_bhavcopy = pd.concat(pw_frames, ignore_index=True)
    except Exception:
        pass

    # --- Step 1b: official NSE MCP (all symbols, one session) -- FALLBACK only ---
    # GetQuoteApi stays primary. When it is unreachable for a symbol (e.g. NSE blocks
    # cloud IPs) the MCP supplies the same fields before Yahoo Finance is tried.
    _mcp: dict = {}
    try:
        from src.data.nse_mcp import fetch_darvas_bundle, mcp_eligible
        if mcp_eligible(ref_date):
            _want = [s.strip().upper() for s in symbols]
            _mcp = dict(fetch_darvas_bundle(_want, _cal_today))
            for _pass in range(2):            # the MCP errors in bursts: ask again for the ones it skipped
                _missing = [x for x in _want if x not in _mcp]
                if len(_missing) <= max(1, len(_want) // 10):      # a new listing it does not know is fine
                    break
                import time as _time
                _time.sleep(4)
                _mcp.update(fetch_darvas_bundle(_missing, _cal_today))
    except Exception:
        _mcp = _mcp if isinstance(_mcp, dict) else {}

    # --- Step 2: Fetch each symbol using GetQuoteApi (primary) in parallel ---
    def _fetch_one(sym: str) -> dict | None:
        sym = sym.strip().upper()
        company, kind = name_map.get(sym, (sym, "REIT/InvIT"))

        _m = _mcp.get(sym)

        def _mcp_row(official=None):
            """Row from the MCP (official last-session close, prev-week high). The 52-week figures are NSE's
            published ones when the quote API answered (they are what nseindia.com shows -- a high rebuilt from
            daily bars can differ by a few paise); otherwise the MCP's own history figures."""
            if official:
                lo, lo_d, hi, hi_d = official["wk_low"], official["wk_low_d"], official["wk_high"], official["wk_high_d"]
                src = "NSE MCP + quote API"
            else:
                lo, lo_d, hi, hi_d = _m["week52_low"], _d(_m["week52_low_date"]), _m["week52_high"], _d(_m["week52_high_date"])
                src = "NSE MCP"
            return make_row(
                sym, company, kind,
                _m["prev_close"] or _m["current_price"], _m["current_price"],
                lo, lo_d, hi, hi_d,
                _m["prev_week_high"], _d(_m["prev_week_high_date"]),
                src, _d(_m["ref_date"]) or today,
            )

        # Use user-provided series from uploaded file when available
        if series_map and series_map.get(sym):
            _user_ser    = series_map[sym]
            series_order = [_user_ser] + [s for s in ["RR", "IV", "IL"] if s != _user_ser]
        elif kind == "REIT":
            series_order = ["RR", "IV"]
        else:
            series_order = ["IV", "RR"]

        # PRIMARY (market closed): the official NSE MCP -- the exchange's own last-session close and 52-week
        # figures, the same source as every Guru Magic tab. While the market is open the live quote API is
        # asked first (the MCP only has completed sessions) and the MCP backs it up.
        _m_ok = bool(_m and _m.get("week52_low") and _m.get("week52_high") and _m.get("current_price"))
        if _m_ok and not _market_open_now():
            return _mcp_row(_official_52w_patient(sym, series_order))

        # NSE GetQuoteApi (live prices during market hours, and symbols the MCP does not know)
        _q52w  = None
        source = "NSE GetQuoteApi"
        for _ser in series_order:
            _q52w = _get_nse_52w(sym, _ser)
            if _q52w:
                break

        # FALLBACK 1: official NSE MCP (GetQuoteApi unavailable for this symbol) - with NSE's own 52-week figures when the
        # sturdier client has them (history-rebuilt figures differ by a few paise)
        if not _q52w and _m_ok:
            return _mcp_row(_official_52w_patient(sym, series_order, waits=(0, 3)))

        # FALLBACK 1b: NSE's official 52-week figures + the official last-session close (no MCP row for this symbol)
        if not _q52w:
            _alt = _official_52w_patient(sym, series_order, waits=(0, 3, 8))
            _bar = _last_session.get_bar(sym)
            if _alt and _bar and _bar.get("close"):
                _q52w = {**_alt, "cur_price": round(float(_bar["close"]), 2),
                         "prev_close": round(float(_bar["prev_close"]), 2) if _bar.get("prev_close") else None,
                         "trade_date": _d(_bar.get("date"))}

        # FALLBACK 2: pre-fetched Yahoo Finance cache when NSE is unavailable
        if not _q52w and sym in _yf_cache:
            _q52w  = _yf_cache[sym]
            source = "Yahoo Finance"

        # On weekends/holidays lastPrice is null — use prev_close as cur_price fallback
        _qcur  = _q52w.get("cur_price")  if _q52w else None
        _qprev = _q52w.get("prev_close") if _q52w else None

        if _q52w and _q52w.get("wk_high") and _q52w.get("wk_low") and (_qcur or _qprev):
            cur_price  = _qcur or _qprev
            prev_close = _qprev or cur_price
            _qtrade    = _q52w.get("trade_date")
            if source == "NSE GetQuoteApi" and not _market_open_now():
                _bar = _last_session.get_bar(sym)             # official close instead of the last trade
                if _bar and _bar.get("close"):
                    cur_price  = round(float(_bar["close"]), 2)
                    prev_close = round(float(_bar["prev_close"]), 2) if _bar.get("prev_close") else prev_close
                    _qtrade    = _d(_bar.get("date")) or _qtrade
            wk_high    = _q52w["wk_high"]
            wk_high_d  = _q52w["wk_high_d"]
            wk_low     = _q52w["wk_low"]
            wk_low_d   = _q52w["wk_low_d"]
            trade_date = _qtrade or today
        else:
            # LAST RESORT: equity_history (nsepython)
            eq_df = None
            for series in series_order:
                eq_df = _fetch_equity_history(sym, series, today)
                if eq_df is not None:
                    break
            if eq_df is not None and not eq_df.empty:
                return _process_equity_df(sym, company, kind, eq_df, today)
            return None  # completely no data

        # --- Prev week High: official NSE MCP first (same source as Guru Magic), bhavcopy as fallback ---
        prev_week_high, prev_wk_high_date = None, None
        if _m and _m.get("prev_week_high") and _m.get("prev_week_high_date"):
            prev_week_high    = _m["prev_week_high"]
            prev_wk_high_date = _d(_m["prev_week_high_date"])
        if prev_week_high is None and not _pw_bhavcopy.empty:
            sym_pw = _pw_bhavcopy[_pw_bhavcopy["SYMBOL"] == sym]
            if not sym_pw.empty:
                pw_idx            = sym_pw["HIGH_PRICE"].idxmax()
                prev_week_high    = round(float(sym_pw.loc[pw_idx, "HIGH_PRICE"]), 2)
                prev_wk_high_date = sym_pw.loc[pw_idx, "_date"]

        return make_row(
            sym, company, kind,
            prev_close, cur_price,
            wk_low, wk_low_d,
            wk_high, wk_high_d,
            prev_week_high, prev_wk_high_date,
            source, trade_date,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futures = {ex.submit(_fetch_one, s): s for s in symbols}
        for fut, sym in futures.items():
            try:
                result = fut.result(timeout=90)  # 90s — NSE retries + Yahoo Finance fallback
                if result is not None:
                    rows.append(result)
                else:
                    failed.append(sym.strip().upper())
                    FAIL_REASONS[sym.strip().upper()] = (f"no source answered (MCP row: {'yes' if _mcp.get(sym.strip().upper()) else 'no'}, "
                                                         f"Yahoo cache: {'yes' if sym.strip().upper() in _yf_cache else 'no'})")
            except Exception as exc:
                failed.append(sym.strip().upper())
                FAIL_REASONS[sym.strip().upper()] = f"{type(exc).__name__}: {str(exc)[:120]}"

    _day  = max((r["Current Date"] for r in rows if r.get("Current Date")), default=today)
    _mcpn = sum(1 for r in rows if r.get("Source") == "NSE MCP")
    info  = f"NSE GetQuoteApi — {_day:%d-%b-%Y}" + (f" ({_mcpn} via NSE MCP fallback)" if _mcpn else "")
    return rows, failed, info


# ----------------------------------------------------------- display helpers

def to_excel_bytes(df):
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="REIT_InvIT")
        ws = writer.sheets["REIT_InvIT"]
        from openpyxl.styles import PatternFill
        green    = PatternFill("solid", fgColor="C6EFCE")
        red      = PatternFill("solid", fgColor="FFC7CE")
        cols     = list(df.columns)
        if "Zone" in cols:
            zone_col = cols.index("Zone") + 1
            for r in range(2, len(df) + 2):
                cell = ws.cell(row=r, column=zone_col)
                if cell.value == "GREEN":
                    cell.fill = green
                elif cell.value == "RED":
                    cell.fill = red
        for col in ws.columns:
            width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
            ws.column_dimensions[col[0].column_letter].width = min(width + 3, 45)
    return buf.getvalue()
