"""Save plan / Delete plan on every tab's Investment Calculator.  Run: python tests/test_invest_plan_buttons.py

Part 1 lifts the plan helpers out of app.py (importing it would start Streamlit) and drives them with a
fake session and database.  Part 2 runs the real app on a throw-away database with Streamlit's AppTest.
"""
import ast
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_FUNCS = {"_plan_defaults", "_tf_keys", "_tf_seed_state", "_tf_save_cb", "_tf_delete_cb"}
_ASSIGNS = {"_TF_DEFAULTS", "_PLAN_INT_FIELDS", "_POM_PREFIXES"}


class _FakeDB:
    def __init__(self):
        self.rows = {}

    def get_user_plan(self, phone, key):
        r = self.rows.get((phone, key))
        return {"data": dict(r), "updated_at": "2026-12-11 07:00:00"} if r is not None else None

    def save_user_plan(self, phone, key, data):
        self.rows[(phone, key)] = dict(data)

    def delete_user_plan(self, phone, key):
        return self.rows.pop((phone, key), None) is not None


def _load(user="9000000001"):
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    body = []
    for n in ast.parse(src).body:
        if isinstance(n, ast.FunctionDef) and n.name in _FUNCS:
            body.append(n)
        elif isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in _ASSIGNS:
            body.append(n)
    assert len(body) == len(_FUNCS) + len(_ASSIGNS)
    state = {"user": {"phone_number": user} if user else None}
    fake_st = type("S", (), {"session_state": state})()
    db = _FakeDB()
    ns = {"st": fake_st, "db": db}
    exec(compile(ast.Module(body=body, type_ignores=[]), "app_plan", "exec"), ns)
    return ns, state, db


def test_only_guru_tension_free_has_the_four_field_plan():
    ns, *_ = _load()
    assert set(ns["_tf_keys"]("khazana")) == {"amount", "n", "pct", "sips"}
    for tab in ("darvas", "darvas_nn50", "gold_silver", "reit"):
        assert list(ns["_tf_keys"](tab)) == ["amount"], tab
    assert ns["_tf_keys"]("reit")["amount"] == "reit_invest_input"            # same widget key as before


def test_default_amounts_are_unchanged():
    ns, *_ = _load()
    assert ns["_plan_defaults"]("darvas")["amount"] == 30000.0
    assert ns["_plan_defaults"]("gold_silver")["amount"] == 30000.0
    assert ns["_plan_defaults"]("reit")["amount"] == 50000.0


def test_amount_starts_at_the_default_then_at_the_saved_value():
    ns, state, db = _load()
    ns["_tf_seed_state"]("darvas")
    assert state["darvas_invest_input"] == 30000.0 and state["darvas_plan_saved"] is None
    db.save_user_plan("9000000001", "reit_plan", {"amount": 75000.0})
    ns["_tf_seed_state"]("reit")
    assert state["reit_invest_input"] == 75000.0 and state["reit_plan_saved"]["data"]["amount"] == 75000.0


def test_seeding_never_overwrites_what_the_user_is_typing():
    ns, state, db = _load()
    db.save_user_plan("9000000001", "darvas_plan", {"amount": 75000.0})
    state["darvas_invest_input"] = 12345.0
    ns["_tf_seed_state"]("darvas")
    assert state["darvas_invest_input"] == 12345.0


def test_save_stores_the_amount_under_that_tabs_own_key():
    ns, state, db = _load()
    ns["_tf_seed_state"]("darvas_nn50")
    state["darvas_nn50_invest_input"] = 45000
    ns["_tf_save_cb"]("darvas_nn50")
    assert db.rows == {("9000000001", "darvas_nn50_plan"): {"amount": 45000.0}}
    assert state["darvas_nn50_plan_msg"][0] == "success" and state["darvas_nn50_plan_saved"]["data"]["amount"] == 45000.0


