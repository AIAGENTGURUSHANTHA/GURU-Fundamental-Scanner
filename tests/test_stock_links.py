"""Offline tests for row-selection + NSE / TradingView / Screener links on every securities table.

Run:  python tests/test_stock_links.py
"""
import os
import sys
from types import SimpleNamespace

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ui.stock_links import clean_symbol, links_for, selected_symbol, symbol_column


def test_symbols_are_cleaned_and_junk_is_rejected():
    assert clean_symbol(" sbin ") == "SBIN" and clean_symbol("🟢 NIFTYBEES") == "NIFTYBEES"
    assert clean_symbol("M&M") == "M&M" and clean_symbol("BAJAJ-AUTO") == "BAJAJ-AUTO"
    assert clean_symbol("—") is None and clean_symbol("") is None and clean_symbol(None) is None
    assert clean_symbol(float("nan")) is None and clean_symbol("nan") is None and clean_symbol("None") is None


def test_links_match_the_guru_magic_buttons_and_encode_special_characters():
    L = links_for("sbin")
    assert L["nse"] == "https://www.nseindia.in/get-quotes/equity?symbol=SBIN"
    assert L["tv"] == "https://in.tradingview.com/chart/?symbol=NSE%3ASBIN&interval=D"
    assert L["screener"] == "https://www.screener.in/company/SBIN/"
    assert "M%26M" in links_for("M&M")["tv"] and "M%26M" in links_for("M&M")["nse"]    # '&' must not break the URL
    assert links_for("—") is None


def test_symbol_column_is_found_case_insensitively_and_only_for_securities_tables():
    df = pd.DataFrame({"Rank": [1], "ETF": ["NIFTYBEES"], "Price": [1.0]})
    assert symbol_column(df, {}) == "ETF"
    assert symbol_column(pd.DataFrame({"symbol": ["A"]}), {}) == "symbol"
    assert symbol_column(pd.DataFrame({"Name": ["A"], "Qty": [1]}), {}) is None        # not a securities table
    assert symbol_column(pd.DataFrame({"Symbol": []}), {}) is None                      # empty
    assert symbol_column(df, {"column_config": {"ETF": None}}) is None                  # symbol column hidden
    assert symbol_column(df.style, {}) == "ETF"                                         # Styler input


def test_clicked_row_maps_back_to_its_symbol_even_for_a_styler():
    df = pd.DataFrame({"Symbol": ["AAA", "BBB", "CCC"], "P": [1, 2, 3]})
    ev = lambda rows: SimpleNamespace(selection=SimpleNamespace(rows=rows))
    assert selected_symbol(ev([1]), df, "Symbol") == "BBB"
    assert selected_symbol(ev([2]), df.style, "Symbol") == "CCC"
    assert selected_symbol(ev([]), df, "Symbol") is None and selected_symbol(None, df, "Symbol") is None


_APP = '''
import pandas as pd, streamlit as st
from src.ui.stock_links import install_stock_links
install_stock_links()
df = pd.DataFrame({"Symbol": ["NIFTYBEES", "GOLDBEES"], "Price": [1.0, 2.0]})
st.dataframe(df)                                             # securities table -> bar
for i in range(2):                                           # same call site twice -> no duplicate-widget error
    st.dataframe(df, hide_index=True)
st.dataframe(pd.DataFrame({"Name": ["x"], "Qty": [1]}))      # not a securities table -> untouched
st.dataframe(df, on_select="rerun", selection_mode="single-row", key="own")   # manages its own selection
st.dataframe(df.style.format({"Price": "{:.1f}"}))           # Styler
'''


def test_wrapper_adds_the_bar_to_securities_tables_only_and_never_clashes():
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_string(_APP).run()
    assert not at.exception, [str(e.value) for e in at.exception]
    labels = [b.label for b in at.button]
    assert labels.count("📈 NSE Chart") == 4 and labels.count("📊 TradingView") == 4 and labels.count("🔍 Screener.in") == 4
    assert all(b.disabled for b in at.button)                                         # nothing selected yet
    caps = [c.value for c in at.caption]
    assert sum("Click a row" in c for c in caps) == 4


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
