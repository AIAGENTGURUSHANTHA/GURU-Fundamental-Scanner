"""Offline tests for the one shared "previous week" rule.  Run: python tests/test_prev_week.py"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.data.weeks import prev_week_bounds, scan_week_bounds

D = date


def test_weekday_means_last_calendar_week_weekend_means_the_week_that_just_ended():
    for day in range(7, 12):                                          # Mon 7 .. Fri 11 Dec 2026
        assert prev_week_bounds(D(2026, 12, day)) == (D(2026, 11, 30), D(2026, 12, 4)), day
    assert prev_week_bounds(D(2026, 12, 12)) == (D(2026, 12, 7), D(2026, 12, 11))     # Saturday
    assert prev_week_bounds(D(2026, 12, 13)) == (D(2026, 12, 7), D(2026, 12, 11))     # Sunday
    assert prev_week_bounds(D(2026, 12, 14)) == (D(2026, 12, 7), D(2026, 12, 11))     # Monday: last week again


def test_saturday_scan_with_a_friday_reference_date_still_uses_the_week_that_just_ended():
    """The REIT screenshot: fetched Saturday 12-Dec, Reference Date snapped to Friday 11-Dec."""
    sat = D(2026, 12, 12)
    assert scan_week_bounds(D(2026, 12, 11), today=sat) == (D(2026, 12, 7), D(2026, 12, 11))
    assert scan_week_bounds(None, today=sat) == (D(2026, 12, 7), D(2026, 12, 11))
    assert scan_week_bounds(sat, today=sat) == (D(2026, 12, 7), D(2026, 12, 11))


def test_monday_before_the_open_also_uses_the_week_that_just_ended():
    mon = D(2026, 12, 14)                                             # ref date = Friday 11 Dec (last session)
    assert scan_week_bounds(D(2026, 12, 11), today=mon) == (D(2026, 12, 7), D(2026, 12, 11))


def test_a_deliberately_older_reference_date_is_judged_as_of_that_date():
    sat = D(2026, 12, 12)
    assert scan_week_bounds(D(2026, 12, 2), today=sat) == (D(2026, 11, 23), D(2026, 11, 27))   # a Wednesday
    assert scan_week_bounds(D(2026, 12, 5), today=sat) == (D(2026, 11, 30), D(2026, 12, 4))    # an old Saturday: that week


def test_every_tab_uses_this_one_rule():
    from src.data import nse_mcp, reit_invit_tracker as rit
    sat = D(2026, 12, 12)
    assert nse_mcp.prev_week_bounds(sat) == prev_week_bounds(sat)
    assert rit._get_prev_week_range(D(2026, 12, 11)) == scan_week_bounds(D(2026, 12, 11))
    import inspect, pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for f in ("app.py", "scripts/midnight_refresh.py"):               # no private copies of the rule left
        src = (root / f).read_text(encoding="utf-8")
        assert "this_mon - timedelta(days=3)" not in src and "_this_mon - _td(days=3)" not in src, f


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
