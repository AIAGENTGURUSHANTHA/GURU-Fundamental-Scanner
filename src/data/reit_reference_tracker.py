"""
NSE REIT & InvIT Reference Tracker — exact replica of the reference app logic.

Data source: NSE bhavcopy archives, topped up with NSE's official last session.
  URL: nsearchives.nseindia.com/products/content/sec_bhavdata_full_DDMMYYYY.csv

Logic:
  1. Download ~260 daily bhavcopy files for the past year (5 threads, no retry)
  2. Filter to Series RR (REIT) and IV (InvIT)
  3. If the (cached) bhavcopy is a session behind, add NSE's official bar for the latest completed
     session from the NSE MCP (src/data/last_session.py) -- same source as every other tab
  4. 52W High/Low: NSE's published figures (quote API); else idxmax/idxmin on the full year dataset
  5. Zone: 52W Low date more recent → GREEN; 52W High date more recent → RED
  6. Prev Week: the most recently completed Mon–Fri week (High + Low), the same rule as every
     Guru Magic tab (src/data/weeks.py): on a weekend that is the week that just ended

Cached 20 hours. Click Refresh to force re-download.
"""

import io
import concurrent.futures
from datetime import datetime, timedelta, date, timezone

import pandas as pd
import requests
import streamlit as st

from src.data import last_session as _last_session
from src.data import weeks as _weeks

# ----------------------------------------------------------------- constants
_BHAVCOPY_URL = (
    "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{date}.csv"
)
_BHAVCOPY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "*/*",
}
_REIT_INVIT_SERIES = {"RR", "IV"}

SYMBOL_REGISTRY = [
    {"symbol": "EMBASSY",   "name": "Embassy Office Parks REIT",                   "type": "REIT"},
    {"symbol": "KRT",       "name": "Knowledge Realty Trust",                      "type": "REIT"},
    {"symbol": "BIRET",     "name": "Brookfield India Real Estate Trust",          "type": "REIT"},
    {"symbol": "NXST",      "name": "Nexus Select Trust",                         "type": "REIT"},
    {"symbol": "MINDSPACE", "name": "Mindspace Business Parks REIT",              "type": "REIT"},
    {"symbol": "BAGMANE",   "name": "Bagmane Prime Office REIT",                  "type": "REIT"},
    {"symbol": "INDIGRID",  "name": "IndiGrid Infrastructure Trust",              "type": "InvIT"},
    {"symbol": "CUBEINVIT", "name": "Cube Highways Trust",                        "type": "InvIT"},
    {"symbol": "IRBINVIT",  "name": "IRB InvIT Fund",                             "type": "InvIT"},
    {"symbol": "PGINVIT",   "name": "PowerGrid Infrastructure Investment Trust",  "type": "InvIT"},
    {"symbol": "NHIT",      "name": "National Highways Infra Trust",              "type": "InvIT"},
]

COLUMNS = [
    "Symbol", "Company Name", "Type",
    "Open", "Previous Close", "Current Price", "% Change",
    "52W Low", "52W Low Date", "52W High", "52W High Date",
    "Current Date", "Zone",
    "Prev Week High", "Prev Week High Date",
    "Prev Week Low",  "Prev Week Low Date",
    "Source",
]
DATE_COLS = [
    "52W Low Date", "52W High Date", "Current Date",
    "Prev Week High Date", "Prev Week Low Date",
]
NUM_COLS = [
    "Open", "Previous Close", "Current Price", "% Change",
    "52W Low", "52W High",
    "Prev Week High", "Prev Week Low",
]


# ------------------------------------------------------------------ helpers

def _today_ist():
    """Today in IST — cloud servers run UTC, which lags a day until 05:30 IST."""
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()


def get_zone(low_date, high_date):
    if low_date is None or high_date is None:
        return "N/A"
    if low_date > high_date:
        return "GREEN"
    if high_date > low_date:
        return "RED"
    return "NEUTRAL"


def _prev_week_range(today):
    """(Mon, Fri) of the most recently completed trading week (shared rule: src/data/weeks.py)."""
    return _weeks.prev_week_bounds(today)


