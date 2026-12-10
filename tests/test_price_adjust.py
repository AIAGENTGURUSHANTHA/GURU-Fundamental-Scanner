"""Offline tests for split/bonus adjustment and NSE-style 52-week extremes.

Run:  python tests/test_price_adjust.py
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.data.price_adjust import (
    action_factor, adjust_factor, adjusted_extremes, adjusted_period_high, parse_actions, window_start,
)


def test_factors_from_real_nse_wording():
    assert action_factor({"purpose": "Bonus 1:1", "adjustmentFactor": 0.5}) == 0.5
    assert abs(action_factor({"purpose": "Bonus 1:2", "adjustmentFactor": 0.6667}) - 2 / 3) < 1e-12   # exact, not rounded
    assert action_factor({"purpose": "Face Value Split (Sub-Division) - From Rs 5/- Per Share To Re 1/- Per Share",
                          "adjustmentFactor": 0.2}) == 0.2
    assert action_factor({"purpose": "Dividend - Rs 36 Per Share", "adjustmentFactor": 1.0}) == 1.0
    assert action_factor({"purpose": "something odd", "adjustmentFactor": 0.8}) == 0.8              # falls back to NSE's factor
    assert action_factor({"purpose": "Bonus 1:1", "adjustmentFactor": None}) == 0.5                  # factor missing -> parse text
    assert action_factor({"purpose": "Bonus 1:1", "adjustmentFactor": 1.0}) == 0.5
    assert action_factor({}) == 1.0                                                                 # never raises


def test_only_price_changing_actions_kept():
    acts = parse_actions([
        {"exDate": "2026-07-03", "purpose": "Dividend - Rs 36 Per Share", "adjustmentFactor": 1.0},
        {"exDate": "2026-11-30", "purpose": "Bonus 1:1", "adjustmentFactor": 0.5},
    ])
    assert acts == [(date(2026, 11, 30), 0.5)]


def test_adjust_factor_applies_only_to_earlier_dates():
    acts = [(date(2026, 11, 30), 0.5)]
    assert adjust_factor(date(2026, 11, 27), acts) == 0.5      # before ex-date -> halved
    assert adjust_factor(date(2026, 11, 30), acts) == 1.0      # ex-date itself is already post-bonus
    assert adjust_factor(date(2026, 12, 3), acts) == 1.0
    two = [(date(2026, 1, 14), 0.2), (date(2026, 11, 30), 0.5)]
    assert abs(adjust_factor(date(2025, 12, 20), two) - 0.1) < 1e-12   # both actions stack


def test_window_start_same_calendar_date_one_year_back():
    assert window_start(date(2026, 12, 9)) == date(2025, 12, 9)
    assert window_start(date(2028, 2, 29)) == date(2027, 2, 28)


def _rows(spec):
    return [{"date": d, "high": h, "low": l} for d, h, l in spec]


def test_techm_style_bonus_does_not_create_a_fake_high():
    """Raw prices roughly halve at the bonus; the pre-bonus 1869.4 must be shown as 934.7."""
    rows = _rows([
        ("2026-03-09", 1310.0, 1304.1),     # real low  -> 652.05 adjusted
        ("2026-11-27", 1869.4, 1813.9),     # pre-bonus raw high
        ("2026-11-30", 950.5, 897.9),
        ("2026-12-03", 914.3, 886.5),
        ("2026-12-09", 972.8, 940.0),       # real high
    ])
    acts = [(date(2026, 11, 30), 0.5)]
    w = adjusted_extremes(rows, acts)
    assert (w["week52_high"], w["week52_high_date"]) == (972.8, "2026-12-09")
    assert (w["week52_low"], w["week52_low_date"]) == (652.05, "2026-03-09")
    raw = adjusted_extremes(rows, [])                     # what the unadjusted data would have said
    assert raw["week52_high"] == 1869.4 and raw["week52_low"] == 886.5       # the bug this guards against


def test_window_includes_same_date_last_year_and_excludes_earlier():
    rows = _rows([("2025-12-08", 90.0, 50.0), ("2025-12-09", 100.0, 60.0), ("2026-12-09", 120.0, 110.0)])
    w = adjusted_extremes(rows, [])
    assert w["week52_low_date"] == "2025-12-09" and w["week52_low"] == 60.0       # 09-Dec-2025 counts, 08-Dec does not


def test_ties_go_to_the_later_date_like_nse():
    rows = _rows([("2026-09-18", 65.25, 60.0), ("2026-09-24", 65.25, 60.0), ("2026-12-09", 61.0, 59.0)])
    w = adjusted_extremes(rows, [], latest=date(2026, 12, 9))
    assert w["week52_high_date"] == "2026-09-24"


def test_previous_week_high_is_adjusted():
    rows = _rows([("2026-11-26", 1857.9, 1805.0), ("2026-11-27", 1869.4, 1813.9), ("2026-12-01", 952.45, 910.0)])
    acts = [(date(2026, 11, 30), 0.5)]
    assert adjusted_period_high(rows, acts, date(2026, 11, 23), date(2026, 11, 27)) == (934.7, "2026-11-27")
    assert adjusted_period_high(rows, acts, date(2026, 11, 30), date(2026, 12, 4)) == (952.45, "2026-12-01")


def test_no_data_returns_none():
    assert adjusted_extremes([], []) is None
    assert adjusted_period_high([], [], date(2026, 1, 1), date(2026, 1, 5)) is None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
