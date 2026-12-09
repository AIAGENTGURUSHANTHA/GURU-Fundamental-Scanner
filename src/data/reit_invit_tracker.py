"""
NSE REIT & InvIT data layer.

Primary source: NSE GetQuoteApi (fast, works on Streamlit Cloud).
  - One HTTP call per symbol → yearHigh, yearLow, yearHightDt, yearLowDt, lastPrice, prevClose
  - No bhavcopy download needed for core 52W + current-price data
  Prev-week: targeted download of only the prev-week bhavcopy files (5 files max).
  Fallback: equity_history (IV/RR) if GetQuoteApi fails for a symbol.

Call load_nse_year()     — 20h-cached bhavcopy DataFrame (feeds live-price Layer 6)
Call fetch_symbols(...)  — primary scanner (GetQuoteApi + 5-file prev-week bhavcopy)
Call fetch_all(...)      — wrapper for Refresh Data flow
"""

import io
import concurrent.futures
from datetime import datetime, timedelta, date, timezone

import pandas as pd
import requests
import streamlit as st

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
    """Return (Mon, Fri) of the calendar week before ref_date's week.

    Matches the reference implementation: always returns last FULL calendar
    week (Mon–Fri), regardless of whether ref_date is a weekday or weekend.
    """
    this_monday = ref_date - timedelta(days=ref_date.weekday())
    prev_monday = this_monday - timedelta(days=7)
    prev_friday = prev_monday + timedelta(days=4)
    return prev_monday, prev_friday


_IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> datetime:
    return datetime.now(_IST)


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


