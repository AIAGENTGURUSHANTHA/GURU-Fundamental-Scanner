"""Offline tests for where the REIT & InvIT tab gets its 52-week figures.  Run: python tests/test_reit_sources.py

The incident: CAPINVIT showed 52W low 79.77 / high 80.85, both dated 11-Dec -- ONE day's range from Yahoo's BSE
ticker -- while NSE and the NSE MCP both said 67.00 (27-Mar) / 81.98 (03-Dec).
"""
import os
import sys
from datetime import date

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.data import nse_mcp
from src.data import reit_invit_tracker as rit
import scripts.midnight_refresh as mr
import scripts.verify_52w as v52

_REAL_FROM_QUOTE = rit._official_from_nse_quote
rit._official_from_nse_quote = lambda sym, series_order: None        # tests never reach the real NSE quote client

SYM = "CAPINVIT"
MCP = {"week52_low": 67.0, "week52_low_date": "2026-03-27", "week52_high": 81.98, "week52_high_date": "2026-12-03",
       "prev_close": 79.92, "current_price": 80.51, "prev_week_high": 80.94, "prev_week_high_date": "2026-12-07",
       "ref_date": "2026-12-11"}
QUOTE = {"wk_high": 81.98, "wk_high_d": date(2026, 12, 3), "wk_low": 67.0, "wk_low_d": date(2026, 3, 27),
         "cur_price": 80.8, "prev_close": 79.92, "trade_date": date(2026, 12, 11)}


class Env:
    """Patch everything fetch_symbols reaches for, remembering which sources were asked."""
    def __init__(self, *, market_open, mcp=None, quote=None, yahoo=None):
        self.asked = []
        self.keep = {}
        self.patch = {
            (rit, "_market_open_now"): lambda: market_open,
            (rit, "_fetch_yfinance_bulk"): lambda syms: (self.asked.append("yahoo") or (yahoo or {})),
            (rit, "_get_nse_52w"): lambda sym, ser: (self.asked.append("quote") or quote),
            (rit, "_fetch_one_bhavcopy"): lambda d: None,
            (rit, "_fetch_equity_history"): lambda *a, **k: None,
            (nse_mcp, "fetch_darvas_bundle"): lambda syms, day, **k: (self.asked.append("mcp") or
                                                                      ({s: dict(mcp) for s in syms} if mcp else {})),
        }

    def __enter__(self):
        for (mod, name), fn in self.patch.items():
            self.keep[(mod, name)] = getattr(mod, name)
            setattr(mod, name, fn)
        import time
        self._sleep, time.sleep = time.sleep, (lambda *_: None)
        return self

    def __exit__(self, *exc):
        for (mod, name), fn in self.keep.items():
            setattr(mod, name, fn)
        import time
        time.sleep = self._sleep

    def run(self):
        rows, failed, _ = rit.fetch_symbols([SYM])
        return rows, failed


def test_market_closed_uses_the_mcp_for_prices_and_nses_published_52_week_figures():
    off = dict(QUOTE, wk_high=82.00)                              # NSE publishes a slightly different high than daily bars give
    with Env(market_open=False, mcp=MCP, quote=off) as e:
        rows, failed = e.run()
    r = rows[0]
    assert r["Source"] == "NSE MCP + quote API" and not failed
    assert (r["52W Low"], r["52W High"]) == (67.0, 82.0)          # NSE's own 52-week figure wins ...
    assert r["Current Price"] == 80.51 and r["Prev Week High"] == 80.94      # ... prices / prev-week high stay the MCP's
    assert r["52W Low Date"] == date(2026, 3, 27) and r["52W High Date"] == date(2026, 12, 3)


def test_market_closed_with_the_quote_api_blocked_falls_back_to_the_mcps_own_52_week_figures():
    with Env(market_open=False, mcp=MCP, quote=None) as e:
        r = e.run()[0][0]
    assert (r["52W Low"], r["52W High"], r["Source"]) == (67.0, 81.98, "NSE MCP")      # the CAPINVIT numbers, not 79.77/80.85


