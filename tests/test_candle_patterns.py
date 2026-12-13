"""Bullish Harami / Bullish Engulfing / Piercing Line + the scanner's data layer.  Run: python tests/test_candle_patterns.py

The detectors are a port of the Google Apps Script scanner; the cases below are worked by hand from its rules.
"""
import os
import sys
from datetime import date

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.data import candle_patterns as cp
from src.data import nse_mcp
from src.scrapers import candle_fetcher as cf
from src.scrapers.candle_fetcher import BullishCandleFetcher, clean_symbol

cf.time.sleep = lambda *_: None                      # the MCP retry pauses 3s between passes: never wait in a test

# (prev_open, prev_close, curr_open, curr_close): yesterday is a RED candle 100 -> 90 unless stated
RED = (100.0, 90.0)


def test_bullish_harami_needs_a_green_body_inside_yesterdays_red_body():
    assert cp.is_bullish_harami(*RED, 93.0, 97.0)                       # inside 90..100
    assert not cp.is_bullish_harami(*RED, 89.0, 97.0)                   # opens below yesterday's close
    assert not cp.is_bullish_harami(*RED, 93.0, 101.0)                  # closes above yesterday's open
    assert not cp.is_bullish_harami(*RED, 97.0, 93.0)                   # today is red
    assert not cp.is_bullish_harami(90.0, 100.0, 93.0, 97.0)            # yesterday was green


def test_bullish_engulfing_is_a_green_body_covering_yesterdays_red_body():
    assert cp.is_bullish_engulfing(100.0, 95.0, 94.0, 102.0)           # body 8 covers body 5
    assert cp.is_bullish_engulfing(100.0, 95.0, 95.0, 100.0)           # exactly covers it: still an engulfing (no 1.1x margin)
    assert cp.is_bullish_engulfing(100.0, 95.0, 95.0, 100.5)
    assert not cp.is_bullish_engulfing(*RED, 91.0, 105.0)               # opens above yesterday's close: no engulf
    assert not cp.is_bullish_engulfing(*RED, 88.0, 99.0)                # closes below yesterday's open
    assert not cp.is_bullish_engulfing(90.0, 100.0, 85.0, 105.0)        # yesterday was a real green candle
    assert not cp.is_bullish_engulfing(*RED, 105.0, 94.0)               # today is red


def test_piercing_line_gaps_down_and_closes_past_the_midpoint_without_engulfing():
    assert cp.is_piercing_line(*RED, 88.0, 96.0)                        # gap down, close 96 >= midpoint 95, < 100
    assert cp.is_piercing_line(*RED, 88.0, 95.0)                        # exactly at the midpoint counts
    assert not cp.is_piercing_line(*RED, 88.0, 94.0)                    # not far enough
    assert not cp.is_piercing_line(*RED, 91.0, 97.0)                    # no gap down (opens above yesterday's close)
    assert not cp.is_piercing_line(*RED, 88.0, 101.0)                   # closes above yesterday's open: that is Engulfing
    assert cp.is_piercing_line(*RED, 88.0, 94.0, min_penetration=0.4)   # setting is honoured


def test_the_patterns_are_mutually_consistent():
    both = cp.evaluate(*RED, 88.0, 101.0)
    assert both == {"harami": False, "engulfing": True, "piercing": False}
    assert cp.evaluate(*RED, 88.0, 96.0) == {"harami": False, "engulfing": False, "piercing": True}
    assert cp.evaluate(*RED, 93.0, 97.0) == {"harami": True, "engulfing": False, "piercing": False}
    assert cp.evaluate(*RED, 80.0, 70.0) == {"harami": False, "engulfing": False, "piercing": False}
    assert cp.body_ratio(*RED, 88.0, 101.0) == 1.3 and cp.body_ratio(100.0, 100.0, 90.0, 95.0) is None


# ── data layer ────────────────────────────────────────────────────────────────────────────────

def _ohlc(rows):
    """rows: [(date, open, high, low, close)] -> the DataFrame shape the MCP layer produces."""
    return pd.DataFrame([{"Date": pd.Timestamp(d), "Open": o, "High": h, "Low": lo, "Close": c, "Volume": 1.0}
                         for d, o, h, lo, c in rows]).set_index("Date")


