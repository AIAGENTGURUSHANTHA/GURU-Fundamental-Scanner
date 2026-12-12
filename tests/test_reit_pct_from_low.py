"""'% from 52W Low' on the REIT & InvIT Strategy table, after '52W Low Date', like the Guru Magic tables.
Run: python tests/test_reit_pct_from_low.py   (drives the real app on a throw-away database)"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _row(sym, price, low):
    return {"Symbol": sym, "Company Name": sym.title(), "Type": "InvIT", "Current Price": price, "Previous Close": price,
            "% Change": 0.0, "52W Low": low, "52W Low Date": "2026-03-27", "52W High": 90.0, "52W High Date": "2026-12-03",
            "Current Date": "2026-12-11", "Zone": "RED", "Prev Week High": 80.94, "Prev Wk High Date": "2026-12-07",
            "Source": "NSE MCP"}


def test_the_column_sits_after_52w_low_date_and_uses_the_guru_magic_formula():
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
    phone = "9000000077"
    db.add_user(phone, is_active=True, is_admin=False, added_by="test")
    user = db.get_user(phone)
    db.save_scan_session(phone, "Seed", [_row("CAPINVIT", 80.51, 67.0), _row("NOLOW", 50.0, None)], scan_type="reit")

    at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["user"] = user
    at.session_state["section"] = "nicolas_darvas"
    at.run()
    assert not at.exception, [str(e.value) for e in at.exception]
    # the results table = the one with a Zone column (the Top 5 suggestions table above it has the other two columns too)
    tables = [d.value for d in at.dataframe if {"% from 52W Low", "52W Low Date", "Zone"} <= set(d.value.columns)]
    assert tables, "the REIT table has no '% from 52W Low' column"
    df = tables[0]
    cols = list(df.columns)
    assert cols[cols.index("52W Low Date") + 1] == "% from 52W Low"                   # right after the 52W low date
    got = dict(zip(df["Symbol"], df["% from 52W Low"]))
    assert got["CAPINVIT"] == round((80.51 - 67.0) / 67.0 * 100, 2) == 20.16          # (price - low) / low x 100
    assert got["NOLOW"] != got["NOLOW"] or got["NOLOW"] is None                       # no 52W low: blank, never a crash
    assert "Source" in cols                                                           # earlier column still there


if __name__ == "__main__":
    test_the_column_sits_after_52w_low_date_and_uses_the_guru_magic_formula()
    print("PASS test_the_column_sits_after_52w_low_date_and_uses_the_guru_magic_formula\n1 tests passed")