def test_market_open_asks_the_live_quote_api_first_and_the_mcp_backs_it_up():
    with Env(market_open=True, mcp=MCP, quote=QUOTE) as e:
        assert e.run()[0][0]["Source"] == "NSE GetQuoteApi"
    with Env(market_open=True, mcp=MCP, quote=None) as e:
        assert e.run()[0][0]["Source"] == "NSE MCP"


def test_a_symbol_the_mcp_does_not_know_still_comes_from_the_quote_api():
    with Env(market_open=False, mcp=None, quote=QUOTE) as e:
        r = e.run()[0][0]
    assert r["Source"] == "NSE GetQuoteApi" and r["52W Low"] == 67.0


def test_after_the_close_a_quote_api_row_shows_the_official_close_not_the_last_trade():
    """BAGMANE: the MCP has no history for it (so the quote API supplies the 52-week figures) but it does have
    the official close; the quote API's lastPrice (107.90) is the last trade, not the close (107.81)."""
    from src.data import last_session
    bar = {"symbol": SYM, "date": "2026-12-11", "open": 107.45, "high": 107.9, "low": 106.61, "close": 107.81,
           "prev_close": 107.19, "volume": 1}
    quote = dict(QUOTE, cur_price=107.9, prev_close=107.0)
    with Env(market_open=False, mcp=None, quote=quote):
        last_session._cache[SYM] = (float("inf"), bar)
        real, last_session._network = last_session._network, False
        try:
            r = rit.fetch_symbols([SYM])[0][0]
        finally:
            last_session._network = real
            last_session._cache.pop(SYM, None)
    assert r["Source"] == "NSE GetQuoteApi" and r["Current Price"] == 107.81 and r["Previous Close"] == 107.19
    assert r["52W Low"] == 67.0                                  # the 52-week figures still come from the quote API
    with Env(market_open=True, mcp=None, quote=quote):            # market open: the live last price is what is wanted
        assert rit.fetch_symbols([SYM])[0][0]["Current Price"] == 107.9


def test_a_failed_mcp_batch_is_asked_again():
    calls = []
    with Env(market_open=False, mcp=None, quote=None):
        answers = iter([{}, {SYM: dict(MCP)}, {}])
        nse_mcp.fetch_darvas_bundle = lambda syms, day, **k: (calls.append(list(syms)) or next(answers))
        syms = [SYM, "A1", "A2", "A3"]                     # >10% missing -> retry, then only the still-missing ones
        rows, _, _ = rit.fetch_symbols(syms)
    assert calls == [syms, syms, ["A1", "A2", "A3"]], calls
    assert any(r["Symbol"] == SYM and r["Source"] == "NSE MCP" for r in rows)


def test_nothing_from_nse_means_the_symbol_is_reported_failed_not_filled_with_thin_yahoo_data():
    thin = {"wk_high": 80.85, "wk_high_d": date(2026, 12, 11), "wk_low": 79.77, "wk_low_d": date(2026, 12, 11),
            "cur_price": 80.7, "prev_close": 80.7}
    with Env(market_open=False, mcp=None, quote=None, yahoo={}) as e:   # the bulk helper itself rejects thin data
        rows, failed = e.run()
    assert rows == [] and failed == [SYM]
    assert thin["wk_high_d"] == thin["wk_low_d"]            # (the shape of the old wrong answer, for the record)


def _download_frame(sym, n):
    idx = pd.bdate_range(end="2026-12-11", periods=n)
    cols = pd.MultiIndex.from_product([[f"{sym}.NS"], ["Open", "High", "Low", "Close", "Volume"]])
    base = np.linspace(70, 80, n)
    return pd.DataFrame(np.column_stack([base, base + 1, base - 1, base, np.full(n, 1000.0)]), index=idx, columns=cols)