def _engulfing_frame():
    return _ohlc([("2026-12-08", 100, 101, 99, 100.5), ("2026-12-09", 100, 100.5, 94.5, 95),
                  ("2026-12-10", 94, 103, 93, 102)])


def test_mcp_history_rows_become_a_sorted_clean_ohlc_frame():
    rows = [{"date": "2026-12-10", "open": 94, "high": 103, "low": 93, "close": 102, "volume": 5},
            {"date": "2026-12-09", "open": 100, "high": 100.5, "low": 94.5, "close": 95, "volume": 7},
            {"date": "2026-12-09", "open": 100, "high": 100.5, "low": 94.5, "close": 95, "volume": 7},      # duplicate day
            {"date": "2026-12-08", "open": None, "high": 1, "low": 1, "close": 1},                          # unusable row
            {"date": "bad", "open": 1, "high": 1, "low": 1, "close": 1}]
    df = nse_mcp.rows_to_ohlc(rows)
    assert list(df.index.date) == [date(2026, 12, 9), date(2026, 12, 10)]
    assert list(df["Close"]) == [95.0, 102.0] and list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert nse_mcp.rows_to_ohlc([]).empty


def test_a_record_uses_the_last_two_sessions_on_or_before_the_reference_date():
    df = _engulfing_frame()
    r = BullishCandleFetcher.build_record(1, "ABC", df, date(2026, 12, 11), "NSE MCP")
    assert (r["ref_date"], r["prev_date"]) == ("2026-12-10", "2026-12-09")
    assert (r["today_open"], r["today_close"], r["prev_open"], r["prev_close"]) == (94.0, 102.0, 100.0, 95.0)
    assert r["engulfing"] is True and r["harami"] is False and r["piercing"] is False
    assert r["pct_change"] == round((102 - 95) / 95 * 100, 2) and r["body_ratio"] == 1.6 and r["error"] is None
    older = BullishCandleFetcher.build_record(1, "ABC", df, date(2026, 12, 9), "NSE MCP")      # a chosen earlier date
    assert (older["ref_date"], older["prev_date"]) == ("2026-12-09", "2026-12-08") and older["engulfing"] is False


def test_too_little_or_no_data_gives_an_error_row_not_a_crash():
    one = _ohlc([("2026-12-10", 94, 103, 93, 102)])
    assert "Fewer than 2" in BullishCandleFetcher.build_record(1, "A", one, date(2026, 12, 11), "x")["error"]
    assert BullishCandleFetcher.build_record(1, "A", None, date(2026, 12, 11), "")["error"]
    assert BullishCandleFetcher.build_record(1, "A", pd.DataFrame(), date(2026, 12, 11), "")["error"]


def test_symbols_are_cleaned_like_the_apps_script_did():
    assert clean_symbol("NSE:RELIANCE") == "RELIANCE" and clean_symbol(" infy.ns ") == "INFY" and clean_symbol(None) == ""


def test_source_order_nse_mcp_first_yahoo_only_for_what_it_lacks():
    real = (nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames)
    asked = {}
    nse_mcp.fetch_recent_ohlc = lambda syms, end=None, **k: {"AAA": _engulfing_frame()}
    BullishCandleFetcher._yahoo_frames = staticmethod(lambda syms, ref: asked.setdefault("yahoo", list(syms)) and {"BBB": _engulfing_frame()})
    try:
        rows = BullishCandleFetcher().fetch_many(["NSE:AAA", "bbb", "AAA", "CCC", ""], date(2026, 12, 11), enrich=False)
    finally:
        nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames = real
    assert [r["symbol"] for r in rows] == ["AAA", "BBB", "CCC"] and [r["number"] for r in rows] == [1, 2, 3]   # order kept, deduped
    assert asked["yahoo"] == ["BBB", "CCC"]                                  # AAA never went to Yahoo
    assert [r["data_source"] for r in rows] == ["NSE MCP", "Yahoo Finance", ""]
    assert rows[0]["engulfing"] and rows[1]["engulfing"] and rows[2]["error"]