# ---------------------------------------- NSE GetQuoteApi — 52W value + date
def _get_nse_52w(sym: str, series: str) -> dict | None:
    """
    Fetch 52W High/Low + current price from NSE.

    Two endpoints tried in order per domain:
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

    # ── Attempt 3: Yahoo Finance per-symbol (last resort if bulk pre-fetch missed this sym) ─
    try:
        import yfinance as _yf
        _t3   = _yf.Ticker(f"{sym}.NS")
        _h3   = _t3.history(period="1y", auto_adjust=False)
        if not _h3.empty:
            _h3 = _h3.dropna(subset=["Close"])
        if not _h3.empty:
            _hi_idx = _h3["High"].idxmax()
            _lo_idx = _h3["Low"].idxmin()
            wh3   = round(float(_h3.loc[_hi_idx, "High"]), 2)
            wl3   = round(float(_h3.loc[_lo_idx, "Low"]),  2)
            wh3_d = _hi_idx.date() if hasattr(_hi_idx, "date") else None
            wl3_d = _lo_idx.date() if hasattr(_lo_idx, "date") else None
            cur3  = round(float(_h3.iloc[-1]["Close"]), 2)
            prev3 = round(float(_h3.iloc[-2]["Close"]), 2) if len(_h3) > 1 else cur3
            return {
                "wk_high":    wh3,  "wk_high_d": wh3_d,
                "wk_low":     wl3,  "wk_low_d":  wl3_d,
                "cur_price":  cur3, "prev_close": prev3,
            }
    except Exception:
        pass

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

    # Per-symbol fallback for anything the bulk call missed — try .NS then .BO
    missing = [s for s in symbols if s.strip().upper() not in result]
    if missing:
        def _single(sym):
            try:
                import yfinance as _yf2
                for _sfx in (".NS", ".BO"):
                    h = _yf2.Ticker(f"{sym}{_sfx}").history(period="1y", auto_adjust=False)
                    if not h.empty:
                        h = h.dropna(subset=["Close"])
                        if h.empty:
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
    pw_start, pw_end = _get_prev_week_range(_cal_today)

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
            _mcp = fetch_darvas_bundle([s.strip().upper() for s in symbols], _cal_today)
    except Exception:
        _mcp = {}

    # --- Step 2: Fetch each symbol using GetQuoteApi (primary) in parallel ---
    def _fetch_one(sym: str) -> dict | None:
        sym = sym.strip().upper()
        company, kind = name_map.get(sym, (sym, "REIT/InvIT"))

        _m = _mcp.get(sym)

        def _mcp_row():
            return make_row(
                sym, company, kind,
                _m["prev_close"] or _m["current_price"], _m["current_price"],
                _m["week52_low"],  _d(_m["week52_low_date"]),
                _m["week52_high"], _d(_m["week52_high_date"]),
                _m["prev_week_high"], _d(_m["prev_week_high_date"]),
                "NSE MCP", _d(_m["ref_date"]) or today,
            )

        # Use user-provided series from uploaded file when available
        if series_map and series_map.get(sym):
            _user_ser    = series_map[sym]
            series_order = [_user_ser] + [s for s in ["RR", "IV", "IL"] if s != _user_ser]
        elif kind == "REIT":
            series_order = ["RR", "IV"]
        else:
            series_order = ["IV", "RR"]

        # PRIMARY: NSE GetQuoteApi for all symbols (correct 52W High/Low with dates)
        _q52w  = None
        source = "NSE GetQuoteApi"
        for _ser in series_order:
            _q52w = _get_nse_52w(sym, _ser)
            if _q52w:
                break

        # FALLBACK 1: official NSE MCP (GetQuoteApi unavailable for this symbol)
        if not _q52w and _m:
            return _mcp_row()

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
            wk_high    = _q52w["wk_high"]
            wk_high_d  = _q52w["wk_high_d"]
            wk_low     = _q52w["wk_low"]
            wk_low_d   = _q52w["wk_low_d"]
            trade_date = _q52w.get("trade_date") or today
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

        # --- Prev week High: from targeted prev-week bhavcopy ---
        prev_week_high, prev_wk_high_date = None, None
        if not _pw_bhavcopy.empty:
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
            except Exception:
                failed.append(sym.strip().upper())

    _day  = max((r["Current Date"] for r in rows if r.get("Current Date")), default=today)
    _mcpn = sum(1 for r in rows if r.get("Source") == "NSE MCP")
    info  = f"NSE GetQuoteApi — {_day:%d-%b-%Y}" + (f" ({_mcpn} via NSE MCP fallback)" if _mcpn else "")
    return rows, failed, info


def fetch_all(use_demo, on_progress, ref_date=None):
    """Wrapper used by legacy Refresh Data flow. Delegates to fetch_symbols."""
    today = ref_date or _today_ist()
    if use_demo:
        return pd.DataFrame(demo_rows(today), columns=COLUMNS), [], "DEMO data (not real prices)"

    on_progress(0.05, "Fetching NSE quote data…")
    syms = [e["symbol"] for e in SYMBOL_REGISTRY]

    rows, failed, info = fetch_symbols(syms, ref_date=today)
    on_progress(1.0, "Done")

    return pd.DataFrame(rows, columns=COLUMNS), failed, info


# ----------------------------------------------------------- display helpers

def prepare_df(df):
    df = df.copy()
    for c in DATE_COLS:
        if c in df.columns:
            df[c] = pd.to_datetime(df[c], errors="coerce")
    for c in NUM_COLS:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def style_zone(v):
    if v == "GREEN":
        return "background-color:#C6EFCE;color:#006100;font-weight:bold"
    if v == "RED":
        return "background-color:#FFC7CE;color:#9C0006;font-weight:bold"
    return ""


def style_pct(v):
    if pd.isna(v):
        return ""
    return "color:#0a8a3a" if v > 0 else ("color:#c62828" if v < 0 else "")


def show_reit_table(df, empty_msg="No rows to show."):
    if df.empty:
        st.info(empty_msg)
        return

    c1, c2, c3 = st.columns(3)
    c1.metric("Total", len(df))
    c2.metric("Green zone", int((df["Zone"] == "GREEN").sum()))
    c3.metric("Red zone",   int((df["Zone"] == "RED").sum()))

    fmt = {
        "Current Price":     "{:.2f}",
        "Previous Close":    "{:.2f}",
        "% Change":          "{:+.2f}%",
        "52W Low":           "{:.2f}",
        "52W High":          "{:.2f}",
    }
    for col, spec in [
        ("52W Low Date",      "{:%d-%b-%Y}"),
        ("52W High Date",     "{:%d-%b-%Y}"),
        ("Current Date",      "{:%d-%b-%Y}"),
        ("Prev Week High",    "{:.2f}"),
        ("Prev Wk High Date", "{:%d-%b-%Y}"),
    ]:
        if col in df.columns:
            fmt[col] = spec

    styler   = df.style
    cell_map = getattr(styler, "map", None) or styler.applymap
    styler   = cell_map(style_zone, subset=["Zone"])
    cell_map = getattr(styler, "map", None) or styler.applymap
    styler   = cell_map(style_pct,  subset=["% Change"])
    styler   = styler.format(fmt, na_rep="-")
    st.dataframe(styler, hide_index=True, use_container_width=True)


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