def test_yahoo_bulk_rejects_a_history_too_short_to_be_a_year_and_accepts_a_real_one():
    import yfinance
    real, real_t = yfinance.download, yfinance.Ticker

    class Empty:                                           # keeps the per-symbol pass offline too
        def __init__(self, *_): pass
        def history(self, **k): return pd.DataFrame()
    yfinance.Ticker = Empty
    try:
        yfinance.download = lambda *a, **k: _download_frame(SYM, 20)
        assert rit._fetch_yfinance_bulk([SYM]) == {}
        yfinance.download = lambda *a, **k: _download_frame(SYM, 1)
        assert rit._fetch_yfinance_bulk([SYM]) == {}
        yfinance.download = lambda *a, **k: _download_frame(SYM, 245)
        got = rit._fetch_yfinance_bulk([SYM])
        assert SYM in got and got[SYM]["wk_low"] < got[SYM]["wk_high"]
    finally:
        yfinance.download, yfinance.Ticker = real, real_t


def test_the_bse_ticker_is_never_requested_and_the_nse_lookup_never_falls_back_to_yahoo():
    import yfinance
    asked = []

    class T:
        def __init__(self, name): asked.append(name)
        def history(self, **k):
            idx = pd.bdate_range(end="2026-12-11", periods=1)
            return pd.DataFrame({"Open": [80.2], "High": [80.85], "Low": [79.77], "Close": [80.5]}, index=idx)
    real_t, real_dl = yfinance.Ticker, yfinance.download
    yfinance.Ticker, yfinance.download = T, (lambda *a, **k: pd.DataFrame())
    try:
        assert rit._fetch_yfinance_bulk([SYM]) == {}                       # per-symbol pass: .NS only, thin -> rejected
        assert not any(n.endswith(".BO") for n in asked), asked
        import requests
        real_sess = requests.Session

        class Dead:
            def get(self, *a, **k): raise requests.ConnectionError("blocked")
        requests.Session = Dead
        asked.clear()
        try:
            assert rit._get_nse_52w(SYM, "IV") is None                     # NSE blocked -> None, NOT a Yahoo number
        finally:
            requests.Session = real_sess
        assert asked == [], asked
    finally:
        yfinance.Ticker, yfinance.download = real_t, real_dl


def test_the_nightly_verifier_flags_a_capinvit_style_row_and_passes_a_correct_one():
    official = {SYM: {"week52_high": 81.98, "week52_high_date": "2026-12-03", "week52_low": 67.0, "week52_low_date": "2026-03-27"}}
    wrong = {"Symbol": SYM, "52W Low": 79.77, "52W Low Date": "2026-12-11", "52W High": 80.85, "52W High Date": "2026-12-11"}
    right = {"Symbol": SYM, "52W Low": 67.0, "52W Low Date": "2026-03-27", "52W High": 81.98, "52W High Date": "2026-12-03"}
    n, bad = v52.check([wrong], official, v52.REIT_KEYS)
    assert n == 1 and len(bad) == 1 and "week52_low saved 79.77 vs NSE 67.0" in bad[0]
    assert v52.check([right], official, v52.REIT_KEYS) == (1, [])
    darvas = {"symbol": "RELIANCE", "week52_high": 1611.8, "week52_low": 1.0, "week52_high_date": "2026-01-01", "week52_low_date": "2026-02-02"}
    assert v52.check([darvas], {"RELIANCE": {"week52_high": 1611.8, "week52_low": 1.0, "week52_high_date": "2026-01-01",
                                              "week52_low_date": "2026-02-02"}}) == (1, [])        # Guru Magic rows unchanged


