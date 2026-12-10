"""Offline tests for the Guru Tension Free investment plan.  Run: python tests/test_investment_plan.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.data.investment_plan import tension_free_plan as plan


def test_the_requested_example():
    p = plan(30000)                                   # defaults: 12 instruments, 20% first, 15 SIPs
    assert p["total_planned"] == 360000
    assert p["first"] == 6000
    assert p["remaining"] == 24000
    assert p["sip"] == 1600
    assert p["first_total"] == 72000 and p["remaining_total"] == 288000 and p["sip_total"] == 19200


def test_everything_follows_the_amount():
    p = plan(40000)
    assert (p["total_planned"], p["first"], p["remaining"]) == (480000, 8000, 32000)
    assert round(p["sip"], 2) == 2133.33              # 32000 / 15


def test_settings_can_be_changed():
    p = plan(30000, instruments=10, first_pct=10, sip_count=18)
    assert (p["total_planned"], p["first"], p["remaining"], p["sip"]) == (300000, 3000, 27000, 1500)


def test_pieces_add_back_up():
    for amt in (1000, 12345.67, 30000, 99999):
        p = plan(amt)
        assert abs(p["first"] + p["sip"] * p["sip_count"] - p["amount"]) < 1e-9


def test_bad_inputs_are_safe():
    z = plan(0)
    assert z["total_planned"] == 0 and z["sip"] == 0
    assert plan(-5)["amount"] == 0
    assert plan(30000, sip_count=0)["sip"] == 24000    # at least one instalment
    assert plan(30000, instruments=0)["total_planned"] == 30000
    assert plan(30000, first_pct=150)["remaining"] == 0   # first investment capped at 100%
    assert plan(30000, first_pct=-5)["first"] == 0


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
