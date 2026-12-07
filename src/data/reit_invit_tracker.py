"""
NSE REIT & InvIT data layer.

Primary source: NSE bhavcopy archives (complete year of daily data).
  - Downloads ~260 daily CSV files for the past year (parallel, 3 threads)
  - Filters to Series RR (REIT) and IV (InvIT)
  - 52W High/Low from idxmax/idxmin on full year data → always exact
  - Prev-week from bhavcopy day range
  Supplement: equity_history (IV/RR) for today's close (more accurate than bhavcopy).

Call load_nse_year()     — 20h-cached bhavcopy DataFrame (also feeds live-price Layer 6)
Call fetch_symbols(...)  — primary scanner (bhavcopy + equity_history supplement)
Call fetch_all(...)      — wrapper for Refresh Data flow
"""

import io
import concurrent.futures
from datetime import datetime, timedelta, date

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
    today    = datetime.now().date()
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
    Fetch 52W High/Low value AND date from NSE's GetQuoteApi.

    This is the same endpoint NSE's website uses for stock quotes — it returns
    yearHigh, yearLow, yearHightDt, yearLowDt inside priceInfo. One lightweight
    authenticated call per symbol; works for EQ, IV, RR, IL series.
    Returns {'wk_high': x, 'wk_high_d': date, 'wk_low': x, 'wk_low_d': date}
    or None on failure.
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
    # Try new domain (nseindia.in) first, fall back to old domain (nseindia.com)
    for base in ("www.nseindia.in", "www.nseindia.com"):
        url = (
            f"https://{base}/api/NextApi/apiClient/GetQuoteApi"
            f"?functionName=getSymbolData&marketType=N&series={series}&symbol={sym}"
        )
        try:
            sess = requests.Session()
            sess.get(f"https://{base}", headers=_h, timeout=10)
            r = sess.get(url, headers={**_h, "Referer": f"https://{base}/"}, timeout=10)
            if r.status_code == 200:
                j   = r.json()
                eq  = (j.get("equityResponse") or [{}])[0]
                pi  = eq.get("priceInfo") or {}
                trd = ((eq.get("marketDeptOrderBook") or {}).get("tradeInfo") or {})
                wh  = _sf(pi.get("yearHigh"))
                wl  = _sf(pi.get("yearLow"))
                if wh and wl:
                    cur  = (_sf(trd.get("lastPrice")) or _sf(pi.get("lastPrice"))
                            or _sf(pi.get("close")))
                    prev = (_sf(trd.get("previousPrice")) or _sf(trd.get("previousClose"))
                            or _sf(pi.get("previousClose")))
                    return {
                        "wk_high":    wh,  "wk_high_d": _pd(pi.get("yearHightDt")),
                        "wk_low":     wl,  "wk_low_d":  _pd(pi.get("yearLowDt")),
                        "cur_price":  cur, "prev_close": prev,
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


# ---------------------------------------------------------------- main fetch

def fetch_symbols(symbols: list, ref_date=None) -> tuple:
    """
    Scan REIT/InvIT symbols.
    PRIMARY: NSE bhavcopy (full year) for 52W High/Low dates+prices and prev-week.
    SUPPLEMENT: equity_history (IV/RR) for today's close price (more accurate).
    Returns (rows: list[dict], failed: list[str], info: str).
    """
    today        = ref_date or datetime.now().date()
    # Prev-week is always based on the actual calendar date, not the trading ref_date.
    # This matches the reference implementation: _prev_week_range(datetime.now().date())
    _cal_today   = datetime.now().date()
    name_map     = {e["symbol"]: (e["name"], e["type"]) for e in SYMBOL_REGISTRY}
    rows, failed = [], []
    pw_start, pw_end = _get_prev_week_range(_cal_today)

    # Download full-year bhavcopy once (cached 20 h) — authoritative for 52W
    all_data = load_nse_year()

    def _fetch_one(sym: str) -> dict | None:
        sym = sym.strip().upper()
        company, kind = name_map.get(sym, (sym, "REIT/InvIT"))

        # --- bhavcopy rows for this symbol ---
        sym_all = all_data[all_data["SYMBOL"] == sym] if not all_data.empty else pd.DataFrame()

        # --- equity_history for current price (fast, accurate for today) ---
        series_order = ["RR", "IV"] if kind == "REIT" else ["IV", "RR"]
        eq_df = None
        for series in series_order:
            eq_df = _fetch_equity_history(sym, series, today)
            if eq_df is not None:
                break

        # --- Current price: equity_history preferred, bhavcopy fallback ---
        if eq_df is not None and not eq_df.empty:
            last       = eq_df.iloc[-1]
            cur_price  = round(float(last["Close"]), 2)
            prev_close = round(float(last["Prev"]),  2) if not pd.isna(last["Prev"]) else cur_price
            trade_date = last["_dt"].date()
            source     = "NSE India"
        elif not sym_all.empty:
            recent = None
            for offset in range(10):
                check  = today - timedelta(days=offset)
                day_df = sym_all[sym_all["_date"] == check]
                if not day_df.empty:
                    recent = day_df.iloc[0]
                    break
            if recent is None:
                lat = sym_all[sym_all["_date"] == sym_all["_date"].max()]
                if not lat.empty:
                    recent = lat.iloc[0]
            if recent is None:
                return None
            cur_price  = round(float(recent.get("CLOSE_PRICE") or 0), 2)
            prev_close = round(float(recent.get("PREV_CLOSE")  or 0), 2)
            trade_date = recent["_date"]
            source     = "NSE Bhavcopy"
        else:
            # Both bhavcopy and equity_history unavailable — price comes from GetQuoteApi below
            cur_price = prev_close = None
            trade_date = today
            source     = "NSE GetQuoteApi"

        # --- 52W High/Low: GetQuoteApi PRIMARY → CH_52WEEK fallback → bhavcopy ---
        # GetQuoteApi is NSE's own quote endpoint — returns yearHigh, yearLow,
        # yearHightDt, yearLowDt. One call, always correct, works on Streamlit Cloud.
        _q52w = None
        for _ser in series_order:
            _q52w = _get_nse_52w(sym, _ser)
            if _q52w:
                break

        # When bhavcopy+equity_history both failed, GetQuoteApi is the only price source
        if source == "NSE GetQuoteApi":
            if _q52w and _q52w.get("cur_price"):
                cur_price  = _q52w["cur_price"]
                prev_close = _q52w.get("prev_close") or cur_price
            else:
                return None  # no data available at all

        if _q52w:
            wk_high   = _q52w["wk_high"]
            wk_high_d = _q52w["wk_high_d"]
            wk_low    = _q52w["wk_low"]
            wk_low_d  = _q52w["wk_low_d"]
        else:
            # Fallback A: CH_52WEEK fields from equity_history (server-side value)
            if eq_df is not None and not eq_df.empty:
                _last   = eq_df.iloc[-1]
                wk_high = round(float(_last["Wk52High"]), 2) if not pd.isna(_last["Wk52High"]) else None
                wk_low  = round(float(_last["Wk52Low"]),  2) if not pd.isna(_last["Wk52Low"])  else None
            else:
                wk_high = wk_low = None

            # Fallback B: bhavcopy idxmax/idxmin (may miss old files on Cloud)
            if wk_high is None or wk_low is None:
                if not sym_all.empty:
                    _hi = sym_all["HIGH_PRICE"].idxmax()
                    _lo = sym_all["LOW_PRICE"].idxmin()
                    wk_high = round(float(sym_all.loc[_hi, "HIGH_PRICE"]), 2)
                    wk_low  = round(float(sym_all.loc[_lo, "LOW_PRICE"]),  2)
                else:
                    return None

            if wk_high is None or wk_low is None:
                return None

            # Dates: multi-stage search
            _tol = 0.02
            wk_high_d = wk_low_d = None

            if not sym_all.empty:
                _hc = sym_all[abs(sym_all["HIGH_PRICE"] - wk_high) <= _tol]
                if not _hc.empty:
                    wk_high_d = _hc.loc[_hc["_date"].idxmax(), "_date"]
                _lc = sym_all[abs(sym_all["LOW_PRICE"] - wk_low) <= _tol]
                if not _lc.empty:
                    wk_low_d = _lc.loc[_lc["_date"].idxmax(), "_date"]

            if eq_df is not None and (wk_high_d is None or wk_low_d is None):
                if wk_high_d is None:
                    _hc2 = eq_df[abs(eq_df["High"] - wk_high) <= _tol]
                    if not _hc2.empty:
                        wk_high_d = _hc2.iloc[0]["_dt"].date()
                if wk_low_d is None:
                    _lc2 = eq_df[abs(eq_df["Low"] - wk_low) <= _tol]
                    if not _lc2.empty:
                        wk_low_d = _lc2.iloc[0]["_dt"].date()

            if wk_high_d is None or wk_low_d is None:
                _yr = today.year
                for _qs, _qe in [
                    (date(_yr, 1, 1), date(_yr, 3, 31)),
                    (date(_yr, 4, 1), date(_yr, 6, 30)),
                ]:
                    if _qe >= today - timedelta(days=10):
                        continue
                    if wk_high_d and wk_low_d:
                        break
                    for _ser in (series_order + ["IL"]):
                        try:
                            from nsepython import equity_history as _eqh2
                            _rq = _eqh2(sym, _ser,
                                        _qs.strftime("%d-%m-%Y"),
                                        _qe.strftime("%d-%m-%Y"))
                            if _rq is None or _rq.empty:
                                continue
                            _dq = pd.DataFrame({
                                "_dt":  pd.to_datetime(_rq["CH_TIMESTAMP"],       errors="coerce"),
                                "High": pd.to_numeric(_rq["CH_TRADE_HIGH_PRICE"], errors="coerce"),
                                "Low":  pd.to_numeric(_rq["CH_TRADE_LOW_PRICE"],  errors="coerce"),
                            }).dropna(subset=["_dt"]).sort_values("_dt")
                            if wk_high_d is None:
                                _hq = _dq[abs(_dq["High"] - wk_high) <= _tol]
                                if not _hq.empty:
                                    wk_high_d = _hq.iloc[0]["_dt"].date()
                            if wk_low_d is None:
                                _lq = _dq[abs(_dq["Low"] - wk_low) <= _tol]
                                if not _lq.empty:
                                    wk_low_d = _lq.iloc[0]["_dt"].date()
                            if wk_high_d and wk_low_d:
                                break
                        except Exception:
                            pass

            if wk_high_d is None:
                if not sym_all.empty:
                    wk_high_d = sym_all.loc[sym_all["HIGH_PRICE"].idxmax(), "_date"]
                elif eq_df is not None:
                    wk_high_d = eq_df.loc[eq_df["High"].idxmax(), "_dt"].date()
            if wk_low_d is None:
                if not sym_all.empty:
                    wk_low_d = sym_all.loc[sym_all["LOW_PRICE"].idxmin(), "_date"]
                elif eq_df is not None:
                    wk_low_d = eq_df.loc[eq_df["Low"].idxmin(), "_dt"].date()

        # --- Prev week High: bhavcopy, range based on actual calendar today ---
        prev_week_high, prev_wk_high_date = None, None
        if not sym_all.empty:
            pw_df = sym_all[(sym_all["_date"] >= pw_start) & (sym_all["_date"] <= pw_end)]
            if not pw_df.empty:
                pw_idx            = pw_df["HIGH_PRICE"].idxmax()
                prev_week_high    = round(float(pw_df.loc[pw_idx, "HIGH_PRICE"]), 2)
                prev_wk_high_date = pw_df.loc[pw_idx, "_date"]
        elif eq_df is not None:
            pw_df = eq_df[(eq_df["_dt"].dt.date >= pw_start) & (eq_df["_dt"].dt.date <= pw_end)]
            if not pw_df.empty:
                pw_idx            = pw_df["High"].idxmax()
                prev_week_high    = round(float(pw_df.loc[pw_idx, "High"]), 2)
                prev_wk_high_date = pw_df.loc[pw_idx, "_dt"].date()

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
                result = fut.result(timeout=30)
                if result is not None:
                    rows.append(result)
                else:
                    failed.append(sym.strip().upper())
            except Exception:
                failed.append(sym.strip().upper())

    info = f"NSE bhavcopy — latest data: {today:%d-%b-%Y}"
    return rows, failed, info


def fetch_all(use_demo, on_progress, ref_date=None):
    """Wrapper used by legacy Refresh Data flow. Delegates to fetch_symbols."""
    today = ref_date or datetime.now().date()
    if use_demo:
        return pd.DataFrame(demo_rows(today), columns=COLUMNS), [], "DEMO data (not real prices)"

    on_progress(0.05, "Downloading NSE bhavcopy data (cached for 20 h)…")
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
