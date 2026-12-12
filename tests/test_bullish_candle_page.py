"""GURU Bullish Candle Scanner page + holdings.  Run: python tests/test_bullish_candle_page.py

Drives the real app (AppTest, throw-away database) with the candle data source stubbed, so it checks the page, not NSE.
"""
import os
import sys
import tempfile
from datetime import date

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PHONE = "9000000066"


def _frame(po, pc, o, h, lo, c):
    idx = pd.to_datetime(["2026-12-09", "2026-12-10"])
    return pd.DataFrame({"Open": [po, o], "High": [max(po, pc) + 1, h], "Low": [min(po, pc) - 1, lo], "Close": [pc, c],
                         "Volume": [1.0, 1.0]}, index=idx)


# symbol -> candles (yesterday, today): one clear example of each pattern, one with none, one failing
CANDLES = {
    "HARAMICO": _frame(100, 90, 93, 98, 92, 97),          # green body inside yesterday's red body
    "ENGULFCO": _frame(100, 95, 94, 103, 93, 102),        # engulfs, body 8 >= 5.5
    "PIERCECO": _frame(100, 90, 88, 97, 87, 96),          # gap down, closes at 96 >= midpoint 95, < 100
    "PLAINCO": _frame(90, 100, 101, 105, 100, 104),       # green then green: nothing
    "YAHOOCO": _frame(100, 95, 94, 103, 93, 102),         # an engulfing whose candles came from Yahoo
}


# NIFTY50-table data the real fetcher adds (52-week figures, previous-week high, company name) - distinct low dates
ENRICH = {
    "HARAMICO": dict(company_name="Harami Co Ltd", week52_low=80.0, week52_low_date="2026-11-20", week52_high=140.0,
                     week52_high_date="2026-03-02", prev_week_high=99.0, prev_week_high_date="2026-12-03", prev_week_high_rounded=99),
    "ENGULFCO": dict(company_name="Engulf Co Ltd", week52_low=80.0, week52_low_date="2026-12-02", week52_high=120.0,
                     week52_high_date="2026-06-01", prev_week_high=101.5, prev_week_high_date="2026-12-04", prev_week_high_rounded=102),
    "PIERCECO": dict(company_name="Pierce Co Ltd", week52_low=70.0, week52_low_date="2026-10-01", week52_high=130.0,
                     week52_high_date="2026-02-02", prev_week_high=98.5, prev_week_high_date="2026-12-02", prev_week_high_rounded=99),
    "PLAINCO": dict(company_name="", week52_low=60.0, week52_low_date="2026-12-08", week52_high=110.0,
                    week52_high_date="2026-05-01", prev_week_high=103.0, prev_week_high_date="2026-12-01", prev_week_high_rounded=103),
}


def _stub_fetcher():
    from src.scrapers.candle_fetcher import BullishCandleFetcher as F

    def fetch_many(self, symbols, ref_date=None, use_yahoo=True, enrich=True):
        syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if s))
        F.scans.append(syms)
        rows = []
        for i, sym in enumerate(syms, start=1):
            r = F.build_record(i, sym, CANDLES.get(sym), ref_date or date(2026, 12, 11), "NSE MCP" if sym in CANDLES else "")
            if sym in ENRICH:
                r.update(ENRICH[sym])
                hd, ld = r["week52_high_date"], r["week52_low_date"]
                r["zone"] = "🟢 Green" if ld > hd else "🔴 Red"
            if sym == "YAHOOCO":                                         # one symbol the MCP did not answer for
                r["data_source"], r["note"] = "Yahoo Finance", "NSE MCP did not answer (MCPError: boom)"
            rows.append(r)
        return rows
    real = F.fetch_many
    F.scans = []
    F.fetch_many = fetch_many
    return F, real


