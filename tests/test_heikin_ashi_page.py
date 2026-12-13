"""GURU Heikein Ashi Candle Scanner page + holdings.  Run: python tests/test_heikin_ashi_page.py

Drives the real app (AppTest, throw-away database) with the data source stubbed, so it checks the page, not NSE.
"""
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_bullish_candle_page as B            # the same throw-away DB / AppTest helpers
from test_bullish_candle_page import _env, _run, PHONE

SECTION, PREFIX = "heikin_ashi", "heikin_ashi"

# symbol -> (flags, signals)
SIGNALS = {
    "CROSSCO": dict(cross722=True, sig_7_22="CROSSED ABOVE", crossall=False, sig_all="NOT ABOVE ALL", nearema7=True, sig_e7="JUST ABOVE EMA7", gap_e7=0.4),
    "ALLCO":   dict(cross722=False, sig_7_22="ABOVE", crossall=True, sig_all="CROSSED ABOVE ALL", nearema7=False, sig_e7="ABOVE EMA7", gap_e7=3.2),
    "NEARCO":  dict(cross722=False, sig_7_22="BELOW", crossall=False, sig_all="NOT ABOVE ALL", nearema7=True, sig_e7="NEARLY CROSSING", gap_e7=-0.6),
    "PLAINCO": dict(cross722=False, sig_7_22="BELOW", crossall=False, sig_all="NOT ABOVE ALL", nearema7=False, sig_e7="BELOW EMA7", gap_e7=-5.0),
}
PRICES = {"CROSSCO": (102.0, 100.0), "ALLCO": (150.0, 140.0), "NEARCO": (99.4, 98.9), "PLAINCO": (80.0, 82.0)}


def _stub():
    from src.scrapers.ha_fetcher import HeikinAshiFetcher as F

    def fetch_many(self, symbols, ref_date=None, use_yahoo=True, enrich=True):
        syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if s))
        F.scans.append(syms)
        rows = []
        for i, sym in enumerate(syms, 1):
            r = F.build_ha_record(i, sym, None, ref_date or date(2026, 12, 11), "")
            if sym in SIGNALS:
                px, pc = PRICES[sym]
                r.update(SIGNALS[sym], error=None, ref_date="2026-12-11", today_close=px, prev_close=pc,
                         pct_change=round((px - pc) / pc * 100, 2), ha_close=px - 0.3, data_source="NSE MCP",
                         **{f"ema{p}": px - 1.0 - p / 10 for p in (7, 10, 20, 22, 50, 100, 200)})
                r.update(B.ENRICH.get({"CROSSCO": "ENGULFCO", "ALLCO": "HARAMICO", "NEARCO": "PIERCECO", "PLAINCO": "PLAINCO"}[sym], {}))
                r["company_name"] = r.get("company_name") or sym.title()
                r["zone"] = "🟢 Green" if r["week52_low_date"] > r["week52_high_date"] else "🔴 Red"
            rows.append(r)
        return rows
    real = F.fetch_many
    F.scans = []
    F.fetch_many = fetch_many
    return F, real


def _scan(at, text):
    at.text_area(key=f"{PREFIX}_manual_input").set_value(text)
    at.button(key=f"{PREFIX}_scan_m").click()
    return _run(None, at=at)


def _tables(at):
    return [d.value for d in at.dataframe if "HA Close (₹)" in d.value.columns]


def test_the_page_is_in_the_sidebar_under_current_strategies_with_both_tabs():
    db, user = _env()
    at = _run(user, section=SECTION)
    assert at.button(key="nav_ha").label == "📈 GURU Heikein Ashi Candle Scanner"
    assert at.button(key="nav_bc").label == "🕯️ GURU Bullish Candle Scanner"              # the Bullish page is untouched
    page = " ".join(m.value for m in at.markdown)
    assert "GURU Heikein Ashi Candle Scanner" in page and "Heikin-Ashi Close" in page
    labels = [t.label for t in at.tabs]
    assert "📈 GURU Heikein Ashi Candle Scanner" in labels and "📂 GURU Heikein Ashi Candle Holdings" in labels
    # the three result tabs are there by default, before anything is scanned
    for want in ("🟢 EMA7 × EMA22 Cross (0)", "🟢 HA Close Above All EMAs (0)", "🟢 Just Above / Near EMA7 (0)", "📋 All Scanned (0)"):
        assert want in labels, labels
    assert not any("Heikein" in e.label and "Candle Scanner" in e.label for e in at.expander if "My " not in e.label)


def test_the_calculator_is_like_nifty50_with_amount_gtt_and_a_saved_plan():
    db, user = _env()
    at = _run(user, section=SECTION)
    assert at.number_input(key=f"{PREFIX}_invest_input").value == 30000.0
    at.number_input(key=f"{PREFIX}_invest_input").set_value(60000.0).run()
    at.button(key=f"{PREFIX}_plan_save").click()
    at = _run(None, at=at)
    assert db.get_user_plan(PHONE, f"{PREFIX}_plan")["data"] == {"amount": 60000.0}
    assert at.button(key=f"{PREFIX}_plan_delete").label == "🗑 Delete plan"
    assert any("₹6,000.00" in m.value for m in at.markdown)