def _with_official_bar(sym_all: pd.DataFrame, sym: str) -> tuple:
    """(rows, topped_up). Append NSE's official bar for the latest completed session when the bhavcopy
    ends before it -- the bhavcopy download is cached for 20 h and is published late in the evening, so the
    table could otherwise show the previous session's close with no warning."""
    if sym_all.empty:
        return sym_all, False
    try:
        bar = _last_session.get_bar(sym)
        if not bar:
            return sym_all, False
        bar_day = date.fromisoformat(str(bar["date"])[:10])
        if sym_all["_date"].max() >= bar_day:
            return sym_all, False
        close = float(bar["close"])
        def _f(k):
            v = bar.get(k)
            return float(v) if v is not None else close
        row = {"SYMBOL": sym, "SERIES": sym_all["SERIES"].iloc[-1], "OPEN_PRICE": _f("open"),
               "HIGH_PRICE": _f("high"), "LOW_PRICE": _f("low"), "CLOSE_PRICE": close,
               "PREV_CLOSE": float(bar["prev_close"]) if bar.get("prev_close") else float(sym_all["CLOSE_PRICE"].iloc[-1]),
               "_date": bar_day}
        return pd.concat([sym_all, pd.DataFrame([row])], ignore_index=True), True
    except Exception:
        return sym_all, False


def make_row(symbol, company_name, kind,
             open_, prev, cur,
             low, low_date, high, high_date,
             source, today,
             pw_high=None, pw_high_date=None,
             pw_low=None,  pw_low_date=None):
    pct = round((cur - prev) / prev * 100, 2) if (prev and cur is not None) else None
    return {
        "Symbol":              symbol,
        "Company Name":        company_name,
        "Type":                kind,
        "Open":                open_,
        "Previous Close":      prev,
        "Current Price":       cur,
        "% Change":            pct,
        "52W Low":             low,
        "52W Low Date":        low_date,
        "52W High":            high,
        "52W High Date":       high_date,
        "Current Date":        today,
        "Zone":                get_zone(low_date, high_date),
        "Prev Week High":      pw_high,
        "Prev Week High Date": pw_high_date,
        "Prev Week Low":       pw_low,
        "Prev Week Low Date":  pw_low_date,
        "Source":              source,
    }


def demo_rows(today):
    d = lambda n: today - timedelta(days=n)
    pw_start, pw_end = _prev_week_range(today)
    sample = [
        ("EMBASSY",   "Embassy Office Parks REIT",                  "REIT",  410.0, 408.5, 412.3, 340.1, d(300), 421.0, d(20),  413.5, 407.2),
        ("KRT",       "Knowledge Realty Trust",                     "REIT",  108.0, 107.0, 110.5,  92.0, d(200), 118.0, d(15),  109.8, 106.5),
        ("BIRET",     "Brookfield India Real Estate Trust",         "REIT",  325.0, 326.0, 322.4, 290.0,  d(15), 345.0, d(200), 327.0, 321.0),
        ("NXST",      "Nexus Select Trust",                        "REIT",  152.0, 151.0, 153.6, 120.0, d(330), 160.0, d(40),  154.2, 150.5),
        ("MINDSPACE", "Mindspace Business Parks REIT",             "REIT",  395.0, 393.0, 391.2, 330.0, d(280), 405.0, d(10),  396.0, 390.1),
        ("BAGMANE",   "Bagmane Prime Office REIT",                 "REIT",  100.0,  99.0, 101.5,  85.0, d(180), 112.0, d(30),  102.0,  98.5),
        ("INDIGRID",  "IndiGrid Infrastructure Trust",             "InvIT", 158.0, 157.0, 156.1, 138.0,  d(12), 165.0, d(150), 159.0, 155.8),
        ("CUBEINVIT", "Cube Highways Trust",                       "InvIT", 148.0, 147.0, 150.0, 120.0,  d(90), 165.0, d(163), 153.9, 152.0),
        ("IRBINVIT",  "IRB InvIT Fund",                            "InvIT",  62.0,  61.5,  60.9,  55.0,   d(8),  72.0, d(250),  63.5,  60.5),
        ("PGINVIT",   "PowerGrid Infrastructure Investment Trust", "InvIT",  96.0,  95.0,  97.2,  85.0, d(260),  99.5,  d(5),   97.8,  95.5),
        ("NHIT",      "National Highways Infra Trust",             "InvIT", 169.0, 169.0, 169.0, 165.0, d(120), 172.0, d(45),  170.5, 168.0),
    ]
    rows = []
    for i, (s, n, k, o, p, c, lo, lod, hi, hid, pw_hi, pw_lo) in enumerate(sample):
        pw_high_date = pw_start + timedelta(days=(i * 2) % 5)
        pw_low_date  = pw_end   - timedelta(days=(i * 2) % 5)
        rows.append(make_row(s, n, k, o, p, c, lo, lod, hi, hid, "Demo", today,
                             pw_high=pw_hi, pw_high_date=pw_high_date,
                             pw_low=pw_lo,  pw_low_date=pw_low_date))
    return rows


