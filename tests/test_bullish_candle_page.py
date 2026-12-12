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
}


def _stub_fetcher():
    from src.scrapers.candle_fetcher import BullishCandleFetcher as F

    def fetch_many(self, symbols, ref_date=None, use_yahoo=True):
        syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if s))
        return [F.build_record(i, s, CANDLES.get(s), ref_date or date(2026, 12, 11), "NSE MCP" if s in CANDLES else "")
                for i, s in enumerate(syms, start=1)]
    real = F.fetch_many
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
    return [d.value for d in at.dataframe if "Buy Above ₹↑" in d.value.columns]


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


def test_scan_lists_each_pattern_and_the_calculator_sizes_the_positions():
    db, user = _env()
    F, real = _stub_fetcher()
    try:
        at = _run(user)
        at = _scan(at, "HARAMICO, ENGULFCO, PIERCECO, PLAINCO, NOSUCHCO")
    finally:
        F.fetch_many = real
    labels = [t.label for t in at.tabs]
    assert "🟢 Bullish Harami (1)" in labels and "🟢 Bullish Engulfing (1)" in labels and "🟢 Piercing Line (1)" in labels
    assert "📋 All Scanned (5)" in labels
    harami, engulfing, piercing, all_rows = _tables(at)[:4]
    assert list(harami["Symbol"]) == ["HARAMICO"] and list(engulfing["Symbol"]) == ["ENGULFCO"] and list(piercing["Symbol"]) == ["PIERCECO"]
    assert list(all_rows["Symbol"]) == ["HARAMICO", "ENGULFCO", "PIERCECO", "PLAINCO", "NOSUCHCO"]
    pats = dict(zip(all_rows["Symbol"], all_rows["Patterns"]))
    assert pats == {"HARAMICO": "Bullish Harami", "ENGULFCO": "Bullish Engulfing", "PIERCECO": "Piercing Line",
                    "PLAINCO": "—", "NOSUCHCO": "NO DATA"}                               # the sheet's ALERT / NO DATA
    row = engulfing.iloc[0]                                                               # amount 30000 -> GTT 3000
    assert row["Buy Above ₹↑"] == 103 and row["GTT Amt (₹)"] == 3000.0 and row["Units"] == 30   # ceil(3000 / 103)
    assert row["Current Price (₹)"] == 102.0 and row["Prev Close (₹)"] == 95.0 and row["Trading Day"] == "2026-12-10"
    assert any("NOSUCHCO" in m.value for m in at.markdown)                                # listed under "could not be scanned"
    m = {x.label: x.value for x in at.metric}
    assert m["Symbols Scanned"] == "5" and m["Trading Day"] == "2026-12-10" and m["Loaded OK"] == "4"
    assert m["Patterns Found"] == "3"                                                     # three distinct symbols flagged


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