def test_an_mcp_outage_falls_back_to_yahoo_and_an_empty_list_is_fine():
    real = (nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames)

    def boom(*a, **k):
        raise RuntimeError("MCP down")
    nse_mcp.fetch_recent_ohlc = boom
    BullishCandleFetcher._yahoo_frames = staticmethod(lambda syms, ref: {s: _engulfing_frame() for s in syms})
    try:
        rows = BullishCandleFetcher().fetch_many(["AAA"], date(2026, 12, 11), enrich=False)
        assert rows[0]["data_source"] == "Yahoo Finance" and rows[0]["engulfing"]
        assert BullishCandleFetcher().fetch_many([], date(2026, 12, 11), enrich=False) == []
        assert BullishCandleFetcher().fetch_many(["AAA"], date(2026, 12, 11), use_yahoo=False, enrich=False)[0]["error"]
    finally:
        nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames = real
    assert cf  # module imported


def test_a_failed_mcp_batch_is_asked_again_before_yahoo_is_used():
    frames = {"AAA": _engulfing_frame(), "BBB": _engulfing_frame(), "CCC": _engulfing_frame()}
    calls, real_y = [], BullishCandleFetcher._yahoo_frames
    real = nse_mcp.fetch_recent_ohlc
    answers = iter([{}, frames])                                  # first pass: the MCP errors for everything
    nse_mcp.fetch_recent_ohlc = lambda syms, end=None, **k: (calls.append(list(syms)) or next(answers))
    BullishCandleFetcher._yahoo_frames = staticmethod(lambda syms, ref: (_ for _ in ()).throw(AssertionError("Yahoo must not be used")))
    try:
        rows = BullishCandleFetcher().fetch_many(["AAA", "BBB", "CCC"], date(2026, 12, 11), enrich=False)
    finally:
        nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames = real, real_y
    assert len(calls) == 2 and calls[1] == ["AAA", "BBB", "CCC"] and {r["data_source"] for r in rows} == {"NSE MCP"}


def test_one_unknown_symbol_in_a_long_list_does_not_trigger_retries():
    syms = [f"S{i}" for i in range(20)]
    calls, real, real_y = [], nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames
    nse_mcp.fetch_recent_ohlc = lambda s, end=None, **k: (calls.append(1) or {x: _engulfing_frame() for x in s if x != "S19"})
    BullishCandleFetcher._yahoo_frames = staticmethod(lambda s, ref: {})
    try:
        rows = BullishCandleFetcher().fetch_many(syms, date(2026, 12, 11), enrich=False)
    finally:
        nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames = real, real_y
    assert len(calls) == 1 and rows[-1]["error"] and sum(1 for r in rows if not r["error"]) == 19


def test_rows_that_fell_back_to_yahoo_say_why_the_mcp_was_not_used():
    real, real_y = nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames

    def failing(syms, end=None, **k):
        nse_mcp.LAST_ERROR = "MCPError: Server returned an error response"
        return {}
    nse_mcp.fetch_recent_ohlc = failing
    BullishCandleFetcher._yahoo_frames = staticmethod(lambda s, ref: {x: _engulfing_frame() for x in s})
    try:
        r = BullishCandleFetcher().fetch_many(["AAA"], date(2026, 12, 11), enrich=False)[0]
    finally:
        nse_mcp.fetch_recent_ohlc, BullishCandleFetcher._yahoo_frames = real, real_y
        nse_mcp.LAST_ERROR = ""
    assert r["data_source"] == "Yahoo Finance" and "NSE MCP did not answer" in r["note"] and "error response" in r["note"]


