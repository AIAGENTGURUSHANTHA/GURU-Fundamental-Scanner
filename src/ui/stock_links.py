"""Click a row in any securities table -> NSE Chart / TradingView / Screener.in buttons.

`install_stock_links()` wraps `st.dataframe` once, like `install_pinned_dataframe()`, so EVERY table
in the app (all tabs and pages, and tables added later) that has a Symbol / ETF / Stock / Ticker
column becomes single-row selectable and gets the same link bar the Guru Magic tables have.
Tables that already manage their own selection (pass `on_select`) are left exactly as they are.
"""
import re
import sys
from typing import Any, Dict, List, Optional
from urllib.parse import quote

_SYMBOL_COLS = ("symbol", "etf", "stock", "ticker", "etf nse code")      # case-insensitive column names
_VALID = re.compile(r"^[A-Z0-9][A-Z0-9&\-_.]{0,29}$")    # an NSE trading symbol (M&M, BAJAJ-AUTO, ...)

_NOT_SYMBOLS = {"NAN", "NONE", "NULL", "NA", "N/A"}
_counters: Dict[str, int] = {}


def reset_counters() -> None:
    """Forget the per-run call-site counters (called at the top of every script run)."""
    _counters.clear()


def clean_symbol(value: Any) -> Optional[str]:
    """'🟢 SBIN' / ' sbin ' -> 'SBIN'; anything that is not a trading symbol -> None."""
    if value is None or value != value:                  # None / NaN cell
        return None
    for token in reversed(str(value).replace("\u00a0", " ").split()):
        token = token.strip().upper().split(":")[-1]         # 'NSE:NIFTYBEES' -> 'NIFTYBEES'
        if token not in _NOT_SYMBOLS and _VALID.match(token):
            return token
    return None


def links_for(symbol: Any) -> Optional[Dict[str, str]]:
    sym = clean_symbol(symbol)
    if not sym:
        return None
    q = quote(sym, safe="")
    return {
        "symbol":   sym,
        "nse":      f"https://www.nseindia.in/get-quotes/equity?symbol={q}",
        "tv":       f"https://in.tradingview.com/chart/?symbol=NSE%3A{q}&interval=D",
        "screener": f"https://www.screener.in/company/{q}/",
    }


def symbol_column(data: Any, kwargs: Dict[str, Any]) -> Optional[str]:
    """Name of the table's symbol column, or None when it is not a securities table."""
    try:
        import pandas as pd
    except Exception:                                    # pragma: no cover
        return None
    df = getattr(data, "data", data)                     # a Styler wraps the DataFrame
    if not isinstance(df, pd.DataFrame) or df.empty or isinstance(df.columns, pd.MultiIndex):
        return None
    cfg = kwargs.get("column_config") or {}
    order = [str(c) for c in (kwargs.get("column_order") or list(df.columns))]
    for col in order:
        if col.strip().lower() in _SYMBOL_COLS and cfg.get(col, True) is not None and col in df.columns:
            return col
    return None


def selected_symbol(event: Any, data: Any, col: str) -> Optional[str]:
    """Symbol of the clicked row (the event's row numbers index the table that was passed in)."""
    try:
        rows: List[int] = list(event.selection.rows)
    except Exception:
        return None
    if not rows:
        return None
    df = getattr(data, "data", data)
    try:
        return clean_symbol(df.iloc[rows[0]][col])
    except Exception:
        return None


def _render_bar(st: Any, key: str, sym: Optional[str]) -> None:
    """Same bar as the Guru Magic tables: NSE Chart (primary), TradingView, Screener.in."""
    links = links_for(sym) if sym else None
    try:
        c1, c2, c3, _ = st.columns([2, 2, 2, 2])
        if links:
            c1.link_button("📈 NSE Chart", links["nse"], width="stretch", type="primary")
            c2.link_button("📊 TradingView", links["tv"], width="stretch")
            c3.link_button("🔍 Screener.in", links["screener"], width="stretch")
        else:
            c1.button("📈 NSE Chart", disabled=True, width="stretch", key=f"{key}_nse")
            c2.button("📊 TradingView", disabled=True, width="stretch", key=f"{key}_tv")
            c3.button("🔍 Screener.in", disabled=True, width="stretch", key=f"{key}_scr")
    except Exception:
        # nested too deep for columns, or an older Streamlit without width=: plain links work anywhere
        if links:
            st.markdown(f"[📈 NSE Chart]({links['nse']}) · [📊 TradingView]({links['tv']}) · "
                        f"[🔍 Screener.in]({links['screener']})")
    if links:
        st.caption(f"Selected: **{links['symbol']}**")
    else:
        st.caption("⬆️ Click a row in the table above to enable the NSE Chart / TradingView / Screener.in buttons")


def install_stock_links() -> None:
    """Wrap st.dataframe once (safe to call on every Streamlit rerun; also resets the key counters)."""
    import streamlit as st
    reset_counters()
    if getattr(st.dataframe, "_stock_links_wrapper", False):
        return
    inner = st.dataframe

    def dataframe_with_links(data=None, *args, **kwargs):
        try:
            if kwargs.get("on_select", "ignore") != "ignore" or kwargs.get("selection_mode"):
                return inner(data, *args, **kwargs)              # the table manages its own selection
            col = symbol_column(data, kwargs)
            if not col:
                return inner(data, *args, **kwargs)
            key = kwargs.get("key")
            if not key:
                f = sys._getframe(1)                             # call site: stable across reruns
                site = f"{f.f_code.co_filename.rsplit('/', 1)[-1]}:{f.f_lineno}"
                _counters[site] = _counters.get(site, 0) + 1
                key = f"_sl_{site}_{_counters[site]}"
            evt = inner(data, *args, **{**kwargs, "on_select": "rerun", "selection_mode": "single-row", "key": key})
        except Exception:
            return inner(data, *args, **kwargs)                  # e.g. an old Streamlit without on_select
        _render_bar(st, key, selected_symbol(evt, data, col))
        return evt

    dataframe_with_links._stock_links_wrapper = True
    st.dataframe = dataframe_with_links
