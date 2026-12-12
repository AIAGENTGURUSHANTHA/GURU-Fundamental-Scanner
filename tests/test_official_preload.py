"""Offline tests for the calm up-front preload of NSE's official 52-week figures.
Run: python tests/test_official_preload.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.data import nse_quote as q

q.time.sleep = lambda *_: None            # the real retry pauses total ~2 minutes: never wait in a test

OFF = {"week52_high": 10.0, "week52_high_date": "2026-01-01", "week52_low": 1.0, "week52_low_date": "2026-06-01"}


def _fake(answers, calls):
    def fetch_one(sym):
        calls.append(sym)
        return answers.get(sym)
    return fetch_one


def test_preloaded_symbols_are_not_fetched_again_and_the_rest_still_are():
    calls, real = [], q.fetch_one
    q.fetch_one = _fake({"A": OFF, "B": OFF, "C": OFF}, calls)
    try:
        q.clear_preload()
        assert q.preload(["A", "B"]) == 2
        calls.clear()
        out = q.fetch_official_52w(["A", "B", "C"], pauses=(0,))
        assert set(out) == {"A", "B", "C"} and calls == ["C"]          # only the symbol not preloaded
    finally:
        q.fetch_one = real
        q.clear_preload()


def test_clearing_the_preload_means_the_app_always_asks_NSE_again():
    calls, real = [], q.fetch_one
    q.fetch_one = _fake({"A": OFF}, calls)
    try:
        q.preload(["A"]); q.clear_preload(); calls.clear()
        q.fetch_official_52w(["A"], pauses=(0,))
        assert calls == ["A"]
    finally:
        q.fetch_one = real
        q.clear_preload()


def test_a_throttled_symbol_is_retried_until_NSE_answers():
    state, real = {"n": 0}, q.fetch_one

    def flaky(sym):
        state["n"] += 1
        return OFF if state["n"] >= 3 else None                       # throttled twice, then answers
    q.fetch_one = flaky
    try:
        out = q.fetch_official_52w(["A"], pauses=(0, 0, 0, 0))
        assert "A" in out and state["n"] == 3
    finally:
        q.fetch_one = real


def test_unanswered_symbols_are_simply_absent_and_nothing_raises():
    real = q.fetch_one
    q.fetch_one = lambda s: None
    try:
        assert q.fetch_official_52w(["A", "B"], pauses=(0, 0)) == {}
        assert q.preload(["A"]) == 0
    finally:
        q.fetch_one = real
        q.clear_preload()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
