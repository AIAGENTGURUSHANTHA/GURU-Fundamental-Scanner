"""Offline tests: the nightly job asks the NSE MCP again when it errors.  Run: python tests/test_nse_retry.py"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scripts.midnight_refresh as mr
import scripts.verify_freshness as vf

mr._time.sleep = lambda *_: None          # never wait in a test
vf.time.sleep = lambda *_: None


class _Log:
    def __init__(self): self.lines = []
    def info(self, m): self.lines.append(m)


def _bundle(script):
    """A fake fetch_darvas_bundle answering from `script` (a list of dicts, one per call)."""
    calls = []
    def fetch(symbols, day, official=None):
        calls.append(list(symbols)); return {s: {"ok": 1} for s in script[min(len(calls) - 1, len(script) - 1)] if s in symbols}
    return fetch, calls


def test_a_batch_that_fails_completely_is_asked_again_and_recovers():
    syms = [f"S{i}" for i in range(50)]
    fetch, calls = _bundle([[], syms])                       # first call: 0/50, second: everything
    out = mr._bundle_with_retry(fetch, syms, date(2026, 12, 12), {}, _Log(), "darvas")
    assert len(out) == 50 and len(calls) == 2 and len(calls[1]) == 50


def test_only_the_missing_symbols_are_re_asked():
    syms = [f"S{i}" for i in range(50)]
    fetch, calls = _bundle([syms[:30], syms])                # 30 answered, 20 missing
    out = mr._bundle_with_retry(fetch, syms, date(2026, 12, 12), {}, _Log(), "darvas")
    assert len(out) == 50 and calls[1] == syms[30:]


def test_a_few_unknown_symbols_do_not_cause_waiting_or_retries():
    syms = [f"S{i}" for i in range(50)]
    fetch, calls = _bundle([syms[:46]])                      # 4 missing = a new listing or two
    out = mr._bundle_with_retry(fetch, syms, date(2026, 12, 12), {}, _Log(), "darvas")
    assert len(out) == 46 and len(calls) == 1
    fetch, calls = _bundle([["A", "B", "C"]])                # tiny scan: one unknown is fine
    assert len(mr._bundle_with_retry(fetch, ["A", "B", "C", "D"], date(2026, 12, 12), {}, _Log(), "x")) == 3 and len(calls) == 1


def test_a_permanently_failing_mcp_gives_up_after_the_passes_and_returns_what_it_has():
    syms = [f"S{i}" for i in range(20)]
    fetch, calls = _bundle([[]])
    assert mr._bundle_with_retry(fetch, syms, date(2026, 12, 12), {}, _Log(), "darvas") == {} and len(calls) == 3


def test_the_checker_retries_the_official_session_date():
    seq = iter([None, None, date(2026, 12, 11)])
    assert vf.official_latest_session(lambda: next(seq)) == date(2026, 12, 11)
    assert vf.official_latest_session(lambda: None, tries=3) is None            # never lies: unavailable stays None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