def test_enrichment_adds_the_nifty50_columns_from_the_same_sources_as_guru_magic():
    from src.data import nse_quote
    flagged, plain = _engulfing_frame(), _ohlc([("2026-12-09", 90, 101, 89, 100), ("2026-12-10", 101, 105, 100, 104)])
    recs = [BullishCandleFetcher.build_record(1, "AAA", flagged, date(2026, 12, 11), "NSE MCP"),
            BullishCandleFetcher.build_record(2, "BBB", plain, date(2026, 12, 11), "NSE MCP"),
            BullishCandleFetcher.build_record(3, "CCC", flagged, date(2026, 12, 11), "NSE MCP"),
            BullishCandleFetcher.build_record(4, "DDD", None, date(2026, 12, 11), "")]
    bundle = {"AAA": {"ref_date": "2026-12-10", "week52_low": 80.0, "week52_low_date": "2026-12-02", "week52_high": 120.0,
                      "week52_high_date": "2026-06-01", "prev_week_high": 101.5, "prev_week_high_date": "2026-12-04",
                      "prev_week_high_rounded": 102},
              "BBB": {"ref_date": "2026-12-10", "week52_low": 70.0, "week52_low_date": "2026-01-05", "week52_high": 120.0,
                      "week52_high_date": "2026-06-01", "prev_week_high": 99.0, "prev_week_high_date": "2026-12-03",
                      "prev_week_high_rounded": 99},
              "CCC": {"ref_date": "2026-12-09", "week52_low": 1.0}}           # a different session than the candles
    saved = (nse_mcp.fetch_darvas_bundle, nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, BullishCandleFetcher._company_names)
    seen = {}
    nse_mcp.fetch_darvas_bundle = lambda syms, day, official=None: (seen.update(syms=list(syms), official=official) or bundle)
    nse_mcp.mcp_eligible = lambda ref: True
    nse_quote.fetch_official_52w = lambda syms, **k: {s: {"official": True} for s in syms}
    BullishCandleFetcher._company_names = staticmethod(lambda syms: (seen.update(named=list(syms)) or {s: s.title() + " Ltd" for s in syms}))
    try:
        BullishCandleFetcher()._enrich(recs, date(2026, 12, 11))
    finally:
        (nse_mcp.fetch_darvas_bundle, nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, BullishCandleFetcher._company_names) = saved
    a, b, c, d = recs
    assert (a["week52_low"], a["week52_high"], a["prev_week_high"], a["prev_week_high_rounded"]) == (80.0, 120.0, 101.5, 102)
    assert a["zone"] == "🟢 Green" and b["zone"] == "🔴 Red"                       # low date after high date = Green, like Guru Magic
    assert c["week52_low"] is None and d["week52_low"] is None and c["zone"] == "—"   # other session / no data: blank, never mixed
    assert seen["syms"] == ["AAA", "BBB", "CCC"] and seen["official"] == {s: {"official": True} for s in ("AAA", "BBB", "CCC")}
    assert seen["named"] == ["AAA", "CCC"] and a["company_name"] == "Aaa Ltd" and b["company_name"] == ""   # names: patterns only


def test_sbin_11_dec_2026_a_big_green_candle_swallowing_a_doji_is_a_bullish_engulfing():
    """SBIN 10-Dec: open 1130.0, high 1142.9, low 1127.0, close 1130.5 (a thin cross, green on the chart);
    11-Dec: open 1124.0, close 1141.0. The strict "red first candle" rule missed it."""
    assert cp.evaluate(1130.0, 1130.5, 1124.0, 1141.0, 1142.9, 1127.0)["engulfing"] is True
    assert cp.is_doji(1130.0, 1130.5, 1142.9, 1127.0) and cp.is_doji(1130.0, 1130.5)          # with or without the range
    # it must be a real doji: a candle with a real green body is not one, and a green candle after it is not an engulfing
    assert not cp.is_doji(2563.1, 2572.7, 2584.3, 2557.1)
    assert cp.evaluate(2563.1, 2572.7, 2560.0, 2616.6, 2584.3, 2557.1)["engulfing"] is False
    # a frozen / no-trade day (open = high = low = close) is not a doji
    assert not cp.is_doji(69.81, 69.81, 69.81, 69.81)
    assert cp.evaluate(69.81, 69.81, 69.81, 72.17, 69.81, 69.81)["engulfing"] is False


