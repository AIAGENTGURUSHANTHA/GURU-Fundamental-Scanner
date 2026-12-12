"""Offline tests for the REIT & InvIT Reference tab data layer.  Run: python tests/test_reit_reference.py"""
import os
import sys
from datetime import date

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.data import last_session
from src.data import reit_reference_tracker as rrt

SYM = "EMBASSY"
ENTRY = {"symbol": SYM, "name": "Embassy Office Parks REIT", "type": "REIT"}
BAR = {"symbol": SYM, "date": "2026-12-11", "open": 433.0, "high": 436.5, "low": 430.2, "close": 432.05,
       "prev_close": 426.67, "volume": 1000}


def _bhavcopy(last_day=date(2026, 12, 10)):
    """A year of daily rows for EMBASSY ending on `last_day`: price 400, a high of 460 on one old day."""
    days = [d for d in pd.bdate_range(end=last_day, periods=250).date]
    rows = [{"SYMBOL": SYM, "SERIES": "RR", "OPEN_PRICE": 400.0, "HIGH_PRICE": 405.0, "LOW_PRICE": 395.0,
             "CLOSE_PRICE": 400.0, "PREV_CLOSE": 400.0, "_date": d} for d in days]
    rows[10].update(HIGH_PRICE=460.0)
    rows[-1].update(CLOSE_PRICE=426.67)
    return pd.DataFrame(rows)


class Patched:
    def __init__(self, data, quote=None, bar=BAR, today=date(2026, 12, 12)):
        self.data, self.quote, self.bar, self.today = data, quote, bar, today

    def __enter__(self):
        self.keep = (rrt.load_nse_year_ref, rrt._get_nse_52w, rrt._today_ist, rrt.SYMBOL_REGISTRY, last_session._cache.copy(), rrt._fetch_eq_hist)
        fn = lambda: self.data
        fn.clear = lambda: None
        rrt.load_nse_year_ref = fn
        rrt._get_nse_52w = lambda sym, ser: self.quote
        rrt._today_ist = lambda: self.today
        rrt.SYMBOL_REGISTRY = [ENTRY]
        rrt._fetch_eq_hist = lambda *a, **k: None                # keep nsepython offline
        last_session._cache.clear()
        last_session._cache[SYM] = (float("inf"), self.bar)
        self._net, last_session._network = last_session._network, False      # cache only: no MCP call
        return self

    def __exit__(self, *a):
        rrt.load_nse_year_ref, rrt._get_nse_52w, rrt._today_ist, rrt.SYMBOL_REGISTRY, cache, rrt._fetch_eq_hist = self.keep
        last_session._cache.clear(); last_session._cache.update(cache)
        last_session._network = self._net

    def run(self):
        df, failed, info = rrt.fetch_all_ref(False, lambda *_: None)
        return df, failed


def test_previous_week_follows_the_shared_rule():
    assert rrt._prev_week_range(date(2026, 12, 12)) == (date(2026, 12, 7), date(2026, 12, 11))     # Saturday
    assert rrt._prev_week_range(date(2026, 12, 11)) == (date(2026, 11, 30), date(2026, 12, 4))     # Friday
    assert rrt._prev_week_range(date(2026, 12, 14)) == (date(2026, 12, 7), date(2026, 12, 11))     # Monday


def test_a_bhavcopy_a_session_behind_is_topped_up_with_the_official_close():
    with Patched(_bhavcopy()) as p:
        df, failed = p.run()
    r = df.iloc[0]
    assert not failed and r["Current Price"] == 432.05 and r["Previous Close"] == 426.67
    assert pd.Timestamp(r["Current Date"]).date() == date(2026, 12, 11)
    assert "MCP close" in r["Source"]


def test_the_topped_up_session_counts_in_the_previous_week_when_it_belongs_to_it():
    with Patched(_bhavcopy()) as p:                              # Saturday 12-Dec: week is 7..11 Dec; 11-Dec has the bar's high
        r = p.run()[0].iloc[0]
    assert r["Prev Week High"] == 436.5 and pd.Timestamp(r["Prev Week High Date"]).date() == date(2026, 12, 11)
    assert r["Prev Week Low"] == 395.0


def test_a_current_bhavcopy_is_left_alone():
    with Patched(_bhavcopy(date(2026, 12, 11))) as p:
        r = p.run()[0].iloc[0]
    assert r["Current Price"] == 426.67 and "MCP close" not in r["Source"]


def test_nses_published_52_week_figures_win_and_are_labelled():
    q = {"wk_high": 462.0, "wk_high_d": date(2026, 2, 11), "wk_low": 407.0, "wk_low_d": date(2026, 11, 3),
         "cur_price": 432.0, "prev_close": 426.0}
    with Patched(_bhavcopy(), quote=q) as p:
        r = p.run()[0].iloc[0]
    assert (r["52W Low"], r["52W High"]) == (407.0, 462.0) and r["Source"].endswith("+ quote API")


def test_without_the_quote_api_the_52_week_range_is_the_full_year_of_bhavcopy_not_one_day():
    with Patched(_bhavcopy(), quote=None) as p:
        r = p.run()[0].iloc[0]
    assert r["52W High"] == 460.0 and r["52W Low"] == 395.0
    assert pd.Timestamp(r["52W Low Date"]) != pd.Timestamp(r["52W High Date"])


def test_the_nse_lookup_never_falls_back_to_yahoo():
    import requests, yfinance
    asked = []
    real_s, real_t = requests.Session, yfinance.Ticker

    class Dead:
        def get(self, *a, **k): raise requests.ConnectionError("blocked")

    class T:
        def __init__(self, n): asked.append(n)
        def history(self, **k): return pd.DataFrame({"High": [80.85], "Low": [79.77], "Close": [80.5]}, index=pd.bdate_range(end="2026-12-11", periods=1))
    requests.Session, yfinance.Ticker = Dead, T
    try:
        assert rrt._get_nse_52w(SYM, "RR") is None and asked == []
    finally:
        requests.Session, yfinance.Ticker = real_s, real_t


def test_the_demo_rows_use_the_same_week():
    rows = rrt.demo_rows(date(2026, 12, 12))
    assert all(date(2026, 12, 7) <= r["Prev Week High Date"] <= date(2026, 12, 11) for r in rows)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
