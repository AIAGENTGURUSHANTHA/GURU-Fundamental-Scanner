"""ETF magic SIP rows: the page and the nightly job must save the SAME layout.  Run: python tests/test_etf_magic_sip_rows.py

The old nightly job saved the fetcher's raw dict (dma124, history_close ...): the tab then showed None for Number, Current price,
Previous close, % change and SRTV, and PSUBANK's unadjusted 124 DMA of 197.75.
"""
import json
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from src.data.etf_magic_sip import build_result_rows

PAGE_KEYS = {"number", "symbol", "company_code", "current_price", "prev_close", "pct_prev_close_change", "dma124", "srtv",
             "monthly_investment", "ref_date", "history_source", "price_source", "nse_live_time", "error"}


def test_the_rows_have_the_layout_the_table_shows_and_srtv_is_price_over_124_dma():
    histories = {"PSUBANK": {"symbol": "PSUBANK", "dma124": 86.13, "history_close": 97.96, "history_prev_close": 97.85,
                             "ref_date": "2026-12-11", "history_source": "NSE MCP", "company_code": "INF174KA1A86", "error": None},
                 "GOLDBEES": {"symbol": "GOLDBEES", "dma124": 118.48, "history_close": 104.37, "history_prev_close": 104.0,
                              "ref_date": "2026-12-11", "history_source": "NSE MCP", "company_code": "", "error": None},
                 "NOSUCH": {"symbol": "NOSUCH", "dma124": None, "error": "Could not load at least 124 daily closing prices."}}
    sources = {"PSUBANK": {"number": 61, "company_code": "", "monthly_investment": 5000.0}, "GOLDBEES": {"number": 8}, "NOSUCH": {}}
    quotes = {"PSUBANK": {"price": 98.05, "prev_close": 97.85, "time": "11-Dec-2026 15:30:00"}}
    rows = build_result_rows(["PSUBANK", "GOLDBEES", "NOSUCH"], sources, histories, quotes)
    assert [r["symbol"] for r in rows] == ["GOLDBEES", "PSUBANK", "NOSUCH"]                    # lowest SRTV first, no-ratio last
    assert all(PAGE_KEYS <= set(r) for r in rows)
    ps = next(r for r in rows if r["symbol"] == "PSUBANK")
    assert ps["number"] == 61 and ps["company_code"] == "INF174KA1A86" and ps["monthly_investment"] == 5000.0
    assert ps["current_price"] == 98.05 and ps["prev_close"] == 97.85 and ps["pct_prev_close_change"] == 0.2     # NSE quote wins
    assert ps["dma124"] == 86.13 and ps["srtv"] == 1.14 and ps["price_source"] == "NSE quote"                    # the sheet's 1.14
    gb = next(r for r in rows if r["symbol"] == "GOLDBEES")
    assert gb["current_price"] == 104.37 and gb["price_source"] == "NSE MCP" and gb["srtv"] == 0.88            # no quote: history close
    bad = rows[-1]
    assert bad["error"] and bad["srtv"] is None and bad["current_price"] is None