def test_a_fresh_yahoo_row_never_replaces_an_earlier_nse_row_of_the_same_session():
    nse = {"Symbol": "A", "Source": "NSE MCP + quote API", "Current Date": "2026-12-11", "52W Low": 67.0}
    yahoo = {"Symbol": "A", "Source": "Yahoo Finance", "Current Date": date(2026, 12, 11), "52W Low": 66.5}
    assert mr._prefer_nse_row(yahoo, nse) is nse                                  # the night NSE was throttled
    newer = dict(yahoo, **{"Current Date": date(2026, 12, 12)})
    assert mr._prefer_nse_row(newer, nse) is newer                                # a NEWER session's Yahoo row is still better
    fresh_nse = {"Symbol": "A", "Source": "NSE MCP", "Current Date": date(2026, 12, 11)}
    assert mr._prefer_nse_row(fresh_nse, nse) is fresh_nse                        # a fresh NSE row always wins
    assert mr._prefer_nse_row(yahoo, None) is yahoo and mr._prefer_nse_row(None, nse) is nse and mr._prefer_nse_row(None, None) is None
    assert mr._prefer_nse_row(yahoo, {"Source": "Yahoo Finance", "Current Date": "2026-12-11"}) is yahoo


def test_the_reit_52_week_figures_ask_nse_again_before_falling_back_to_history():
    """KRT: the quote API says 129.07, the daily-bar history says 129.0. A throttled first answer must not decide the row."""
    from src.data import reit_invit_tracker as rit
    good = {"wk_high": 129.07, "wk_high_d": date(2025, 12, 12), "wk_low": 107.8, "wk_low_d": date(2026, 3, 23)}
    calls, slept = [], []

    def getter(sym, ser):
        calls.append((sym, ser))
        return good if len(calls) >= 5 else None                     # RR, IV fail twice (two rounds), then NSE answers
    got = rit._official_52w_patient("KRT", ["RR", "IV"], sleep=slept.append, getter=getter)
    assert got == good and slept == [3, 8] and len(calls) == 5      # waited 3 s then 8 s, never the full 15 s
    first = rit._official_52w_patient("KRT", ["RR", "IV"], sleep=slept.append, getter=lambda s, r: good if r == "IV" else None)
    assert first == good                                              # the second series answered in the first round: no waiting
    slept.clear()
    assert rit._official_52w_patient("X", ["RR"], sleep=slept.append, getter=lambda s, r: None) is None and slept == [3, 8, 15]
    partial = {"wk_high": 1.0, "wk_low": 0.5, "wk_high_d": None, "wk_low_d": None}   # no dates = not usable
    assert rit._official_52w_patient("X", ["RR"], sleep=lambda s: None, getter=lambda s, r: partial) is None


def test_preloaded_official_reit_figures_are_used_without_asking_nse_again():
    """The nightly job fetches every REIT's official 52-week figures once up front (like the Darvas scans)."""
    from src.data import nse_quote
    nse_quote._PRELOADED_REIT["KRT"] = {"week52_high": 129.07, "week52_high_date": "2025-12-12",
                                        "week52_low": 107.8, "week52_low_date": "2026-03-23"}
    try:
        got = rit._official_52w_patient("krt", ["RR", "IV"], sleep=lambda s: (_ for _ in ()).throw(AssertionError("must not wait")),
                                        getter=lambda s, r: (_ for _ in ()).throw(AssertionError("must not call NSE")))
        assert got == {"wk_high": 129.07, "wk_high_d": date(2025, 12, 12), "wk_low": 107.8, "wk_low_d": date(2026, 3, 23)}
    finally:
        nse_quote.clear_preload()
    assert "KRT" not in nse_quote._PRELOADED_REIT                                  # the end of the run forgets them


def test_preload_reit_stores_what_nse_answered(monkeypatch=None):
    from src.data import nse_quote
    saved = nse_quote.fetch_official_52w_reit
    nse_quote.fetch_official_52w_reit = lambda syms: {"KRT": {"week52_high": 1.0}, "NHIT": {"week52_high": 2.0}}
    try:
        assert nse_quote.preload_reit(["KRT", "NHIT", "ZZZ"]) == 2 and set(nse_quote._PRELOADED_REIT) == {"KRT", "NHIT"}
    finally:
        nse_quote.fetch_official_52w_reit = saved
        nse_quote.clear_preload()


