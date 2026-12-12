"""Stored login tokens must be readable from the database (so a restart / redeploy keeps people logged in).
Run: python tests/test_session_tokens.py"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _db():
    from config import Config
    Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    from src.database.db_manager import db
    return db


def test_a_saved_token_gives_its_phone_number_back():
    db = _db()
    db.save_session_token("tok-abc", "9000000012", days=2)
    assert db.get_session_phone("tok-abc") == "9000000012"        # raised DetachedInstanceError before the fix


def test_unknown_expired_and_deleted_tokens_give_none():
    db = _db()
    assert db.get_session_phone("nope") is None
    db.save_session_token("tok-old", "9000000012", days=-1)       # already expired
    assert db.get_session_phone("tok-old") is None
    db.save_session_token("tok-del", "9000000012", days=2)
    db.delete_session_token("tok-del")
    assert db.get_session_phone("tok-del") is None


def test_the_app_restores_a_login_from_the_database_after_a_restart():
    """The app's own lookup (memory cache first, then the database) with an empty memory cache = a fresh server."""
    import scripts.midnight_refresh as mr
    mr.refresh_due = lambda *a, **k: False
    mr.run_refresh = lambda *a, **k: None
    import src.data.last_session as ls
    ls.set_network(False)
    db = _db()
    if not db.get_user("9000000013"):
        db.add_user("9000000013", is_active=True, is_admin=False, added_by="test")
    db.save_session_token("tok-restart", "9000000013", days=2)
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=120)
    at.query_params["_s"] = "tok-restart"
    at.run()
    assert not at.exception, [str(e.value) for e in at.exception]
    assert at.session_state["authenticated"] is True and at.session_state["user"]["phone_number"] == "9000000013"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
