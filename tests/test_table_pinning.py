"""Offline tests for column freezing.  Run: python tests/test_table_pinning.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
from src.ui.table_pinning import pin_leading_columns, install_pinned_dataframe


def df(*cols):
    return pd.DataFrame([[0] * len(cols)], columns=list(cols))


def pinned(data, **kw):
    cfg = pin_leading_columns(data, kw).get("column_config") or {}
    return [c for c, v in cfg.items() if isinstance(v, dict) and v.get("pinned")]


def test_darvas_style_screener_table():
    d = df("#", "Symbol", "Company", "Current Price (₹)", "Prev Close (₹)", "% Chg", "52W Low (₹)")
    assert pinned(d) == ["#", "Symbol", "Company", "Current Price (₹)"]


def test_reit_tables():
    assert pinned(df("#", "Symbol", "Company", "Type", "Current Price (₹)", "Prev Close (₹)")) == \
        ["#", "Symbol", "Company", "Type", "Current Price (₹)"]
    ref = df("Symbol", "Company Name", "Type", "Open", "Previous Close", "Current Price", "% Change")
    assert pinned(ref) == ["Symbol", "Company Name", "Type", "Open", "Previous Close", "Current Price"]


def test_other_price_names():
    assert pinned(df("Symbol", "Company", "Price (₹)", "Change")) == ["Symbol", "Company", "Price (₹)"]
    assert pinned(df("Symbol", "Name", "LTP (₹)", "Vol")) == ["Symbol", "Name", "LTP (₹)"]
    assert pinned(df("ETF", "Close (₹)", "20 DMA")) == ["ETF", "Close (₹)"]


def test_no_price_column_still_freezes_the_identity_columns():
    assert pinned(df("ID", "Symbol", "Company", "Txn", "Buy Date", "Buy Qty", "Remaining")) == ["ID", "Symbol", "Company"]


def test_far_right_price_does_not_freeze_half_the_table():
    d = df("ID", "Symbol", "Company", "Txn", "Buy Date", "Buy Price", "Buy Qty", "Sell Qty", "Current Price")
    assert pinned(d) == ["ID", "Symbol", "Company"]


def test_tables_that_are_not_about_securities_are_untouched():
    d = df("Phone", "Name", "Role", "Joined")
    assert pin_leading_columns(d, {"hide_index": True}) == {"hide_index": True}
    assert pin_leading_columns([1, 2, 3], {}) == {}


def test_existing_column_config_is_kept_and_extended():
    d = df("#", "Symbol", "Company", "Current Price (₹)", "% Chg")
    out = pin_leading_columns(d, {"column_config": {
        "Current Price (₹)": {"label": "CMP", "type_config": {"type": "number"}},
        "Company": "Name",
        "% Chg": {"label": "Change"}}})["column_config"]
    assert out["Current Price (₹)"] == {"label": "CMP", "type_config": {"type": "number"}, "pinned": True}
    assert out["Company"] == {"label": "Name", "pinned": True}
    assert out["% Chg"] == {"label": "Change"}                       # not pinned, not damaged


def test_hidden_columns_and_column_order_are_respected():
    d = df("#", "Symbol", "Company", "Current Price (₹)", "Secret")
    assert pinned(d, column_config={"#": None}) == ["Symbol", "Company", "Current Price (₹)"]   # hidden "#" is skipped
    assert pinned(d, column_order=["Symbol", "Current Price (₹)", "Company"]) == ["Symbol", "Current Price (₹)"]


def test_styler_input():
    d = df("Symbol", "Company", "Current Price", "x")
    assert pinned(d.style.format({"x": "{:.1f}"})) == ["Symbol", "Company", "Current Price"]


def test_install_is_idempotent():
    import streamlit as st
    install_pinned_dataframe(); first = st.dataframe
    install_pinned_dataframe()
    assert st.dataframe is first and getattr(first, "_pinned_wrapper", False)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