def test_engulfing_needs_no_extra_margin_when_todays_body_covers_yesterdays():
    """ABB 29-Oct-2026: red 6529 -> 6490 (body 39), then green 6490 -> 6530 (body 40): ratio 1.03, which the old 1.1x filter
    hid although the chart shows a textbook engulfing."""
    assert cp.evaluate(6529.0, 6490.0, 6490.0, 6530.0)["engulfing"] is True
    assert cp.evaluate(6529.0, 6490.0, 6491.0, 6530.0)["engulfing"] is False                 # opened above yesterday's close
    assert cp.evaluate(6529.0, 6490.0, 6490.0, 6528.0)["engulfing"] is False                 # closed below yesterday's open


def test_the_engulfing_rule_agrees_with_an_independent_definition_on_random_candles():
    """Property check: an engulfing is a green candle whose body covers yesterday's body, after a red candle or a doji;
    harami / engulfing / piercing never fire together."""
    import random
    rng = random.Random(2026)
    hits = 0
    for _ in range(20000):
        base = rng.uniform(50, 3000)
        def candle():
            o = base * (1 + rng.uniform(-0.03, 0.03))
            c = o * (1 + rng.uniform(-0.03, 0.03)) if rng.random() > 0.15 else o + rng.uniform(-0.0005, 0.0005) * o
            h = max(o, c) * (1 + rng.uniform(0.0, 0.02))
            l = min(o, c) * (1 - rng.uniform(0.0, 0.02))
            return round(o, 2), round(h, 2), round(l, 2), round(c, 2)
        po, ph, pl, pc = candle()
        to, th, tl, tc = candle()
        got = cp.evaluate(po, pc, to, tc, ph, pl)
        prev_red = pc < po
        prev_doji = ph > pl and abs(pc - po) <= 0.10 * (ph - pl)
        want = tc > to and (prev_red or prev_doji) and to <= min(po, pc) and tc >= max(po, pc)
        assert got["engulfing"] == want, (po, ph, pl, pc, to, tc)
        assert sum(bool(v) for v in got.values()) <= 1, (got, po, pc, to, tc)
        hits += want
    assert hits > 200                                                                           # the sample really exercises it


def test_the_record_passes_yesterdays_range_so_a_doji_is_recognised():
    f = _ohlc([("2026-12-09", 1126.2, 1138.8, 1125.6, 1132.5), ("2026-12-10", 1130.0, 1142.9, 1127.0, 1130.5),
               ("2026-12-11", 1124.0, 1141.0, 1119.2, 1141.0)])
    r = BullishCandleFetcher.build_record(1, "SBIN", f, date(2026, 12, 11), "NSE MCP")
    assert r["engulfing"] is True and r["prev_open"] == 1130.0 and r["prev_close"] == 1130.5
    assert r["harami"] is False and r["piercing"] is False


