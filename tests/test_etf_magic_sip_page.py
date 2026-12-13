"""ETF magic SIP tab: a newly chosen file is scanned straight away (once per file).  Run: python tests/test_etf_magic_sip_page.py

Drives the real app (AppTest, throw-away database) with the history / price sources stubbed.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from test_bullish_candle_page import _env, _run, PHONE


def _stub():
    """No network: history comes from a stub, every outgoing HTTP request fails fast."""
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher as F
    import requests
    calls = []

    def fetch(self, symbol, ref_date=None, company_code="", official_history=None):
        calls.append(symbol)
        return {"symbol": symbol, "dma124": 100.0, "history_close": 90.0, "history_prev_close": 89.0, "ref_date": "2026-12-11",
                "history_source": "NSE India", "company_code": company_code or "INF000", "error": None}
    from src.data import nse_mcp
    real = (F.fetch, requests.sessions.Session.request, nse_mcp.fetch_history_ohlc)
    nse_mcp.fetch_history_ohlc = lambda syms, ref=None, days=0, **k: {}           # no network: the stub supplies the history

    def boom(*a, **k):
        raise requests.ConnectionError("offline in tests")
    F.fetch = fetch
    requests.sessions.Session.request = boom
    return calls, real


def _restore(real):
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher as F
    import requests
    from src.data import nse_mcp
    F.fetch, requests.sessions.Session.request, nse_mcp.fetch_history_ohlc = real


def test_a_newly_chosen_file_is_scanned_by_itself_once_and_a_second_file_replaces_it():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")
    calls, real = _stub()
    try:
        at = _run(user, section="etf_strategy")
        at.file_uploader(key="etf_magic_sip_file_uploader").upload("first.csv", b"symbol\nGOLDBEES\nSILVERBEES\n", "text/csv")
        at = _run(None, at=at)
        assert sorted(calls) == ["GOLDBEES", "SILVERBEES"] and at.session_state["etf_magic_sip_active_scan_name"] == "first.csv"
        assert len(at.session_state["etf_magic_sip_data"]) == 2
        n = len(calls)
        at = _run(None, at=at)                                                    # any rerun (a click elsewhere): no second scan
        assert len(calls) == n
        at.file_uploader(key="etf_magic_sip_file_uploader").upload("second.csv", b"symbol\nNIFTYBEES\nBANKBEES\nITBEES\n", "text/csv")
        at = _run(None, at=at)                                                    # ANOTHER file: scanned too
        assert sorted(calls[n:]) == ["BANKBEES", "ITBEES", "NIFTYBEES"]
        assert at.session_state["etf_magic_sip_active_scan_name"] == "second.csv"
        assert sorted(r["symbol"] for r in at.session_state["etf_magic_sip_data"]) == ["BANKBEES", "ITBEES", "NIFTYBEES"]
        m = len(calls)
        at.button(key="etf_magic_sip_scan_file").click()                          # the button still scans the same file again
        at = _run(None, at=at)
        assert len(calls) == m + 3
    finally:
        _restore(real)
        db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")


def test_typing_symbols_still_scans_and_the_page_keeps_all_four_tabs():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")
    calls, real = _stub()
    try:
        at = _run(user, section="etf_strategy")
        at.text_area(key="etf_magic_sip_manual_input").set_value("psubank")
        at.button(key="etf_magic_sip_scan_manual").click()
        at = _run(None, at=at)
        assert calls == ["PSUBANK"] and at.session_state["etf_magic_sip_data"][0]["symbol"] == "PSUBANK"
        labels = [t.label for t in at.tabs]
        for want in ("📊 20DMA ETF SHOP DAILY", "📂 20 DMA ETF Holdings", "✨ ETF magic SIP", "📂 ETF Magic Holdings"):
            assert want in labels, labels
    finally:
        _restore(real)
        db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")


def test_the_magic_sip_scan_loads_the_official_history_of_all_symbols_once_and_passes_it_on():
    """Same NSE MCP history as GURU ETF SHOP (split adjusted): one call for every symbol, then each ETF's frame goes to its fetch."""
    import pandas as pd
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher as F
    from src.data import nse_mcp
    import requests
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")
    seen, mcp_calls = {}, []
    real = (F.fetch, requests.sessions.Session.request, nse_mcp.fetch_history_ohlc)
    frame = pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime(["2026-12-11"]))

    def fetch(self, symbol, ref_date=None, company_code="", official_history=None):
        seen[symbol] = official_history
        return {"symbol": symbol, "dma124": 100.0, "history_close": 90.0, "history_prev_close": 89.0, "ref_date": "2026-12-11",
                "history_source": "NSE MCP", "company_code": "INF000", "error": None}

    def boom(*a, **k):
        raise requests.ConnectionError("offline in tests")
    F.fetch, requests.sessions.Session.request = fetch, boom
    nse_mcp.fetch_history_ohlc = lambda syms, ref=None, days=0, **k: mcp_calls.append((list(syms), days)) or {"GOLDBEES": frame}
    try:
        at = _run(user, section="etf_strategy")
        at.text_area(key="etf_magic_sip_manual_input").set_value("goldbees, psubank")
        at.button(key="etf_magic_sip_scan_manual").click()
        at = _run(None, at=at)
    finally:
        F.fetch, requests.sessions.Session.request, nse_mcp.fetch_history_ohlc = real
        db.delete_scan_sessions_by_type(PHONE, "etf_magic_sip")
    assert len(mcp_calls) == 1 and sorted(mcp_calls[0][0]) == ["GOLDBEES", "PSUBANK"] and mcp_calls[0][1] >= 250
    assert seen["GOLDBEES"] is frame and seen["PSUBANK"] is None                    # PSUBANK: not answered -> its own fallback


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
