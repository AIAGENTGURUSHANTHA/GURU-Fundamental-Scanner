"""Freeze the leading identifying columns of every securities table (up to and including the price column).

Streamlit can pin columns (`column_config=...pinned=True`), so when a table is scrolled to the right the
"#", Symbol, Company and Current Price columns stay in view. `install_pinned_dataframe()` wraps
`st.dataframe` once so every table in the app (and in src/ modules) gets this without per-call edits.
"""
from typing import Any, Dict, List, Optional

# A table is "about securities" when it has one of these as a column.
_IDENT = {"symbol", "etf", "stock", "ticker", "etf nse code"}
# Columns that identify the row (used when a table has no price column near the left).
_ID_LIKE = _IDENT | {"company", "company name", "name"}
# Price column names, in order of preference.
_PRICE_PREFIXES = ("current price", "cmp", "ltp", "last price", "price (", "price", "close")

_MAX_PINNED = 6         # never freeze more than this many columns (keeps room to scroll)
_MAX_PRICE_POS = 5      # a price column further right than this is not pinned with the rest


def _pin_count(visible: List[str]) -> int:
    """How many leading columns to freeze (0 = leave the table alone)."""
    low = [c.strip().lower() for c in visible]
    if not any(c in _IDENT for c in low):
        return 0
    price_pos: Optional[int] = None
    for prefix in _PRICE_PREFIXES:
        for i, name in enumerate(low):
            if name.startswith(prefix):
                price_pos = i
                break
        if price_pos is not None:
            break
    if price_pos is not None and price_pos <= _MAX_PRICE_POS:
        n = price_pos + 1
    else:
        ids = [i for i, c in enumerate(low[:4]) if c in _ID_LIKE]
        n = (max(ids) + 1) if ids else 0
    return min(n, _MAX_PINNED)


def pin_leading_columns(data: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Return kwargs for st.dataframe with `pinned=True` added to the leading columns."""
    try:
        import pandas as pd
    except Exception:                                   # pragma: no cover
        return kwargs
    df = getattr(data, "data", data)                    # a Styler wraps the DataFrame
    if not isinstance(df, pd.DataFrame) or isinstance(df.columns, pd.MultiIndex):
        return kwargs
    cfg = dict(kwargs.get("column_config") or {})
    order = [str(c) for c in (kwargs.get("column_order") or list(df.columns))]
    visible = [c for c in order if cfg.get(c, True) is not None]          # a None config hides the column
    n = _pin_count(visible)
    if n <= 0:
        return kwargs
    for name in visible[:n]:
        cur = cfg.get(name)
        if cur is None:
            cfg[name] = {"pinned": True}
        elif isinstance(cur, str):                                        # a plain label
            cfg[name] = {"label": cur, "pinned": True}
        elif isinstance(cur, dict):
            cfg[name] = {**cur, "pinned": True}
    out = dict(kwargs)
    out["column_config"] = cfg
    return out


def install_pinned_dataframe() -> None:
    """Wrap st.dataframe once (safe to call on every Streamlit rerun)."""
    import streamlit as st
    if getattr(st.dataframe, "_pinned_wrapper", False):
        return
    original = st.dataframe

    def pinned_dataframe(data=None, *args, **kwargs):
        try:
            pinned_kwargs = pin_leading_columns(data, kwargs)
        except Exception:
            pinned_kwargs = kwargs
        if pinned_kwargs is not kwargs:
            try:
                return original(data, *args, **pinned_kwargs)
            except Exception:
                pass                                                      # older Streamlit without `pinned`
        return original(data, *args, **kwargs)

    pinned_dataframe._pinned_wrapper = True
    st.dataframe = pinned_dataframe
