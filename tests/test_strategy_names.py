"""The four strategy names shown in the app.  Run: python tests/test_strategy_names.py

  Guru Magic Strategy        -> GURU Magic BOX Strategy
  Guru Tension Free Strategy -> GURU Peace Of Mind Strategy
  ALL ETF Strategy           -> GURU ETF Strategy
  Guru Smart Strategy        -> GURU Reverse BOX Strategy
Only the display names change: section ids, scan types, saved-plan keys and widget keys stay as they were.
"""
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

NEW = {"nicolas_darvas": "GURU Magic BOX Strategy", "khazana": "GURU Peace Of Mind Strategy",
       "etf_strategy": "GURU ETF Strategy", "reverse_db": "GURU Reverse BOX Strategy"}
NAV = {"nicolas_darvas": "nav_nd", "khazana": "nav_kh", "etf_strategy": "nav_etf_strat", "reverse_db": "nav_rdb"}
OLD = ("Guru Magic Strategy", "Guru Tension Free", "ALL ETF Strategy", "ALL ETF STRATEGY", "Guru Smart Strategy")


def test_no_old_strategy_name_is_left_in_the_app_source():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    for old in OLD:
        assert not re.search(re.escape(old), src, re.I), old
    assert not re.search(r"Guru Smart (Scan|Holdings|Strategy)", src)            # (GURU SMART BUSINESS is another section)
    assert "GURU SMART BUSINESS" in src                                          # ... and it is untouched


def test_internal_keys_did_not_change():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    for key in ("nav_nd", "nav_kh", "nav_etf_strat", "nav_rdb", 'prefix="khazana"', 'scan_type="reverse_db"',
                'scan_type="darvas_nn50"', '"nicolas_darvas":', '"reverse_db":'):
        assert key in src, key


def test_the_real_app_shows_the_new_names_in_the_sidebar_page_header_and_banner():
    from config import Config
    Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    import scripts.midnight_refresh as mr
    mr.refresh_due = lambda *a, **k: False
    mr.run_refresh = lambda *a, **k: None
    import src.data.last_session as ls
    ls.set_network(False)
    from streamlit.testing.v1 import AppTest
    from src.database.db_manager import db
    from datetime import datetime, timedelta, timezone      # close the app's own "10 PM nightly refresh" gate so these
    db.set_system_setting("last_scheduled_refresh_date",    # tests behave the same at any hour of the day
                          datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d"))
    db.add_user("9000000055", is_active=True, is_admin=False, added_by="test")
    user = db.get_user("9000000055")
    for section, name in NEW.items():
        at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=120)
        at.session_state["authenticated"] = True
        at.session_state["user"] = user
        at.session_state["section"] = section
        at.run()
        assert not at.exception, (section, [str(e.value) for e in at.exception])
        assert name in at.button(key=NAV[section]).label, (section, at.button(key=NAV[section]).label)   # sidebar
        page = " ".join(m.value for m in at.markdown)
        assert name in page, f"{section}: '{name}' not shown on the page / banner"                       # header + banner
        for old in ("Guru Magic Strategy", "Guru Tension Free", "ALL ETF", "Guru Smart Strategy"):
            assert old not in page, f"{section}: old name '{old}' still shown"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
