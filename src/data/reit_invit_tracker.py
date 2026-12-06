"""
NSE REIT & InvIT data layer.

Data source: NSE bhavcopy archives ONLY
  URL: https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_DDMMYYYY.csv

Call load_nse_year() to get a full year of bhavcopy data (cached 20 h via st.cache_data).
Call fetch_all(use_demo, on_progress, ref_date) to get the processed metrics table.
Call fetch_symbols(symbols, ref_date) for user-supplied symbol list.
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
REIT_INVIT_SERIES = {"RR", "IV"}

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
    """Return (Mon, Fri) of the last completed calendar week before ref_date's week."""
    dow = ref_date.weekday()  # Mon=0
    cur_week_mon  = ref_date - timedelta(days=dow)
    prev_week_fri = cur_week_mon - timedelta(days=3)   # Friday of prev week
    prev_week_mon = cur_week_mon - timedelta(days=7)   # Monday of prev week
    return prev_week_mon, prev_week_fri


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

def _fetch_one_bhavcopy(d):
    url = BHAVCOPY_URL.format(date=d.strftime("%d%m%Y"))
    try:
        r = requests.get(url, timeout=15, headers=BHAVCOPY_HEADERS)
        if r.status_code != 200:
            return None
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip() for c in df.columns]
        df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()
        df["SERIES"] = df["SERIES"].astype(str).str.strip()
        df = df[df["SERIES"].isin(REIT_INVIT_SERIES)].copy()
        if df.empty:
            return None
        for col in ["OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "PREV_CLOSE"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df["_date"] = d
        return df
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
def load_nse_year() -> pd.DataFrame:
    today    = datetime.now().date()
    yr_ago   = today - timedelta(days=366)
    weekdays = _all_weekdays(yr_ago, today)
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        parts = list(ex.map(_fetch_one_bhavcopy, weekdays))
    frames = [p for p in parts if p is not None]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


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

def fetch_all(use_demo, on_progress, ref_date=None):
    """Returns (DataFrame, failed_symbols_list, info_message)."""
    today = ref_date or datetime.now().date()

    if use_demo:
        return pd.DataFrame(demo_rows(today), columns=COLUMNS), [], "DEMO data (not real prices)"

    on_progress(0.05, "Downloading NSE bhavcopy data (cached for 20 h)…")
    all_data = load_nse_year()
    on_progress(0.90, "Computing prices and 52-week metrics…")

    if all_data.empty:
        return (
            pd.DataFrame(columns=COLUMNS),
            [e["symbol"] for e in SYMBOL_REGISTRY],
            "NSE archive unavailable",
        )

    latest_date = all_data["_date"].max()
    rows, failed = [], []
    total = len(SYMBOL_REGISTRY)

    for i, entry in enumerate(SYMBOL_REGISTRY, start=1):
        sym     = entry["symbol"]
        company = entry["name"]
        kind    = entry["type"]
        on_progress(0.90 + 0.10 * i / total, f"Processing {sym}…")

        sym_all = all_data[all_data["SYMBOL"] == sym]
        if sym_all.empty:
            failed.append(f"{sym} ({company})")
            continue

        recent = None
        for offset in range(10):
            check  = today - timedelta(days=offset)
            day_df = sym_all[sym_all["_date"] == check]
            if not day_df.empty:
                recent = day_df.iloc[0]
                break

        if recent is None:
            latest_sym = sym_all[sym_all["_date"] == sym_all["_date"].max()]
            if latest_sym.empty:
                failed.append(f"{sym} ({company})")
                continue
            recent = latest_sym.iloc[0]

        prev_close = recent["PREV_CLOSE"]
        cur_price  = recent["CLOSE_PRICE"]
        trade_date = recent["_date"]

        high_idx  = sym_all["HIGH_PRICE"].idxmax()
        low_idx   = sym_all["LOW_PRICE"].idxmin()
        wk_high   = sym_all.loc[high_idx, "HIGH_PRICE"]
        wk_high_d = sym_all.loc[high_idx, "_date"]
        wk_low    = sym_all.loc[low_idx,  "LOW_PRICE"]
        wk_low_d  = sym_all.loc[low_idx,  "_date"]

        # Prev week high — highest HIGH_PRICE in last full Mon-Fri week
        pw_start, pw_end = _get_prev_week_range(today)
        pw_df = sym_all[(sym_all["_date"] >= pw_start) & (sym_all["_date"] <= pw_end)]
        if not pw_df.empty:
            pw_idx            = pw_df["HIGH_PRICE"].idxmax()
            prev_week_high    = round(float(pw_df.loc[pw_idx, "HIGH_PRICE"]), 2)
            prev_wk_high_date = pw_df.loc[pw_idx, "_date"]
        else:
            prev_week_high, prev_wk_high_date = None, None

        rows.append(make_row(
            sym, company, kind,
            float(prev_close), float(cur_price),
            float(wk_low),  wk_low_d,
            float(wk_high), wk_high_d,
            prev_week_high, prev_wk_high_date,
            "NSE", trade_date,
        ))

    on_progress(1.0, "Done")
    info = f"NSE bhavcopy — latest data: {latest_date:%d-%b-%Y}"
    return pd.DataFrame(rows, columns=COLUMNS), failed, info


def fetch_symbols(symbols: list, ref_date=None) -> tuple:
    """Scan user-supplied REIT/InvIT symbols from bhavcopy. Returns (rows, failed, info)."""
    today    = ref_date or datetime.now().date()
    all_data = load_nse_year()
    if all_data.empty:
        return [], [str(s) for s in symbols], "NSE archive unavailable"

    name_map    = {e["symbol"]: (e["name"], e["type"]) for e in SYMBOL_REGISTRY}
    latest_date = all_data["_date"].max()
    rows, failed = [], []

    for raw_sym in symbols:
        sym     = str(raw_sym).strip().upper()
        sym_all = all_data[all_data["SYMBOL"] == sym]
        if sym_all.empty:
            failed.append(sym)
            continue

        company, kind = name_map.get(sym, (sym, "REIT/InvIT"))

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
                failed.append(sym)
                continue
            recent = lat.iloc[0]

        prev_close = recent.get("PREV_CLOSE") or 0
        cur_price  = recent.get("CLOSE_PRICE") or 0
        trade_date = recent["_date"]

        high_idx  = sym_all["HIGH_PRICE"].idxmax()
        low_idx   = sym_all["LOW_PRICE"].idxmin()
        wk_high   = sym_all.loc[high_idx, "HIGH_PRICE"]
        wk_high_d = sym_all.loc[high_idx, "_date"]
        wk_low    = sym_all.loc[low_idx,  "LOW_PRICE"]
        wk_low_d  = sym_all.loc[low_idx,  "_date"]

        pw_start, pw_end = _get_prev_week_range(today)
        pw_df = sym_all[(sym_all["_date"] >= pw_start) & (sym_all["_date"] <= pw_end)]
        if not pw_df.empty:
            pw_idx            = pw_df["HIGH_PRICE"].idxmax()
            prev_week_high    = round(float(pw_df.loc[pw_idx, "HIGH_PRICE"]), 2)
            prev_wk_high_date = pw_df.loc[pw_idx, "_date"]
        else:
            prev_week_high, prev_wk_high_date = None, None

        rows.append(make_row(
            sym, company, kind,
            float(prev_close), float(cur_price),
            float(wk_low), wk_low_d,
            float(wk_high), wk_high_d,
            prev_week_high, prev_wk_high_date,
            "NSE", trade_date,
        ))

    return rows, failed, f"NSE bhavcopy — latest: {latest_date:%d-%b-%Y}"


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
        "52W Low Date":      "{:%d-%b-%Y}",
        "52W High Date":     "{:%d-%b-%Y}",
        "Current Date":      "{:%d-%b-%Y}",
    }
    if "Prev Week High" in df.columns:
        fmt["Prev Week High"]    = "{:.2f}"
    if "Prev Wk High Date" in df.columns:
        fmt["Prev Wk High Date"] = "{:%d-%b-%Y}"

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
