"""GURU Peace Of Mind page: POM NIFTY50 (renamed), its BANKNIFTY duplicate and Gold and Silver.  Run: python tests/test_pom_tabs.py"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from test_bullish_candle_page import _env, _run, PHONE


def test_the_tabs_are_renamed_and_the_banknifty_pair_sits_before_gold_and_silver():
    db, user = _env()
    at = _run(user, section="khazana")
    labels = [t.label for t in at.tabs]
    want = ["📦 GURU POM NIFTY50 Strategy", "📂 GURU POM NIFTY50 Holdings", "📦 GURU POM BANKNIFTY Strategy",
            "📂 GURU POM BANKNIFTY Holdings", "📦 Gold and Silver Strategy", "📂 Gold and Silver Holdings"]
    pos = [labels.index(w) for w in want]
    assert pos == sorted(pos), labels                                                  # in this order (input tabs sit between them)
    assert "📦 GURU Peace Of Mind Strategy" not in labels and "📂 GURU Peace Of Mind Holdings" not in labels
    assert at.button(key="nav_kh").label == "📦 GURU Peace Of Mind Strategy"          # the sidebar / page name is unchanged


def test_the_banknifty_screener_is_an_independent_copy_with_its_own_calculator_scans_and_holdings():
    db, user = _env()
    at = _run(user, section="khazana")
    keys = {w.key for w in at.number_input if w.key}
    # the full four-field plan (amount, instruments, first investment %, SIP instalments) for BOTH POM screeners
    for prefix in ("khazana", "pom_banknifty"):
        assert at.button(key=f"{prefix}_plan_save").label == "💾 Save plan"
        assert sum(k.startswith(f"{prefix}_") for k in keys) == 4, (prefix, sorted(keys))
        assert at.text_area(key=f"{prefix}_manual_input") is not None
    assert not any(k.startswith("gold_silver_") and "pom" in k for k in keys)
    # own state: a saved plan of one screener never shows in the other
    at.number_input(key="pom_banknifty_invest_input").set_value(45000.0).run()
    at.button(key="pom_banknifty_plan_save").click()
    at = _run(None, at=at)
    assert db.get_user_plan(PHONE, "pom_banknifty_plan")["data"]["amount"] == 45000.0
    other = db.get_user_plan(PHONE, "khazana_plan")
    assert other is None or other["data"].get("amount") != 45000.0
    # holdings: separate books
    hid = db.add_holding(PHONE, "pom_banknifty_equity", {"symbol": "HDFCBANK", "company_name": "HDFC Bank", "buy_date": "2026-12-10",
                         "buy_price": 860.0, "buy_qty": 5, "notes": ""})
    try:
        assert len(db.get_holdings(PHONE, "pom_banknifty_equity")) == 1 and db.get_holdings(PHONE, "khazana_equity") == []
    finally:
        db.delete_holding(hid, PHONE)


def test_the_sidebar_lists_the_saved_scans_of_each_screener_and_the_nightly_job_refreshes_the_banknifty_scans():
    db, user = _env()
    db.save_scan_session(PHONE, "banks.csv", [{"symbol": "HDFCBANK", "error": None, "ref_date": "2026-12-11"}], scan_type="pom_banknifty")
    try:
        at = _run(user, section="khazana")
        assert any("GURU POM BANKNIFTY Scans" in e.label for e in at.expander) and any("GURU POM NIFTY50 Scans" in e.label for e in at.expander)
        assert any(b.key.startswith("pom_banknifty_load_") for b in at.button)
    finally:
        db.delete_scan_sessions_by_type(PHONE, "pom_banknifty")
    src = open(os.path.join(ROOT, "scripts", "midnight_refresh.py"), encoding="utf-8").read()
    assert '_refresh_darvas(_d, _p, _lg, "pom_banknifty")' in src and '"pom_banknifty", "gold_silver"' in src
    assert "pom_banknifty" in open(os.path.join(ROOT, "scripts", "verify_52w.py"), encoding="utf-8").read()
    assert "pom_banknifty" in open(os.path.join(ROOT, "scripts", "verify_freshness.py"), encoding="utf-8").read()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
