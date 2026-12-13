"""Heikin-Ashi EMA scanner: the maths (port of the Apps Script) and the data fetcher.  Run: python tests/test_heikin_ashi.py"""
import os
import sys
from datetime import date

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.data import ha_ema as H
from src.scrapers import ha_fetcher as HF
from src.scrapers.ha_fetcher import HeikinAshiFetcher


def _flat_candles(closes):
    return closes, [c + 1 for c in closes], [c - 1 for c in closes], closes


def _analyze(closes):
    o, h, l, c = _flat_candles(closes)
    return H.analyze(o, h, l, c)


def _wave(n):
    """Long fall, then a rise: EMAs cross each other on the way up."""
    return [300 - i * 0.6 for i in range(220)] + [168 + i * 1.3 for i in range(n - 220)]


def _frame(closes, start="2025-06-02"):
    idx = pd.bdate_range(start, periods=len(closes))
    o, h, l, c = _flat_candles(closes)
    return pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": c, "Volume": 1.0}, index=idx)


def test_ha_close_is_the_average_of_the_four_prices_and_the_ema_is_seeded_with_the_sma():
    assert H.ha_close([10], [14], [8], [12]) == [11.0]
    e = H.ema_series([1, 2, 3, 4, 5], 3)
    assert e[:2] == [None, None] and e[2] == 2.0 and e[3] == 3.0 and e[4] == 4.0          # k = 0.5
    assert H.ema_series([1, 2], 3) == [None, None]


def test_ema7_crossing_above_ema22_is_a_signal_only_on_the_bar_it_happens():
    closes = _wave(300)
    first = next(i for i in range(60, 300) if _analyze(closes[:i + 1])["cross722"])
    assert _analyze(closes[:first + 1])["sig_7_22"] == "CROSSED ABOVE"
    assert _analyze(closes[:first + 2])["sig_7_22"] == "ABOVE" and not _analyze(closes[:first + 2])["cross722"]
    assert _analyze(closes[:first])["sig_7_22"] == "BELOW"


def test_hacloseabove_all_emas_needs_all_seven_emas_and_is_fresh_only_for_one_bar():
    closes = _wave(320)
    first = next(i for i in range(210, 320) if _analyze(closes[:i + 1])["crossall"])
    assert _analyze(closes[:first + 1])["sig_all"] == "CROSSED ABOVE ALL"
    assert _analyze(closes[:first + 2])["sig_all"] == "ABOVE ALL"
    assert _analyze(closes[:150])["sig_all"] == "N/A"                                  # no EMA200 yet


def test_ha_close_vs_ema7_labels():
    base = [100.0] * 60
    just_above = _analyze(base + [100.5])                                              # up to 1% above EMA7
    assert just_above["sig_e7"] in ("JUST ABOVE EMA7", "CROSSED ABOVE EMA7") and just_above["nearema7"]
    far_above = _analyze(base + [130.0])
    assert far_above["sig_e7"] == "ABOVE EMA7" and not far_above["nearema7"]
    far_below = _analyze(base + [70.0])
    assert far_below["sig_e7"] == "BELOW EMA7" and not far_below["nearema7"]
    nearly = _analyze([100.0] * 59 + [99.0, 99.5])                                     # below EMA7 by <1% and rising
    assert nearly["sig_e7"] == "NEARLY CROSSING" and nearly["nearema7"] and nearly["gap_e7"] < 0
    assert _analyze([100.0] * 59 + [99.5, 99.0])["sig_e7"] == "BELOW EMA7"             # below and falling


def test_a_record_carries_the_signals_the_emas_and_a_separate_key_for_each_flag():
    closes = _wave(320)
    first = next(i for i in range(210, 320) if _analyze(closes[:i + 1])["crossall"])
    df = _frame(closes[:first + 1])
    ref = df.index[-1].date()
    r = HeikinAshiFetcher.build_ha_record(1, "AAA", df, ref, "NSE MCP")
    assert r["error"] is None and r["crossall"] is True and r["sig_all"] == "CROSSED ABOVE ALL"
    assert isinstance(r["ema7"], float) and isinstance(r["ema200"], float)             # the EMA7 value is not overwritten by a flag
    assert r["today_close"] == round(closes[first], 2) and r["prev_close"] == round(closes[first - 1], 2)
    assert r["ref_date"] == str(ref) and r["bars"] == first + 1
    assert HeikinAshiFetcher._is_flagged(r)
    assert not HeikinAshiFetcher._is_flagged(HeikinAshiFetcher.build_ha_record(2, "BBB", _frame([100.0] * 60 + [70.0]), date(2030, 1, 1), "NSE MCP"))


def test_candles_after_the_reference_date_are_ignored_and_too_little_history_is_an_error_row():
    df = _frame(_wave(320))
    ref = df.index[250].date()
    r = HeikinAshiFetcher.build_ha_record(1, "AAA", df, ref, "NSE MCP")
    assert r["ref_date"] == str(ref) and r["bars"] == 251
    short = HeikinAshiFetcher.build_ha_record(2, "BBB", _frame([100.0] * 10), date(2030, 1, 1), "NSE MCP")
    assert short["error"] and "too little history" in short["error"] and short["sig_7_22"] == "NO DATA"
    none = HeikinAshiFetcher.build_ha_record(3, "CCC", None, date(2030, 1, 1), "")
    assert none["error"]


