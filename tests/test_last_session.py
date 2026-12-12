"""Offline tests for the stale-history guard (a Thursday close shown as Wednesday on Friday morning).

Run:  python tests/test_last_session.py
"""
import os
import sys
from datetime import date

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.data.last_session import patch_history
from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
from scripts.verify_freshness import is_stale, majority_date, outside_week, rows_behind

BAR = {"symbol": "X", "date": "2026-12-10", "open": 293.74, "high": 296.75, "low": 293.55,
       "close": 294.05, "prev_close": 296.03, "volume": 4729517}


def _yahoo(days, closes, tz=None, nan_last=False):
    idx = pd.DatetimeIndex(pd.to_datetime(days)).tz_localize(tz) if tz else pd.to_datetime(days)
    df = pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes, "Volume": 1.0,
                       "Dividends": 0.0}, index=idx)
    if nan_last:
        df.iloc[-1, :4] = float("nan")
    return df


def test_trailing_nan_row_is_replaced_by_the_official_bar():
    """The real incident: Yahoo had a 12-10 row with all-NaN prices, so the last valid close was 12-09."""
    h = _yahoo(["2026-12-08", "2026-12-09", "2026-12-10"], [296.29, 296.03, 0.0], nan_last=True)
    out = patch_history("X", h, date(2026, 12, 11), bar=BAR)
    assert out["Close"].notna().all()
    assert out.index[-1].date() == date(2026, 12, 10) and out["Close"].iloc[-1] == 294.05
    assert out["High"].iloc[-1] == 296.75 and out["Volume"].iloc[-1] == 4729517
    assert len(out) == 3                                           # replaced, not duplicated


def test_history_that_ends_a_session_early_gets_the_bar_appended():
    h = _yahoo(["2026-12-08", "2026-12-09"], [296.29, 296.03])
    out = patch_history("X", h, date(2026, 12, 11), bar=BAR)
    assert [d.date().isoformat() for d in out.index] == ["2026-12-08", "2026-12-09", "2026-12-10"]
    assert not out.index.duplicated().any()


def test_timezone_aware_yahoo_index_is_handled():
    h = _yahoo(["2026-12-08", "2026-12-09"], [296.29, 296.03], tz="Asia/Kolkata")
    out = patch_history("X", h, date(2026, 12, 11), bar=BAR)
    assert out.index.tz is None and out.index[-1].date() == date(2026, 12, 10)


def test_current_history_is_left_alone():
    h = _yahoo(["2026-12-09", "2026-12-10"], [296.03, 294.04])
    out = patch_history("X", h, date(2026, 12, 11), bar=BAR)
    assert out is h                                                # already has 12-10: untouched


def test_an_older_reference_date_is_never_overwritten_with_a_newer_bar():
    h = _yahoo(["2026-12-08", "2026-12-09"], [296.29, 296.03])
    out = patch_history("X", h, date(2026, 12, 9), bar=BAR)        # user picked 12-09
    assert out is h


def test_no_official_bar_means_no_change():
    h = _yahoo(["2026-12-08", "2026-12-09"], [296.29, 296.03])
    import src.data.last_session as ls
    ls._cache["NOBAR"] = (float("inf"), None)                      # MCP could not answer
    assert patch_history("NOBAR", h, date(2026, 12, 11)) is h


def test_etf_dma_trading_day_is_the_latest_session_even_when_yahoo_is_stale():
    """End to end through the fetcher the ETF tab uses: stale Yahoo -> official 12-10 close and DMA."""
    closes = [100.0 + i for i in range(30)]                        # 30 sessions ending 12-09
    days = pd.bdate_range(end="2026-12-09", periods=30)
    h = pd.DataFrame({"Close": closes}, index=days)
    import src.data.last_session as ls
    ls._cache["ZZETF"] = (float("inf"), {**BAR, "symbol": "ZZETF", "close": 200.0})
    r = DailyDukaanFetcher._calc("ZZETF", "Test ETF", h, date(2026, 12, 11))
    assert r.ref_date == "2026-12-10" and r.current_price == 200.0
    assert r.dma20 == round(sum(closes[-19:] + [200.0]) / 20, 2)   # DMA includes the new close


def test_network_can_be_switched_off_so_nightly_sections_open_no_extra_mcp_sessions():
    import src.data.last_session as ls
    h = _yahoo(["2026-12-08", "2026-12-09"], [296.29, 296.03])
    ls._cache["PRE"] = (float("inf"), {**BAR, "symbol": "PRE"})        # prefetched up front
    calls = []
    import src.data.nse_mcp as mcp
    real = mcp.fetch_last_session_quotes
    mcp.fetch_last_session_quotes = lambda s, *a, **k: calls.append(s) or {}
    ls.set_network(False)
    try:
        assert patch_history("PRE", h, date(2026, 12, 11)).index[-1].date() == date(2026, 12, 10)   # cache still works
        assert patch_history("NOTCACHED", h, date(2026, 12, 11)) is h                                # no lookup
        ls.prefetch(["NOTCACHED"])
        assert calls == []                                                                           # no MCP call
    finally:
        ls.set_network(True)
        mcp.fetch_last_session_quotes = real


def test_freshness_check_flags_only_old_trading_days():
    rows = [{"ref_date": "2026-12-09"}] * 5 + [{"ref_date": "2026-12-10"}] * 2 + [{"ref_date": "2026-12-01", "error": "x"}]
    assert majority_date(rows) == "2026-12-09"
    assert is_stale("2026-12-09", date(2026, 12, 10))
    assert not is_stale("2026-12-10", date(2026, 12, 10))
    assert not is_stale("", date(2026, 12, 10))                    # no dated rows: nothing to judge


def test_a_single_stale_row_is_caught_even_when_the_majority_is_current():
    """SILVER1 / CEMNTGROWW case: most rows on 12-10, two kept from the old 12-09 scan."""
    rows = [{"symbol": "NIFTYBEES", "ref_date": "2026-12-10"}, {"symbol": "SILVER1", "ref_date": "2026-12-09"},
            {"symbol": "THIN", "ref_date": "2026-12-04"}, {"symbol": "BAD", "ref_date": "2026-12-01", "error": "x"}]
    bars = {"NIFTYBEES": {"date": "2026-12-10"}, "SILVER1": {"date": "2026-12-10"},
            "THIN": {"date": "2026-12-04"}}                       # THIN genuinely did not trade since 12-04
    assert majority_date(rows) in {"2026-12-10", "2026-12-09", "2026-12-04"}
    assert rows_behind(rows, bars.get) == ["SILVER1 (2026-12-09 < 2026-12-10)"]


def test_previous_week_high_dates_outside_the_expected_week_are_flagged():
    mon, fri = date(2026, 12, 7), date(2026, 12, 11)
    guru = [{"symbol": "A", "prev_week_high_date": "2026-12-09"}, {"symbol": "B", "prev_week_high_date": "2026-12-02"},
            {"symbol": "C", "prev_week_high_date": None}, {"symbol": "D", "prev_week_high_date": "2026-12-11"},
            {"symbol": "E", "prev_week_high_date": "2026-12-01", "error": "x"}]
    assert outside_week(guru, "prev_week_high_date", mon, fri) == ["B (2026-12-02)"]
    reit = [{"Symbol": "EMBASSY", "Prev Wk High Date": "2026-11-30"}, {"Symbol": "NXST", "Prev Wk High Date": "2026-12-08"}]
    assert outside_week(reit, "Prev Wk High Date", mon, fri) == ["EMBASSY (2026-11-30)"]      # the screenshot bug


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