def test_the_nightly_job_saves_that_layout_keeps_the_users_numbers_and_never_saves_raw_fetcher_output():
    import scripts.midnight_refresh as mr
    from src.data import last_session, nse_mcp
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher as F
    old_page_rows = [{"number": 61, "symbol": "PSUBANK", "company_code": "INF174KA1A86", "monthly_investment": 5000.0, "dma124": 197.75},
                     {"number": 8, "symbol": "GOLDBEES", "company_code": "", "monthly_investment": 0.0}]

    class FakeDB:
        saved = []
        def get_scan_sessions(self, phone, limit=1, scan_type=""):
            return [{"scan_name": "mine.csv", "results_json": json.dumps(old_page_rows)}]
        def save_scan_session(self, phone, name, rows, scan_type=""): FakeDB.saved.append((name, rows, scan_type))

    class Log:
        def info(self, m): pass
        warning = info
    idx = pd.bdate_range("2026-05-04", periods=140)
    frame = pd.DataFrame({"Close": [90.0 + (i % 7) for i in range(140)]}, index=idx)
    passed = {}
    saved = (F.fetch, nse_mcp.fetch_history_ohlc, last_session.prefetch, last_session.get_bar)

    def fetch(self, symbol, ref_date=None, company_code="", official_history=None):
        passed[symbol] = official_history
        return {"symbol": symbol, "dma124": 86.13 if symbol == "PSUBANK" else 118.48, "history_close": 97.96, "history_prev_close": 97.85,
                "ref_date": "2026-12-11", "history_source": "NSE MCP", "company_code": company_code or "INF", "error": None}
    F.fetch = fetch
    nse_mcp.fetch_history_ohlc = lambda syms, ref=None, days=0, **k: {"PSUBANK": frame, "GOLDBEES": frame}
    last_session.prefetch = lambda syms, **k: None
    last_session.get_bar = lambda sym: {"close": 98.05, "prev_close": 97.85, "date": "2026-12-11"}
    try:
        mr._refresh_etf_magic_sip(FakeDB(), "9000000001", Log())
    finally:
        F.fetch, nse_mcp.fetch_history_ohlc, last_session.prefetch, last_session.get_bar = saved
    (name, rows, scan_type), = FakeDB.saved
    assert (name, scan_type) == ("mine.csv", "etf_magic_sip")
    assert all(PAGE_KEYS <= set(r) for r in rows), rows                                           # the page's layout, not raw fetcher output
    ps = next(r for r in rows if r["symbol"] == "PSUBANK")
    assert ps["number"] == 61 and ps["monthly_investment"] == 5000.0 and ps["company_code"] == "INF174KA1A86"
    assert ps["dma124"] == 86.13 and ps["current_price"] == 98.05 and ps["srtv"] == 1.14             # not 197.75, not None
    assert passed["PSUBANK"] is frame and passed["GOLDBEES"] is frame                              # the shared official history was used


def test_an_old_format_saved_scan_is_rebuilt_once_when_the_tab_opens():
    from test_bullish_candle_page import _env, _run, PHONE
    from test_etf_magic_sip_page import _stub, _restore
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")
    calls, real = _stub()
    try:
        # what the old nightly job saved: raw fetcher fields only
        db.save_scan_session(PHONE, "mine.csv", [{"symbol": "PSUBANK", "dma124": 197.75, "history_close": 97.96, "error": None},
                                                 {"symbol": "GOLDBEES", "dma124": 118.48, "history_close": 104.37, "error": None}],
                             scan_type="etf_magic_sip")
        at = _run(user, section="etf_strategy")
        assert sorted(calls) == ["GOLDBEES", "PSUBANK"]                                           # rebuilt on opening, no button needed
        rows = at.session_state["etf_magic_sip_data"]
        assert all(PAGE_KEYS <= set(r) for r in rows) and all(r["dma124"] == 100.0 for r in rows)  # the stub's fresh 124 DMA
        n = len(calls)
        _run(None, at=at)
        assert len(calls) == n                                                                    # once
    finally:
        _restore(real)
        db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")


def test_a_refresh_that_would_lose_fields_never_overwrites_a_working_scan():
    import scripts.midnight_refresh as mr
    good = [{"symbol": "A", "srtv": 0.9, "current_price": 10.0, "error": None}, {"symbol": "B", "srtv": 1.1, "current_price": 11.0, "error": None}]
    raw = [{"symbol": "A", "dma124": 9.0, "error": None}, {"symbol": "B", "dma124": 10.0, "error": None}]
    assert mr._layout_regressed(good, raw) == ["current_price", "srtv"]
    superset = [{**r, "extra": 1} for r in good]
    assert mr._layout_regressed(good, good) == [] and mr._layout_regressed(good, superset) == []   # growing a layout is fine
    assert mr._layout_regressed(good, [{"symbol": "A", "error": "x"}]) == []                       # all-error night: not a layout change
    assert mr._layout_regressed([], raw) == []

    class FakeDB:
        saved = []
        def get_scan_sessions(self, phone, limit=1, scan_type=""): return [{"scan_name": "x", "results_json": json.dumps(good)}]
        def save_scan_session(self, *a, **k): FakeDB.saved.append(a)

    class Log:
        errors = []
        def info(self, m): pass
        warning = info
        def error(self, m): Log.errors.append(m)
    mr._refresh_simple_fetcher(FakeDB(), "9", "some_scan", lambda sym, ref: {"symbol": sym, "dma124": 1.0, "error": None}, Log(), "X", workers=2)
    assert FakeDB.saved == [] and "NOT saved" in Log.errors[0]                                     # the working scan is kept


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