def test_the_source_order_is_nse_mcp_first_then_yahoo_only_for_what_it_lacks():
    good = _frame(_wave(320))
    ref = good.index[-1].date()
    saved = (HeikinAshiFetcher._mcp_history, HeikinAshiFetcher._yahoo_history, HeikinAshiFetcher._start_official)
    asked = {}
    HeikinAshiFetcher._mcp_history = lambda self, syms, r, **k: {"AAA": good}
    HeikinAshiFetcher._yahoo_history = staticmethod(lambda syms, r: asked.setdefault("yahoo", list(syms)) and {"BBB": good})
    HeikinAshiFetcher._start_official = staticmethod(lambda syms, r: None)
    try:
        rows = HeikinAshiFetcher().fetch_many(["aaa", "NSE:bbb", "ZZZ.NS", "aaa"], ref_date=ref, enrich=False)
    finally:
        (HeikinAshiFetcher._mcp_history, HeikinAshiFetcher._yahoo_history, HeikinAshiFetcher._start_official) = saved
    assert [r["symbol"] for r in rows] == ["AAA", "BBB", "ZZZ"]                        # cleaned, de-duplicated, in order
    assert [r["data_source"] for r in rows] == ["NSE MCP", "Yahoo Finance", ""]
    assert asked["yahoo"] == ["BBB", "ZZZ"] and rows[2]["error"]


def test_the_official_quote_api_runs_in_parallel_with_the_history_download():
    import threading
    import time
    from src.data import nse_mcp, nse_quote
    log = []
    saved = (nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, HeikinAshiFetcher._mcp_history)

    def official(syms, **k):
        log.append(("official_start", time.time()))
        time.sleep(0.4)
        log.append(("official_end", time.time()))
        return {}

    def history(self, syms, ref, **k):
        log.append(("history_start", time.time()))
        time.sleep(0.2)
        return {}
    nse_mcp.mcp_eligible = lambda ref: True
    nse_quote.fetch_official_52w = official
    HeikinAshiFetcher._mcp_history = history
    try:
        HeikinAshiFetcher().fetch_many(["AAA"], ref_date=date(2026, 12, 11), use_yahoo=False, enrich=False)
        time.sleep(0.5)
    finally:
        (nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, HeikinAshiFetcher._mcp_history) = saved
    t = dict(log)
    assert t["history_start"] < t["official_end"], "the history download must not wait for the quote API"


def test_the_nightly_job_rescans_the_saved_symbols_and_saves_under_the_same_name():
    import json
    import scripts.midnight_refresh as mr

    class Log:
        def __init__(self): self.lines = []
        def info(self, m): self.lines.append(m)
        warning = info

    class FakeDB:
        def __init__(self, sessions): self.sessions, self.saved = sessions, []
        def get_scan_sessions(self, phone, limit=1, scan_type=""): return self.sessions if scan_type == "heikin_ashi" else []
        def save_scan_session(self, phone, name, rows, scan_type=""): self.saved.append((phone, name, rows, scan_type))

    seen = {}
    saved = HeikinAshiFetcher.fetch_many
    HeikinAshiFetcher.fetch_many = lambda self, syms, ref_date=None, **k: (seen.update(syms=list(syms)) or
        [{"symbol": s, "error": None, "ref_date": "2026-12-11", "cross722": s == "AAA"} for s in syms])
    try:
        db = FakeDB([{"scan_name": "My list.csv", "results_json": json.dumps([{"symbol": "AAA"}, {"symbol": "BBB"}])}])
        mr._refresh_heikin_ashi(db, "9000000001", Log())
    finally:
        HeikinAshiFetcher.fetch_many = saved
    assert seen["syms"] == ["AAA", "BBB"]
    (phone, name, rows, scan_type), = db.saved
    assert (phone, name, scan_type, len(rows)) == ("9000000001", "My list.csv", "heikin_ashi", 2)
    empty = FakeDB([])
    mr._refresh_heikin_ashi(empty, "9000000001", Log())
    assert empty.saved == []


def test_an_nse_mcp_that_answers_nothing_is_not_asked_over_and_over():
    """Production: the MCP errored for every call; three passes with pauses plus one official-bar call per symbol made a
    50-symbol scan take ~90 s and users gave up. Two empty passes now go straight to Yahoo."""
    from src.data import nse_mcp
    slept, asked = [], []
    saved = (nse_mcp.fetch_history_ohlc, HF.time.sleep)
    nse_mcp.fetch_history_ohlc = lambda syms, ref, days=0: asked.append(list(syms)) or {}
    HF.time.sleep = slept.append
    try:
        got = HeikinAshiFetcher()._mcp_history(["AAA", "BBB", "CCC", "DDD"], date(2026, 12, 11))
    finally:
        nse_mcp.fetch_history_ohlc, HF.time.sleep = saved
    assert got == {} and len(asked) == 2 and len(slept) == 1                                 # one retry, then Yahoo


def test_the_yahoo_path_loads_the_official_latest_bars_once_not_once_per_symbol():
    import yfinance
    from src.data import last_session
    idx = pd.bdate_range("2025-01-01", periods=300)
    one = pd.DataFrame({"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 1.0}, index=idx)
    cols = pd.MultiIndex.from_product([[f"{s}.NS" for s in ("AAA", "BBB", "CCC")], one.columns])
    raw = pd.DataFrame({(f"{s}.NS", c): one[c] for s in ("AAA", "BBB", "CCC") for c in one.columns}, index=idx)
    raw.columns = cols
    calls = []
    saved = (yfinance.download, last_session.prefetch, last_session.get_bar)
    yfinance.download = lambda *a, **k: raw
    last_session.prefetch = lambda syms, **k: calls.append(("prefetch", sorted(syms)))
    last_session.get_bar = lambda sym: calls.append(("get_bar", sym)) or None
    try:
        out = HeikinAshiFetcher._yahoo_history(["AAA", "BBB", "CCC"], idx[-1].date())
    finally:
        yfinance.download, last_session.prefetch, last_session.get_bar = saved
    assert sorted(out) == ["AAA", "BBB", "CCC"] and calls[0] == ("prefetch", ["AAA", "BBB", "CCC"])     # one batched call first


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