def _env():
    from config import Config
    Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    import scripts.midnight_refresh as mr
    mr.refresh_due = lambda *a, **k: False
    mr.run_refresh = lambda *a, **k: None
    import src.data.last_session as ls
    ls.set_network(False)
    from src.database.db_manager import db
    from datetime import datetime, timedelta, timezone
    db.set_system_setting("last_scheduled_refresh_date",          # close the app's own "10 PM nightly refresh" gate
                          datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d"))
    if not db.get_user(PHONE):
        db.add_user(PHONE, is_active=True, is_admin=False, added_by="test")
    return db, db.get_user(PHONE)


def _run(user, section="bullish_candle", at=None):
    from streamlit.testing.v1 import AppTest
    if at is None:
        at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=120)
        at.session_state["authenticated"] = True
        at.session_state["user"] = user
        at.session_state["section"] = section
    at.run()
    assert not at.exception, [str(e.value) for e in at.exception]
    return at


def _scan(at, text):
    at.text_area(key="bullish_candle_manual_input").set_value(text)
    at.button(key="bullish_candle_scan_m").click()
    return _run(None, at=at)


def _tables(at):
    """The scanner's tables: [Harami, Engulfing, Piercing, All] (those that exist), keyed by their widget order."""
    return [d.value for d in at.dataframe if {"Prev Wk High ₹↑", "Body ×"} <= set(d.value.columns)]


def test_the_page_is_in_the_sidebar_under_current_strategies_with_banner_and_both_tabs():
    db, user = _env()
    at = _run(user)
    assert at.button(key="nav_bc").label == "🕯️ GURU Bullish Candle Scanner"
    page = " ".join(m.value for m in at.markdown)
    assert "GURU Bullish Candle Scanner" in page and "Bullish Harami" in page
    labels = [t.label for t in at.tabs]
    assert "🕯️ GURU Bullish Candle Scanner" in labels and "📂 GURU Bullish Candle Holdings" in labels
    assert at.button(key="nav_nd").label == "📦 GURU Magic BOX Strategy"                  # the other four are untouched
    assert {"nav_kh", "nav_etf_strat", "nav_rdb"} <= {b.key for b in at.button}


def test_the_calculator_is_like_nifty50_with_amount_gtt_and_a_saved_plan():
    db, user = _env()
    at = _run(user)
    assert at.number_input(key="bullish_candle_invest_input").value == 30000.0           # same default as NIFTY50
    assert at.button(key="bullish_candle_plan_save").label == "💾 Save plan"
    assert at.button(key="bullish_candle_plan_delete").label == "🗑 Delete plan"
    at.number_input(key="bullish_candle_invest_input").set_value(45000.0).run()
    at.button(key="bullish_candle_plan_save").click()
    at = _run(None, at=at)
    assert db.get_user_plan(PHONE, "bullish_candle_plan")["data"] == {"amount": 45000.0}
    assert any("₹4,500.00" in m.value for m in at.markdown)                               # GTT = amount / 10


NIFTY50_COLUMNS = ["#", "Symbol", "Company", "Current Price (₹)", "Prev Close (₹)", "% Chg", "52W Low (₹)", "52W Low Date",
                   "% from 52W Low", "52W High (₹)", "52W High Date", "Zone", "Prev Wk High (₹)", "Prev Wk High Date",
                   "% from Prev Wk High", "Prev Wk High ₹↑", "GTT Amt (₹)", "Units"]
CANDLE_COLUMNS = ["Open (₹)", "High (₹)", "Low (₹)", "Prev Open (₹)", "Body ×", "Trading Day", "Source"]


def _flatten(block):
    for i in sorted(block.children):
        node = block.children[i]
        yield node
        if hasattr(node, "children"):
            yield from _flatten(node)