NIFTY50_COLUMNS = B.NIFTY50_COLUMNS
HA_COLUMNS = ["HA Close (₹)", "EMA7 (₹)", "EMA10 (₹)", "EMA20 (₹)", "EMA22 (₹)", "EMA50 (₹)", "EMA100 (₹)", "EMA200 (₹)",
              "EMA7 vs EMA22", "HA Close vs All EMAs", "HA Close vs EMA7", "HA vs EMA7 Gap %", "Trading Day", "Source"]


def test_each_list_has_the_nifty50_columns_then_the_heikin_ashi_ones_and_all_scanned_shows_every_signal():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
        at = _scan(at, "CROSSCO, ALLCO, NEARCO, PLAINCO, NOSUCHCO")
    finally:
        F.fetch_many = real
    labels = [t.label for t in at.tabs]
    assert "🟢 EMA7 × EMA22 Cross (1)" in labels and "🟢 HA Close Above All EMAs (1)" in labels
    assert "🟢 Just Above / Near EMA7 (2)" in labels and "📋 All Scanned (5)" in labels, labels
    cross, allc, near, every = _tables(at)[:4]
    for t in (cross, allc, near):
        assert list(t.columns) == NIFTY50_COLUMNS + HA_COLUMNS, list(t.columns)
    assert list(cross["Symbol"]) == ["CROSSCO"] and list(allc["Symbol"]) == ["ALLCO"]
    assert sorted(near["Symbol"]) == ["CROSSCO", "NEARCO"]
    r = cross.iloc[0]                                                         # CROSSCO: same NIFTY50 calculations as the candle page
    assert r["% from 52W Low"] == 27.5 and r["Prev Wk High ₹↑"] == 102 and r["Units"] == 30 and r["GTT Amt (₹)"] == 3000.0
    assert r["EMA7 vs EMA22"] == "CROSSED ABOVE" and r["HA Close vs EMA7"] == "JUST ABOVE EMA7" and r["HA vs EMA7 Gap %"] == 0.4
    assert r["HA Close (₹)"] == 101.7 and r["EMA7 (₹)"] == 100.3
    assert list(every["Symbol"])[-1] == "NOSUCHCO" and "Signals" in every.columns
    assert every.set_index("Symbol").loc["NOSUCHCO", "Signals"] == "NO DATA"
    assert every.set_index("Symbol").loc["CROSSCO", "Signals"] == "EMA7 × EMA22 Cross + Just Above / Near EMA7"
    assert all(c in every.columns for c in ("EMA7 × EMA22 Cross", "HA Close Above All EMAs", "Just Above / Near EMA7"))


def test_a_new_file_is_scanned_automatically_and_save_restores_it_in_a_new_session():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
        at.file_uploader(key=f"{PREFIX}_file_uploader").upload("wl.csv", b"symbol\nCROSSCO\nPLAINCO\n", "text/csv")
        at = _run(None, at=at)
        assert F.scans == [["CROSSCO", "PLAINCO"]] and at.session_state[f"{PREFIX}_active_scan_name"] == "wl.csv"
        at = _run(None, at=at)                                                # the next rerun (e.g. a row click) must not re-scan
        assert len(F.scans) == 1
        at.button(key=f"{PREFIX}_save_btn").click()
        _run(None, at=at)
        back = _run(user, section=SECTION)                                    # brand-new session: auto-restore, nothing blank to heal
        assert "📋 All Scanned (2)" in [t.label for t in back.tabs] and len(F.scans) == 1
        assert any("My GURU Heikein Ashi Candle Scans" in e.label for e in back.expander)
    finally:
        F.fetch_many = real
    assert db.get_scan_sessions(PHONE, limit=3, scan_type=SECTION)[0]["symbol_count"] == 2


def test_a_restored_scan_with_blank_columns_is_completed_once_without_pressing_refresh():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        blank = [F.build_ha_record(1, "CROSSCO", None, date(2026, 12, 11), "") | {"error": None, "ref_date": "2026-12-11", "today_close": 102.0}]
        db.save_scan_session(PHONE, "old.csv", blank, scan_type=SECTION)       # saved while NSE was erroring: no 52W / prev-week data
        at = _run(user, section=SECTION)
        assert F.scans == [["CROSSCO"]], F.scans                               # completed straight away, on login
        rows = at.session_state[f"{PREFIX}_data"]
        assert rows[0]["week52_low"] is not None and rows[0]["prev_week_high"] is not None
        _run(None, at=at)
        assert len(F.scans) == 1                                               # ... and only once
    finally:
        F.fetch_many = real
        db.delete_scan_sessions_by_type(PHONE, SECTION)


def test_holdings_has_one_book_per_signal():
    db, user = _env()
    at = _run(user, section=SECTION)
    labels = [t.label for t in at.tabs]
    for want in ("🟢 EMA7 × EMA22 Holdings", "🟢 All-EMA Cross Holdings", "🟢 Near EMA7 Holdings"):
        assert want in labels, labels
    assert sum("Add New BUY" in e.label for e in at.expander) >= 3
    hid = db.add_holding(PHONE, "ha_ema722_equity", {"symbol": "CROSSCO", "company_name": "Cross Co", "buy_date": "2026-12-10",
                         "buy_price": 100.0, "buy_qty": 10, "notes": ""})
    try:
        assert len(db.get_holdings(PHONE, "ha_ema722_equity")) == 1
        assert db.get_holdings(PHONE, "ha_all_ema_equity") == [] and db.get_holdings(PHONE, "ha_ema7_equity") == []
    finally:
        db.delete_holding(hid, PHONE)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
