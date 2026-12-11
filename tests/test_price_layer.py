"""Offline tests for the uniform NSE price layer in app.py (_fetch_nse_live_prices_bulk).

The functions are lifted out of app.py with `ast` (importing app.py would start Streamlit).
Run:  python tests/test_price_layer.py
"""
import ast
import os
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_WANT = {"_expected_session_by_clock", "_price_date", "_official_closes", "_fetch_nse_live_prices_bulk"}


def _load():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in _WANT]
    assert {f.name for f in funcs} == _WANT
    ns = {"date": date, "datetime": datetime, "timedelta": timedelta, "timezone": timezone,
          "IST": timezone(timedelta(hours=5, minutes=30))}
    exec(compile(ast.Module(body=funcs, type_ignores=[]), "app_funcs", "exec"), ns)
    return ns


def _rec(price, day):
    return {"price": price, "time": f"{day} 15:30:00", "prev_close": price - 1}


def _setup(ns, *, market_open, expected, official, scraped):
    calls = []
    ns["_is_market_open"] = lambda: market_open
    ns["_expected_session_by_clock"] = lambda: expected
    ns["_official_closes"] = lambda syms: {s: official[s] for s in syms if s in official}
    ns["_fetch_nse_prices_scraped"] = lambda syms: calls.append(list(syms)) or {s: scraped[s] for s in syms if s in scraped}
    return calls


def test_market_closed_and_mcp_current_means_no_scraping():
    ns = _load()
    calls = _setup(ns, market_open=False, expected=date(2026, 12, 10),
                   official={"A": _rec(10, "10-Dec-2026"), "B": _rec(20, "10-Dec-2026")}, scraped={})
    out = ns["_fetch_nse_live_prices_bulk"](["A", "B"])
    assert out["A"]["price"] == 10 and out["B"]["price"] == 20 and calls == []


def test_symbols_the_mcp_cannot_answer_fall_back_to_scraping():
    ns = _load()
    calls = _setup(ns, market_open=False, expected=date(2026, 12, 10),
                   official={"A": _rec(10, "10-Dec-2026")}, scraped={"B": _rec(21, "10-Dec-2026")})
    out = ns["_fetch_nse_live_prices_bulk"](["A", "B"])
    assert out["A"]["price"] == 10 and out["B"]["price"] == 21 and calls == [["B"]]


def test_evening_before_the_mcp_publishes_the_newer_scraped_close_wins():
    ns = _load()   # clock says 11-Dec should exist (after 15:30) but the MCP still serves 10-Dec
    _setup(ns, market_open=False, expected=date(2026, 12, 11),
           official={"A": _rec(10, "10-Dec-2026")}, scraped={"A": _rec(11, "11-Dec-2026")})
    assert ns["_fetch_nse_live_prices_bulk"](["A"])["A"]["price"] == 11


def test_an_older_scraped_price_never_replaces_the_official_one():
    ns = _load()
    _setup(ns, market_open=False, expected=date(2026, 12, 11),
           official={"A": _rec(10, "10-Dec-2026")}, scraped={"A": _rec(9, "09-Dec-2026")})
    assert ns["_fetch_nse_live_prices_bulk"](["A"])["A"]["price"] == 10


def test_market_open_uses_live_quotes_and_mcp_only_fills_gaps():
    ns = _load()
    calls = _setup(ns, market_open=True, expected=date(2026, 12, 10),
                   official={"A": _rec(10, "10-Dec-2026"), "B": _rec(20, "10-Dec-2026")},
                   scraped={"A": {"price": 10.5, "time": "11-Dec-2026 11:02:11", "prev_close": 10}})
    out = ns["_fetch_nse_live_prices_bulk"](["A", "B"])
    assert out["A"]["price"] == 10.5 and out["B"]["price"] == 20 and calls == [["A", "B"]]


def test_mcp_down_behaves_exactly_as_before():
    ns = _load()
    ns["_is_market_open"] = lambda: False
    ns["_expected_session_by_clock"] = lambda: date(2026, 12, 10)

    def boom(_):
        raise RuntimeError("MCP unreachable")
    ns["_official_closes"] = boom
    ns["_fetch_nse_prices_scraped"] = lambda syms: {s: _rec(5, "10-Dec-2026") for s in syms}
    assert ns["_fetch_nse_live_prices_bulk"](["A"])["A"]["price"] == 5


def test_price_date_parses_both_nse_formats_and_rejects_junk():
    ns = _load()
    assert ns["_price_date"]({"time": "10-Dec-2026 15:30:00"}) == date(2026, 12, 10)
    assert ns["_price_date"]({"time": "10-Dec-2026"}) == date(2026, 12, 10)
    assert ns["_price_date"]({"time": "nse_quote"}) is None and ns["_price_date"]({}) is None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
