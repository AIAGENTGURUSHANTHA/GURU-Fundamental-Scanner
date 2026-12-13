"""A tab group keeps its selected tab when the page re-runs.  Run: python tests/test_stable_tabs.py

Streamlit identifies an un-keyed tab group by its position, so a transient element above it (the "Scanning..." line of a
scan run) made the next run - e.g. the one a row click triggers - snap the group back to its first tab.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.ui import stable_tabs as T


def test_the_key_ignores_the_counts_in_the_labels_and_is_the_same_on_every_run():
    T.reset_counters()
    a = T.stable_key(["🟢 Bullish Harami (0)", "🟢 Bullish Engulfing (11)", "📋 All Scanned (50)"])
    T.reset_counters()
    b = T.stable_key(["🟢 Bullish Harami (3)", "🟢 Bullish Engulfing (0)", "📋 All Scanned (50)"])
    assert a == b and a.startswith("_tabs_") and "(" not in a


def test_two_groups_with_the_same_labels_get_different_keys():
    T.reset_counters()
    first = T.stable_key(["Open", "Closed"])
    second = T.stable_key(["Open", "Closed"])
    assert first != second
    T.reset_counters()
    assert T.stable_key(["Open", "Closed"]) == first                    # ... and the same ones again next run


def test_the_wrapper_adds_a_key_but_never_replaces_one_that_is_given():
    import streamlit as st
    real = st.tabs
    seen = []
    try:
        st.tabs = lambda tabs, *a, **k: seen.append(k) or []
        T.install_stable_tabs()
        st.tabs(["A (1)", "B"])
        st.tabs(["A (1)", "B"], key="mine")
        assert seen[0]["key"].startswith("_tabs_A") and seen[1]["key"] == "mine"
        T.install_stable_tabs()                                          # installing twice must not stack wrappers
        st.tabs(["C"])
        assert len(seen) == 3 and seen[2]["key"].startswith("_tabs_C")
    finally:
        st.tabs = real


def test_the_app_installs_it():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "install_stable_tabs()" in src


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