def test_the_nightly_reit_refresh_asks_again_for_symbols_that_failed_before_keeping_old_rows():
    import json
    from src.data import reit_invit_tracker as rt
    calls = []

    def fake_fetch(symbols, ref_date=None, series_map=None):
        calls.append(list(symbols))
        if len(calls) == 1:                                   # first pass: KRT and NHIT fail, the rest answer
            ok = [s for s in symbols if s not in ("KRT", "NHIT")]
            return [{"Symbol": s, "Source": "NSE MCP + quote API", "Current Date": date(2026, 12, 11)} for s in ok], ["KRT", "NHIT"], "info"
        return [{"Symbol": s, "Source": "NSE MCP + quote API", "Current Date": date(2026, 12, 11)} for s in symbols], [], "info"

    class FakeDB:
        saved = []
        def get_scan_sessions(self, phone, limit=1, scan_type=""):
            return [{"scan_name": "R", "results_json": json.dumps([{"Symbol": "KRT", "52W High": 129.0}])}]
        def save_scan_session(self, phone, name, rows, scan_type=""): FakeDB.saved.append(rows)

    class Log:
        def info(self, m): pass
        warning = info
    sf, sl = rt.fetch_symbols, mr._time.sleep
    rt.fetch_symbols, mr._time.sleep = fake_fetch, lambda s: None
    try:
        mr._refresh_reit(FakeDB(), "9", Log())
    finally:
        rt.fetch_symbols, mr._time.sleep = sf, sl
    assert calls[1] == ["KRT", "NHIT"]                                              # only the failed ones are asked again
    krt = next(r for r in FakeDB.saved[0] if r["Symbol"] == "KRT")
    assert krt["Source"] == "NSE MCP + quote API" and "52W High" not in krt         # the fresh row, not the stale 129.0 one


def test_the_sturdy_nse_quote_client_answers_in_this_modules_format_and_backs_up_the_modules_own_helper():
    """KRT / BAGMANE / CAPINVIT / CUBEINVIT / NHIT have no Yahoo data, so when this module's own quote helper failed on the
    nightly runner they failed too. The sturdier src/data/nse_quote client (what the nightly verification uses) now backs it up."""
    from src.data import nse_quote
    figures = {"week52_high": 129.07, "week52_high_date": "2025-12-12", "week52_low": 107.8, "week52_low_date": "2026-03-23",
               "trade_date": "2026-12-11"}
    saved = (nse_quote.fetch_one, rit._official_from_nse_quote, rit._get_nse_52w)
    asked = []
    nse_quote.fetch_one = lambda sym, series=None: asked.append((sym, series)) or figures
    try:
        got = _REAL_FROM_QUOTE("KRT", ["RR", "IV"])
        assert got == {"wk_high": 129.07, "wk_high_d": date(2025, 12, 12), "wk_low": 107.8, "wk_low_d": date(2026, 3, 23),
                       "trade_date": date(2026, 12, 11)}
        assert asked[0] == ("KRT", ("RR", "IV", "IL"))                                  # the symbol's own series first, then the rest
        # this module's own helper never answers; the sturdy client does, in the first round, so nobody waits
        rit._get_nse_52w = lambda sym, ser: None
        rit._official_from_nse_quote = _REAL_FROM_QUOTE
        slept = []
        off = rit._official_52w_patient("KRT", ["RR", "IV"], sleep=slept.append)
        assert off and off["wk_high"] == 129.07 and off["wk_low_d"] == date(2026, 3, 23) and slept == []
        nse_quote.fetch_one = lambda sym, series=None: None                              # neither answers: waits, then gives up
        assert rit._official_52w_patient("KRT", ["RR"], sleep=slept.append) is None and slept == [3, 8, 15]
    finally:
        nse_quote.fetch_one, rit._official_from_nse_quote, rit._get_nse_52w = saved


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