def test_enrichment_asks_the_mcp_again_for_skipped_symbols_and_fills_gaps_from_nse_quote_and_candles():
    """A burst of MCP errors used to leave 52W / previous-week columns empty (BHARTIARTL, BAJFINANCE, TMPV)."""
    from src.data import nse_quote
    week = [("2026-12-03", 98, 101.5, 97, 100), ("2026-12-04", 100, 99, 95, 98), ("2026-12-07", 96, 99, 95, 97),
            ("2026-12-08", 97, 100, 96, 99), ("2026-12-09", 90, 101, 89, 100), ("2026-12-10", 101, 105, 100, 104)]
    frame = _ohlc(week + [("2026-12-11", 99, 110, 98, 108)])
    recs = [BullishCandleFetcher.build_record(i, s, frame, date(2026, 12, 11), "NSE MCP") for i, s in enumerate(("AAA", "BBB", "CCC"), 1)]
    good = {"ref_date": "2026-12-11", "week52_low": 80.0, "week52_low_date": "2026-12-02", "week52_high": 120.0,
            "week52_high_date": "2026-06-01", "prev_week_high": 101.5, "prev_week_high_date": "2026-12-04", "prev_week_high_rounded": 102}
    calls = []

    def bundle(syms, day, official=None):               # AAA answers at once, BBB on the second ask, CCC never
        calls.append(list(syms))
        return {s: good for s in syms if s == "AAA" or (s == "BBB" and len(calls) >= 2)}

    off = {"week52_low": 75.0, "week52_low_date": "2026-11-20", "week52_high": 130.0, "week52_high_date": "2026-05-01",
           "trade_date": "2026-12-11", "company_name": "Gamma Limited"}
    saved = (nse_mcp.fetch_darvas_bundle, nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, cf.time.sleep)
    nse_mcp.fetch_darvas_bundle, nse_mcp.mcp_eligible = bundle, (lambda ref: True)
    nse_quote.fetch_official_52w = lambda syms, **k: {"CCC": off}
    cf.time.sleep = lambda s: None
    try:
        BullishCandleFetcher()._enrich(recs, date(2026, 12, 11), {s: frame for s in ("AAA", "BBB", "CCC")})
    finally:
        (nse_mcp.fetch_darvas_bundle, nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, cf.time.sleep) = saved
    a, b, c = recs
    assert calls[0] == ["AAA", "BBB", "CCC"] and calls[1] == ["BBB", "CCC"] and calls[2] == ["CCC"]   # only the skipped ones again
    assert a["week52_low"] == 80.0 and b["week52_low"] == 80.0
    assert (c["week52_low"], c["week52_high"], c["zone"]) == (75.0, 130.0, "🟢 Green")             # NSE quote API figures
    assert c["prev_week_high"] is not None and c["prev_week_high_rounded"] is not None             # from the candles held
    assert c["company_name"] == "Gamma Limited"                                                    # NSE's own name, no Yahoo


def test_company_names_are_cached_and_fall_back_to_the_symbol():
    import yfinance
    cf._NAME_CACHE.clear()
    cf._NAME_CACHE["AAA"] = "Alpha Ltd"
    real = yfinance.Ticker

    def boom(*a, **k):
        raise RuntimeError("offline")
    yfinance.Ticker = boom
    try:
        got = BullishCandleFetcher._company_names(["AAA", "ZZZ"])
    finally:
        yfinance.Ticker = real
        cf._NAME_CACHE.clear()
    assert got == {"AAA": "Alpha Ltd", "ZZZ": "ZZZ"}


def test_the_nightly_job_rescans_the_saved_symbols_and_saves_under_the_same_name():
    import json
    import scripts.midnight_refresh as mr

    class Log:
        def __init__(self): self.lines = []
        def info(self, m): self.lines.append(m)
        warning = info

    class FakeDB:
        def __init__(self, sessions): self.sessions, self.saved = sessions, []
        def get_scan_sessions(self, phone, limit=1, scan_type=""): return self.sessions
        def save_scan_session(self, phone, name, rows, scan_type=""): self.saved.append((phone, name, rows, scan_type))

    old = [{"symbol": "AAA"}, {"symbol": "BBB"}]
    real = BullishCandleFetcher.fetch_many
    BullishCandleFetcher.fetch_many = lambda self, syms, ref_date=None, use_yahoo=True, enrich=True: [
        BullishCandleFetcher.build_record(i, s, _engulfing_frame() if s == "AAA" else None, date(2026, 12, 11), "NSE MCP")
        for i, s in enumerate(syms, start=1)]
    try:
        db, log = FakeDB([{"scan_name": "My list.csv", "results_json": json.dumps(old)}]), Log()
        mr._refresh_bullish_candle(db, "9000000001", log)
        phone, name, rows, scan_type = db.saved[0]
        assert (phone, name, scan_type) == ("9000000001", "My list.csv", "bullish_candle")
        assert [r["symbol"] for r in rows] == ["AAA", "BBB"] and rows[0]["engulfing"] and rows[1]["error"]
        assert any("1 with a bullish pattern" in l for l in log.lines)
        empty = FakeDB([])                                           # no saved scan: skipped quietly, nothing written
        mr._refresh_bullish_candle(empty, "9000000001", Log())
        assert empty.saved == []
    finally:
        BullishCandleFetcher.fetch_many = real


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