def test_each_tab_and_each_user_keeps_its_own_plan():
    ns, state, db = _load()
    for tab, amt in (("darvas", 1000), ("gold_silver", 2000), ("reit", 3000)):
        ns["_tf_seed_state"](tab); state[f"{tab}_invest_input"] = amt; ns["_tf_save_cb"](tab)
    assert {k[1]: v["amount"] for k, v in db.rows.items()} == {"darvas_plan": 1000.0, "gold_silver_plan": 2000.0, "reit_plan": 3000.0}
    ns2, state2, _ = _load(user="9000000002"); ns2["_tf_seed_state"]("darvas")
    assert state2["darvas_invest_input"] == 30000.0                           # another user: not their value


def test_an_empty_amount_or_no_login_is_refused_with_a_message():
    ns, state, db = _load()
    ns["_tf_seed_state"]("reit"); state["reit_invest_input"] = None
    ns["_tf_save_cb"]("reit")
    assert state["reit_plan_msg"][0] == "warning" and db.rows == {}
    ns2, state2, db2 = _load(user=None); ns2["_tf_seed_state"]("reit"); ns2["_tf_save_cb"]("reit")
    assert state2["reit_plan_msg"][0] == "error" and db2.rows == {}


def test_delete_removes_the_saved_plan_and_clears_the_field():
    ns, state, db = _load()
    ns["_tf_seed_state"]("darvas"); state["darvas_invest_input"] = 45000; ns["_tf_save_cb"]("darvas")
    ns["_tf_delete_cb"]("darvas")
    assert db.rows == {} and state["darvas_invest_input"] is None and state["darvas_plan_saved"] is None
    assert state["darvas_plan_vals"] == {"amount": None} and state["darvas_plan_msg"][0] == "info"


def test_guru_tension_free_still_saves_all_four_fields_typed():
    ns, state, db = _load()
    ns["_tf_seed_state"]("khazana")
    state.update({"khazana_invest_input": 30000, "khazana_plan_n_input": 12.0,
                  "khazana_plan_pct_input": 20, "khazana_plan_sips_input": 15.0})
    ns["_tf_save_cb"]("khazana")
    data = db.rows[("9000000001", "khazana_plan")]
    assert data == {"amount": 30000.0, "n": 12, "pct": 20.0, "sips": 15}
    assert isinstance(data["n"], int) and isinstance(data["sips"], int)


def test_real_app_buttons_save_restore_and_delete_on_every_calculator():
    from config import Config
    tmp = tempfile.mkdtemp()
    Config.DB_PATH = os.path.join(tmp, "t.db")                                # never touch the real database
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
    phone = "9000000099"
    db.add_user(phone, is_active=True, is_admin=False, added_by="test")
    user = db.get_user(phone)

    def session(section="nicolas_darvas"):
        at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=120)
        at.session_state["authenticated"] = True
        at.session_state["user"] = user
        at.session_state["section"] = section
        return at.run()

    at = session()
    assert not at.exception, [str(e.value) for e in at.exception]
    for tab in ("darvas", "darvas_nn50", "reit"):                             # all calculators on this page
        assert at.button(key=f"{tab}_plan_save").label == "💾 Save plan", tab
        assert at.button(key=f"{tab}_plan_delete").label == "🗑 Delete plan", tab
        assert at.number_input(key=f"{tab}_invest_input").value in (30000.0, 50000.0), tab

    at.number_input(key="darvas_invest_input").set_value(45000.0)
    at.number_input(key="reit_invest_input").set_value(61000.0).run()
    at.button(key="darvas_plan_save").click().run()
    at.button(key="reit_plan_save").click().run()
    assert db.get_user_plan(phone, "darvas_plan")["data"] == {"amount": 45000.0}
    assert db.get_user_plan(phone, "reit_plan")["data"] == {"amount": 61000.0}
    assert db.get_user_plan(phone, "darvas_nn50_plan") is None                # untouched tabs stay unsaved

    back = session()                                                          # "come back later": a brand-new session
    assert back.number_input(key="darvas_invest_input").value == 45000.0
    assert back.number_input(key="reit_invest_input").value == 61000.0
    assert back.number_input(key="darvas_nn50_invest_input").value == 30000.0

    back.button(key="darvas_plan_delete").click().run()
    assert db.get_user_plan(phone, "darvas_plan") is None
    assert back.number_input(key="darvas_invest_input").value is None         # cleared for a fresh start
    assert db.get_user_plan(phone, "reit_plan") is not None
    assert not back.exception


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