def test_pattern_tables_use_the_nifty50_columns_and_calculations_plus_the_candle_columns():
    db, user = _env()
    F, real = _stub_fetcher()
    try:
        at = _run(user)
        at = _scan(at, "HARAMICO, ENGULFCO, PIERCECO, PLAINCO, NOSUCHCO")
    finally:
        F.fetch_many = real
    harami, engulfing, piercing, all_rows = _tables(at)[:4]
    for t in (harami, engulfing, piercing):                                      # same columns as NIFTY50, then the candle ones
        assert list(t.columns) == NIFTY50_COLUMNS + CANDLE_COLUMNS, list(t.columns)
    assert "Buy Above ₹↑" not in engulfing.columns                                # my own calculation is gone
    r = engulfing.iloc[0]                                                          # ENGULFCO: close 102, low 80, prev-wk high 101.5
    assert r["Company"] == "Engulf Co Ltd" and r["Current Price (₹)"] == 102.0 and r["Prev Close (₹)"] == 95.0
    assert r["% from 52W Low"] == 27.5                                             # (102 - 80) / 80 x 100, like NIFTY50
    assert r["% from Prev Wk High"] == 0.49 and r["Prev Wk High ₹↑"] == 102        # (102 - 101.5) / 101.5 x 100
    assert r["GTT Amt (₹)"] == 3000.0 and r["Units"] == 30                         # ceil(3000 / 102), NIFTY50's formula
    assert r["Zone"] == "🟢 Green" and str(r["52W Low Date"])[:10] == "2026-12-02"
    assert (r["Open (₹)"], r["High (₹)"], r["Low (₹)"], r["Prev Open (₹)"], r["Body ×"]) == (94.0, 103.0, 93.0, 100.0, 1.6)
    assert r["Trading Day"] == "2026-12-10" and r["Source"] == "NSE MCP"
    # All Scanned: same sort as the NIFTY50 table (most recent 52W low first, no-data last), Patterns + a column per pattern
    assert list(all_rows["Symbol"]) == ["PLAINCO", "ENGULFCO", "HARAMICO", "PIERCECO", "NOSUCHCO"]
    assert list(all_rows["#"]) == [1, 2, 3, 4, 5] and "Patterns" in all_rows.columns
    assert all(c in all_rows.columns for c in ("Bullish Harami", "Bullish Engulfing", "Piercing Line"))
    assert all_rows.set_index("Symbol").loc["NOSUCHCO", "Patterns"] == "NO DATA"


def test_there_is_no_collapsible_section_and_the_pattern_tabs_are_always_there():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, "bullish_candle")                                 # (earlier tests saved scans)
    at = _run(user)                                                                          # before anything is scanned
    labels = [t.label for t in at.tabs]
    for want in ("🟢 Bullish Harami (0)", "🟢 Bullish Engulfing (0)", "🟢 Piercing Line (0)", "📋 All Scanned (0)"):
        assert want in labels, labels
    assert not any(e.label == "🕯️ GURU Bullish Candle Scanner" for e in at.expander)        # no collapsible results section
    assert any("results appear here" in i.value for i in at.info)                           # a hint instead of empty tabs
    F, real = _stub_fetcher()
    try:
        at = _scan(at, "HARAMICO, ENGULFCO")
    finally:
        F.fetch_many = real
    assert not any(e.label == "🕯️ GURU Bullish Candle Scanner" for e in at.expander)        # still none with results
    assert {x.label for x in at.metric} >= {"Symbols Scanned", "Trading Day", "Loaded OK", "Patterns Found"}   # on the page itself
    order = [(getattr(n, "type", ""), getattr(n, "label", "")) for n in _flatten(at.main)]
    i_metric = next(i for i, (k, l) in enumerate(order) if k == "metric" and l == "Symbols Scanned")
    i_tab = next(i for i, (k, l) in enumerate(order) if k == "tab" and l.startswith("🟢 Bullish Harami ("))
    assert i_metric < i_tab                                                                  # summary first, tabs right below


