"""Offline tests for the on-screen stale Trading Day notice.  Run: python tests/test_stale_notice.py"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.ui.stale_notice import stale_message

LATEST = date(2026, 12, 10)


def test_an_older_trading_day_is_flagged():
    m = stale_message("Trading Day", "2026-12-09", LATEST)
    assert m and "2026-12-10" in m and "Refresh" in m
    assert stale_message("Trading Day Used", "2026-12-09", LATEST)


def test_current_or_unrelated_metrics_are_left_alone():
    assert stale_message("Trading Day", "2026-12-10", LATEST) is None
    assert stale_message("Trading Day", "2026-12-11", LATEST) is None          # newer than the MCP knows: fine
    assert stale_message("ETFs Scanned", "163", LATEST) is None
    assert stale_message("Trading Day", "—", LATEST) is None                   # no date at all
    assert stale_message("Trading Day", "2026-12-09", None) is None            # official date unavailable: silent


def test_wrapper_renders_the_notice_under_the_metric_and_changes_nothing_else():
    from unittest import mock
    from streamlit.testing.v1 import AppTest
    app = (
        "import streamlit as st\n"
        "from src.ui.stale_notice import install_stale_notice\n"
        "install_stale_notice()\n"
        "c1, c2 = st.columns(2)\n"
        "c1.metric('ETFs Scanned', 163)\n"
        "c2.metric('Trading Day', '2026-12-09')\n"
        "st.metric('Trading Day', '2026-12-10')\n"
    )
    with mock.patch("src.data.last_session.latest_session_date", return_value=LATEST):
        at = AppTest.from_string(app).run()
    assert not at.exception
    assert len(at.metric) == 3
    notes = [c.value for c in at.caption]
    assert len(notes) == 1 and "2026-12-10" in notes[0]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