# ---------------------------------------------------- NSE bhavcopy download
def _fetch_one_bhavcopy(d: date):
    date_str = d.strftime("%d%m%Y")
    # Try .com first (known bhavcopy format), fall back to .in
    _urls = [
        _BHAVCOPY_URL.format(date=date_str),
        f"https://nsearchives.nseindia.in/products/content/sec_bhavdata_full_{date_str}.csv",
    ]
    for url in _urls:
        try:
            r = requests.get(url, timeout=15, headers=_BHAVCOPY_HEADERS)
            if r.status_code != 200:
                continue
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip() for c in df.columns]
            # Validate expected columns (guards against HTML error pages parsed as CSV)
            if "SYMBOL" not in df.columns or "SERIES" not in df.columns:
                continue  # wrong format — try next domain
            df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()
            df["SERIES"] = df["SERIES"].astype(str).str.strip()
            df = df[df["SERIES"].isin(_REIT_INVIT_SERIES)].copy()
            if df.empty:
                continue  # file valid but no REIT/InvIT data — try next domain
            for col in ["OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "PREV_CLOSE"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            df["_date"] = d
            return df
        except Exception:
            continue
    return None


def _get_nse_52w(sym: str, series: str) -> dict | None:
    """
    Fetch 52W High/Low value AND date from NSE's GetQuoteApi (NSE only; no Yahoo fallback).
    Returns {'wk_high', 'wk_high_d', 'wk_low', 'wk_low_d'} or None.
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

    # NSE only: a Yahoo/BSE history must never pass as NSE data (it once gave a one-day "52-week" range)
    return None


def _fetch_eq_hist(sym: str, series: str, today: date) -> pd.DataFrame | None:
    """
    Fetch 380 days of equity_history for sym/series.
    Returns DataFrame with _dt, High, Low, Wk52High, Wk52Low columns, or None.
    """
    try:
        from nsepython import equity_history
        start = today - timedelta(days=380)
        raw = equity_history(sym, series,
                             start.strftime("%d-%m-%Y"),
                             today.strftime("%d-%m-%Y"))
        if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
            return None
        _wk52h = (pd.to_numeric(raw["CH_52WEEK_HIGH_PRICE"], errors="coerce")
                  if "CH_52WEEK_HIGH_PRICE" in raw.columns else float("nan"))
        _wk52l = (pd.to_numeric(raw["CH_52WEEK_LOW_PRICE"],  errors="coerce")
                  if "CH_52WEEK_LOW_PRICE"  in raw.columns else float("nan"))
        df = pd.DataFrame({
            "_dt":      pd.to_datetime(raw["CH_TIMESTAMP"], errors="coerce"),
            "High":     pd.to_numeric(raw["CH_TRADE_HIGH_PRICE"], errors="coerce"),
            "Low":      pd.to_numeric(raw["CH_TRADE_LOW_PRICE"],  errors="coerce"),
            "Wk52High": _wk52h,
            "Wk52Low":  _wk52l,
        }).dropna(subset=["_dt"]).sort_values("_dt")
        return df if not df.empty else None
    except Exception:
        return None



def _all_weekdays(start: date, end: date):
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


@st.cache_data(ttl=20 * 3600, show_spinner=False)
def load_nse_year_ref() -> pd.DataFrame:
    """
    Download one year of NSE bhavcopy (all weekdays) in parallel, 5 threads.
    Filters to RR + IV series only. Cached 20 hours.
    """
    today    = _today_ist()
    yr_ago   = today - timedelta(days=366)
    weekdays = _all_weekdays(yr_ago, today)

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        parts = list(ex.map(_fetch_one_bhavcopy, weekdays))

    frames = [p for p in parts if p is not None]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


# ------------------------------------------------------------- main fetch
def fetch_all_ref(use_demo: bool, on_progress) -> tuple:
    """Returns (DataFrame, failed_symbols, info_message) using reference logic."""
    today = _today_ist()

    if use_demo:
        return pd.DataFrame(demo_rows(today), columns=COLUMNS), [], "DEMO data (not real prices)"

    on_progress(0.05, "Downloading NSE bhavcopy data (cached 20 h)…")
    all_data = load_nse_year_ref()
    on_progress(0.90, "Computing prices and 52-week metrics…")

    if all_data.empty:
        load_nse_year_ref.clear()   # don't keep an empty result (NSE blocked/down) cached for 20 h
        return (
            pd.DataFrame(columns=COLUMNS),
            [e["symbol"] for e in SYMBOL_REGISTRY],
            "NSE archive unavailable",
        )

    latest_date = all_data["_date"].max()
    pw_start, pw_end = _prev_week_range(today)
    rows, failed = [], []
    total = len(SYMBOL_REGISTRY)
    try:                                           # one MCP session for every symbol (fails soft)
        _last_session.prefetch([e["symbol"] for e in SYMBOL_REGISTRY])
    except Exception:
        pass

    for i, entry in enumerate(SYMBOL_REGISTRY, start=1):
        sym, company, kind = entry["symbol"], entry["name"], entry["type"]
        on_progress(0.90 + 0.10 * i / total, f"Processing {sym}…")

        sym_all = all_data[all_data["SYMBOL"] == sym]
        series_order = ["RR", "IV"] if kind == "REIT" else ["IV", "RR"]
        sym_all, _topped = _with_official_bar(sym_all, sym)

        if sym_all.empty:
            # Bhavcopy has no data for this symbol — try GetQuoteApi for all data
            _q52w = None
            for _ser in series_order:
                _q52w = _get_nse_52w(sym, _ser)
                if _q52w:
                    break
            if _q52w and _q52w.get("cur_price"):
                rows.append(make_row(
                    sym, company, kind,
                    _q52w.get("cur_price"),
                    _q52w.get("prev_close") or _q52w["cur_price"],
                    _q52w["cur_price"],
                    _q52w["wk_low"],  _q52w["wk_low_d"],
                    _q52w["wk_high"], _q52w["wk_high_d"],
                    "NSE GetQuoteApi", today,
                ))
            else:
                failed.append(f"{sym} ({company})")
            continue

        # Most-recent trading day prices (look back up to 10 days)
        recent = None
        for offset in range(10):
            check  = today - timedelta(days=offset)
            day_df = sym_all[sym_all["_date"] == check]
            if not day_df.empty:
                recent = day_df.iloc[0]
                break
        if recent is None:
            lat = sym_all[sym_all["_date"] == sym_all["_date"].max()]
            if lat.empty:
                failed.append(f"{sym} ({company})")
                continue
            recent = lat.iloc[0]

        open_price = float(recent["OPEN_PRICE"])
        prev_close = float(recent["PREV_CLOSE"])
        cur_price  = float(recent["CLOSE_PRICE"])
        trade_date = recent["_date"]

        # --- 52W VALUES + DATES: GetQuoteApi PRIMARY → equity_history → bhavcopy ---
        _q52w = None
        for _ser in series_order:
            _q52w = _get_nse_52w(sym, _ser)
            if _q52w:
                break

        _source = "NSE Bhavcopy" + (" + MCP close" if _topped else "")
        if _q52w:
            wk_high   = _q52w["wk_high"]
            wk_high_d = _q52w["wk_high_d"]
            wk_low    = _q52w["wk_low"]
            wk_low_d  = _q52w["wk_low_d"]
            _source  += " + quote API"                 # 52W figures are NSE's published ones
        else:
            # Fallback A: equity_history CH_52WEEK values
            eq_df = None
            for _ser in series_order:
                eq_df = _fetch_eq_hist(sym, _ser, today)
                if eq_df is not None:
                    break
            if eq_df is not None and not eq_df.empty:
                _last   = eq_df.iloc[-1]
                wk_high = round(float(_last["Wk52High"]), 2) if not pd.isna(_last["Wk52High"]) else None
                wk_low  = round(float(_last["Wk52Low"]),  2) if not pd.isna(_last["Wk52Low"])  else None
            else:
                wk_high = wk_low = None

            # Fallback B: bhavcopy idxmax/idxmin
            if wk_high is None or wk_low is None:
                hi_idx  = sym_all["HIGH_PRICE"].idxmax()
                lo_idx  = sym_all["LOW_PRICE"].idxmin()
                wk_high = round(float(sym_all.loc[hi_idx, "HIGH_PRICE"]), 2)
                wk_low  = round(float(sym_all.loc[lo_idx, "LOW_PRICE"]),  2)

            # Dates: multi-stage search
            _tol = 0.02
            wk_high_d = wk_low_d = None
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
                            from nsepython import equity_history as _eqh
                            _rq = _eqh(sym, _ser,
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
                wk_high_d = sym_all.loc[sym_all["HIGH_PRICE"].idxmax(), "_date"]
            if wk_low_d is None:
                wk_low_d  = sym_all.loc[sym_all["LOW_PRICE"].idxmin(),  "_date"]

        # Prev-week High/Low
        pw_data = sym_all[(sym_all["_date"] >= pw_start) & (sym_all["_date"] <= pw_end)]
        pw_high = pw_high_date = None
        pw_low  = pw_low_date  = None
        if not pw_data.empty:
            pw_hi_idx    = pw_data["HIGH_PRICE"].idxmax()
            pw_lo_idx    = pw_data["LOW_PRICE"].idxmin()
            pw_high      = float(pw_data.loc[pw_hi_idx, "HIGH_PRICE"])
            pw_high_date = pw_data.loc[pw_hi_idx, "_date"]
            pw_low       = float(pw_data.loc[pw_lo_idx, "LOW_PRICE"])
            pw_low_date  = pw_data.loc[pw_lo_idx, "_date"]

        rows.append(make_row(
            sym, company, kind,
            open_price, prev_close, cur_price,
            wk_low, wk_low_d, wk_high, wk_high_d,
            _source, trade_date,
            pw_high=pw_high, pw_high_date=pw_high_date,
            pw_low=pw_low,   pw_low_date=pw_low_date,
        ))

    on_progress(1.0, "Done")
    info = f"NSE bhavcopy — latest data: {latest_date:%d-%b-%Y}"
    return pd.DataFrame(rows, columns=COLUMNS), failed, info


# --------------------------------------------------------- display helpers
def prepare(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for c in DATE_COLS:
        df[c] = pd.to_datetime(df[c], errors="coerce")
    for c in NUM_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    # (Current Price - Prev Week High) / Prev Week High x 100, placed after the prev-week-high date
    pwh = df["Prev Week High"].where(df["Prev Week High"] > 0)
    pct = ((df["Current Price"] - pwh) / pwh * 100).round(2)
    df.insert(df.columns.get_loc("Prev Week High Date") + 1, "% from Prev Wk High", pct)
    return df


def _style_zone(v):
    if v == "GREEN":
        return "background-color:#C6EFCE;color:#006100;font-weight:bold"
    if v == "RED":
        return "background-color:#FFC7CE;color:#9C0006;font-weight:bold"
    return ""


def _style_pct(v):
    if pd.isna(v):
        return ""
    return "color:#0a8a3a" if v > 0 else ("color:#c62828" if v < 0 else "")


_FMT = {
    "Open":                "{:.2f}",
    "Previous Close":      "{:.2f}",
    "Current Price":       "{:.2f}",
    "% Change":            "{:+.2f}%",
    "52W Low":             "{:.2f}",
    "52W High":            "{:.2f}",
    "52W Low Date":        "{:%d-%b-%Y}",
    "52W High Date":       "{:%d-%b-%Y}",
    "Current Date":        "{:%d-%b-%Y}",
    "Prev Week High":      "{:.2f}",
    "Prev Week High Date": "{:%d-%b-%Y}",
    "% from Prev Wk High": "{:+.2f}%",
    "Prev Week Low":       "{:.2f}",
    "Prev Week Low Date":  "{:%d-%b-%Y}",
}


def show_table(df: pd.DataFrame, empty_msg: str = "No rows to show.", key_prefix: str = "ref"):
    if df.empty:
        st.info(empty_msg)
        return

    df = df.reset_index(drop=True)

    c1, c2, c3 = st.columns(3)
    c1.metric("Total",          len(df))
    c2.metric("🟢 Green zone", int((df["Zone"] == "GREEN").sum()))
    c3.metric("🔴 Red zone",   int((df["Zone"] == "RED").sum()))

    styler   = df.style
    cell_map = getattr(styler, "map", None) or styler.applymap
    styler   = cell_map(_style_zone, subset=["Zone"])
    cell_map = getattr(styler, "map", None) or styler.applymap
    styler   = cell_map(_style_pct,  subset=["% Change", "% from Prev Wk High"])
    styler   = styler.format(_FMT, na_rep="-")
    evt = st.dataframe(styler, hide_index=True, use_container_width=True,
                       on_select="rerun", selection_mode="single-row",
                       key=f"{key_prefix}_tbl")

    _sr = evt.selection.rows if hasattr(evt, "selection") else []
    _ss = df.iloc[_sr[0]]["Symbol"] if _sr else None
    _nc1, _nc2, _nc3 = st.columns(3)
    if _ss:
        with _nc1:
            st.link_button("📈 NSE Chart",
                           f"https://www.nseindia.in/get-quotes/equity?symbol={_ss}",
                           use_container_width=True, type="primary")
        with _nc2:
            st.link_button("📊 TradingView",
                           f"https://in.tradingview.com/chart/?symbol=NSE%3A{_ss}&interval=D",
                           use_container_width=True)
        with _nc3:
            st.link_button("🔍 Screener.in",
                           f"https://www.screener.in/company/{_ss}/",
                           use_container_width=True)
    else:
        with _nc1:
            st.button("📈 NSE Chart",    disabled=True, use_container_width=True, key=f"{key_prefix}_nse_dis")
        with _nc2:
            st.button("📊 TradingView", disabled=True, use_container_width=True, key=f"{key_prefix}_tv_dis")
        with _nc3:
            st.link_button("🔍 Screener.in", "https://www.screener.in", use_container_width=True)
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")


def raw_to_csv_bytes(raw_df: pd.DataFrame) -> bytes:
    df = raw_df.copy()
    df = df.rename(columns={"_date": "DATE"})
    df["DATE"] = df["DATE"].apply(
        lambda d: d.strftime("%d-%b-%Y") if hasattr(d, "strftime") else d
    )
    priority = ["DATE", "SYMBOL", "SERIES",
                "OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "PREV_CLOSE"]
    rest = [c for c in df.columns if c not in priority]
    df = df[priority + rest]
    df = df.sort_values(["SYMBOL", "DATE"], ascending=[True, False])
    return df.to_csv(index=False).encode("utf-8")


def to_excel_bytes(df: pd.DataFrame) -> bytes:
    import io as _io
    buf = _io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="REIT_InvIT")
        ws = writer.sheets["REIT_InvIT"]
        from openpyxl.styles import PatternFill
        green    = PatternFill("solid", fgColor="C6EFCE")
        red_fill = PatternFill("solid", fgColor="FFC7CE")
        zone_col = list(df.columns).index("Zone") + 1
        for r in range(2, len(df) + 2):
            cell = ws.cell(row=r, column=zone_col)
            if cell.value == "GREEN":
                cell.fill = green
            elif cell.value == "RED":
                cell.fill = red_fill
        for col in ws.columns:
            width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
            ws.column_dimensions[col[0].column_letter].width = min(width + 3, 45)
    return buf.getvalue()