def test_uploading_a_file_scans_it_automatically_once_per_file():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, "bullish_candle")
    F, real = _stub_fetcher()
    try:
        at = _run(user)
        assert F.scans == []                                                                 # nothing scanned yet
        at.file_uploader(key="bullish_candle_file_uploader").upload("watchlist.csv", b"symbol\nENGULFCO\nHARAMICO\n", "text/csv")
        at = _run(None, at=at)                                                               # no Scan button pressed
        assert F.scans == [["ENGULFCO", "HARAMICO"]]                                          # scanned by the upload alone
        assert at.session_state["bullish_candle_active_scan_name"] == "watchlist.csv"
        assert "🟢 Bullish Engulfing (1)" in [t.label for t in at.tabs] and "📋 All Scanned (2)" in [t.label for t in at.tabs]
        at = _run(None, at=at)                                                               # any later rerun: no re-scan
        assert len(F.scans) == 1
        at.file_uploader(key="bullish_candle_file_uploader").upload("other.csv", b"symbol\nPIERCECO\n", "text/csv")
        at = _run(None, at=at)                                                               # a different file: scanned again
        assert F.scans[-1] == ["PIERCECO"] and len(F.scans) == 2
        assert at.session_state["bullish_candle_active_scan_name"] == "other.csv"
    finally:
        F.fetch_many = real


def test_scan_lists_each_pattern_and_shows_why_yahoo_was_used():
    db, user = _env()
    F, real = _stub_fetcher()
    try:
        at = _run(user)
        at = _scan(at, "HARAMICO, ENGULFCO, PIERCECO, PLAINCO, NOSUCHCO, YAHOOCO")
    finally:
        F.fetch_many = real
    labels = [t.label for t in at.tabs]
    assert "🟢 Bullish Harami (1)" in labels and "🟢 Bullish Engulfing (2)" in labels and "🟢 Piercing Line (1)" in labels
    assert "📋 All Scanned (6)" in labels
    m = {x.label: x.value for x in at.metric}
    assert m["Symbols Scanned"] == "6" and m["Trading Day"] == "2026-12-10" and m["Loaded OK"] == "5"
    assert m["Patterns Found"] == "4"
    caps = " ".join(c.value for c in at.caption)
    assert "1 symbol(s) used Yahoo Finance candles" in caps and "boom" in caps                      # the visible reason
    assert any("NOSUCHCO" in x.value for x in at.markdown)                                          # listed under "could not be scanned"


def test_save_restores_the_scan_in_a_new_session_and_is_listed_in_the_sidebar():
    db, user = _env()
    F, real = _stub_fetcher()
    try:
        at = _run(user)
        at = _scan(at, "ENGULFCO, PLAINCO")
        at.button(key="bullish_candle_save_btn").click()
        _run(None, at=at)
    finally:
        F.fetch_many = real
    saved = db.get_scan_sessions(PHONE, limit=5, scan_type="bullish_candle")
    assert saved and saved[0]["symbol_count"] == 2
    back = _run(user)                                                                     # brand-new session: auto-restore
    assert "📋 All Scanned (2)" in [t.label for t in back.tabs]
    assert any("My GURU Bullish Candle Scans" in e.label for e in back.expander)


def test_holdings_has_one_book_per_candlestick_pattern():
    db, user = _env()
    at = _run(user)
    labels = [t.label for t in at.tabs]
    for want in ("🟢 Bullish Harami Holdings", "🟢 Bullish Engulfing Holdings", "🟢 Piercing Line Holdings"):
        assert want in labels, labels
    assert sum("Add New BUY" in e.label for e in at.expander) >= 3                         # an add form in each book
    hid = db.add_holding(PHONE, "bullish_harami_equity", {"symbol": "HARAMICO", "company_name": "Harami Co",
                         "buy_date": "2026-12-10", "buy_price": 97.0, "buy_qty": 10, "notes": ""})
    try:
        assert len(db.get_holdings(PHONE, "bullish_harami_equity")) == 1
        assert db.get_holdings(PHONE, "bullish_engulfing_equity") == [] and db.get_holdings(PHONE, "piercing_line_equity") == []
    finally:
        db.delete_holding(hid, PHONE)      # an open holding makes every page render fetch a live NSE price for it
    assert db.get_holdings(PHONE, "bullish_harami_equity") == []


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
