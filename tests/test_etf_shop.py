"""GURU ETF SHOP: the sheet's calculations, the Today Buy lists, and that they agree with the other ETF tabs.
Run: python tests/test_etf_shop.py

tests/etf_shop_sheet.tsv is the user's own sheet (30 ETFs: CMP, 20 DMA, 52-week high/low and dates, 124 DMA).
"""
import os
import sys
from datetime import date

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.data import etf_shop as E
from src.scrapers.etf_shop_fetcher import ETFShopFetcher


def _iso(s):
    mo, da, y = s.split("/")
    return f"{int(y):04d}-{int(mo):02d}-{int(da):02d}"


def _sheet():
    rows = []
    for line in open(os.path.join(ROOT, "tests", "etf_shop_sheet.tsv"), encoding="utf-8"):
        c = line.rstrip("\n").split("\t")
        rows.append(dict(symbol=c[0].split(":")[1], underlying=c[1], cmp=float(c[2]), dma20=float(c[3]),
                         week52_high=float(c[4]), week52_high_date=_iso(c[5]), week52_low=float(c[6]),
                         week52_low_date=_iso(c[7]), dma124=float(c[8])))
    return rows


def test_the_default_list_is_the_sheets_thirty_etfs_in_order():
    assert len(E.DEFAULT_ETFS) == 30 and E.DEFAULT_SYMBOLS == [r["symbol"] for r in _sheet()]
    assert E.UNDERLYING["MON100"] == "Motilal Oswal NASDAQ 100 ETF" and len(set(E.DEFAULT_SYMBOLS)) == 30


def test_the_calculated_columns_match_the_sheet_row_by_row():
    by = {r["symbol"]: {**r, **E.derive(r)} for r in _sheet()}
    n = by["NIFTYBEES"]                                         # 295.95 / 292.8415 ...
    assert n["cmp_minus_dma20"] == 3.11 and n["pct_vs_dma20"] == 1.06 and n["gtt_output"] == "Stock in red zone"
    assert round(n["srtv"], 2) == 1.08 and n["cmp_minus_low"] == 44.25 and n["pct_vs_low"] == 17.58
    s = by["SILVERBEES"]
    assert s["pct_vs_dma20"] == -3.87 and s["srtv"] == 0.7194 and s["gtt_output"] == "Stock in green zone"
    assert s["cmp_minus_low"] == 7.06 and s["pct_vs_low"] == 5.13
    assert by["MAHKTECH"]["gtt_output"] == "Stock in green zone" and by["INFRAIETF"]["gtt_output"] == "Stock in red zone"
    # the sheet's GTT OUTPUT column, all thirty
    green = {"ITBEES", "CONSUMBEES", "CPSEETF", "GOLDBEES", "SILVERBEES", "MAHKTECH", "OILIETF", "TNIDETF", "FMCGIETF", "ESG"}
    assert {k for k, v in by.items() if v["gtt_output"] == E.GREEN_ZONE} == green


def test_the_three_today_buy_lists_are_exactly_the_sheets():
    L = E.top_lists(E.with_derived(_sheet()))
    assert [(r["symbol"], r["pct_vs_dma20"]) for r in L["by_dma20"]] == [
        ("SILVERBEES", -3.87), ("METALIETF", -2.68), ("MAHKTECH", -2.09), ("MON100", -1.71), ("MONQ50", -1.06)]
    assert [(r["symbol"], r["srtv"], r["gtt_output"]) for r in L["by_srtv"]] == [
        ("SILVERBEES", 0.7194, E.GREEN_ZONE), ("GOLDBEES", 0.8821, E.GREEN_ZONE), ("MAHKTECH", 0.9173, E.GREEN_ZONE),
        ("MON100", 0.9249, E.RED_ZONE), ("METALIETF", 0.9302, E.RED_ZONE)]
    assert [(r["symbol"], r["pct_vs_low"]) for r in L["by_low52"]] == [
        ("GOLDBEES", 4.64), ("SILVERBEES", 5.13), ("MAHKTECH", 6.01), ("CPSEETF", 9.1), ("INFRAIETF", 11.78)]


def test_rows_with_errors_or_missing_numbers_never_enter_a_list():
    rows = _sheet()[:5]
    rows.append(dict(symbol="BAD", error="No data", cmp=1.0, dma20=100.0, dma124=100.0))
    rows.append(dict(symbol="NEW", cmp=50.0, dma20=50.0, dma124=None, week52_low=None))           # a young ETF: no 124 DMA
    got = E.top_lists(E.with_derived(rows))
    assert "BAD" not in {r["symbol"] for v in got.values() for r in v}
    assert "NEW" in {r["symbol"] for r in got["by_dma20"]} and "NEW" not in {r["symbol"] for r in got["by_srtv"]}


def test_20_dma_and_124_dma_are_the_same_numbers_as_the_other_etf_tabs():
    """The 20DMA ETF tab (DailyDukaanFetcher._calc) and ETF magic SIP (calculate_dma124 / calculate_srtv) must agree."""
    from src.data.etf_magic_sip import calculate_dma124, calculate_srtv
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    idx = pd.bdate_range("2026-04-01", periods=200)
    closes = pd.Series([100 + (i % 17) * 0.37 + i * 0.11 for i in range(200)], index=idx)
    ref = idx[-1].date()
    dd = DailyDukaanFetcher._calc("X", "X Ltd", pd.DataFrame({"Close": closes}), ref)
    rec = ETFShopFetcher.build_etf_record(1, "X", pd.DataFrame({"Open": closes, "High": closes + 1, "Low": closes - 1, "Close": closes}),
                                          ref, "NSE MCP", None)
    assert rec["dma20"] == dd.dma20 and rec["cmp"] == dd.current_price
    d = E.derive(rec)
    assert d["pct_vs_dma20"] == dd.pct_vs_dma20 and d["cmp_minus_dma20"] == dd.price_vs_dma20
    assert rec["dma124"] == calculate_dma124(closes)
    assert round(d["srtv"], 2) == calculate_srtv(rec["cmp"], rec["dma124"])                     # SRTV: same, kept to 4 dp here
    assert E.mean_of_last(closes[:100], 124) is None and calculate_dma124(closes[:100]) is None   # < 124 closes: no 124 DMA anywhere


def test_the_record_uses_nses_52_week_figures_and_falls_back_to_the_history_window():
    idx = pd.bdate_range("2025-11-03", periods=280)
    closes = pd.Series([100 + (i % 23) * 0.5 for i in range(280)], index=idx)
    df = pd.DataFrame({"Open": closes, "High": closes + 2, "Low": closes - 2, "Close": closes})
    ref = idx[-1].date()
    off = {"week52_high": 130.0, "week52_high_date": "2026-05-01", "week52_low": 90.0, "week52_low_date": "2026-03-02",
           "trade_date": str(ref), "company_name": "Some ETF Ltd"}
    a = ETFShopFetcher.build_etf_record(1, "ABC", df, ref, "NSE MCP", off)
    assert (a["week52_high"], a["week52_low"], a["w52_source"], a["underlying"]) == (130.0, 90.0, "NSE quote API", "Some ETF Ltd")
    stale = {**off, "trade_date": "2020-01-01"}                                                   # NSE's figures are for another session
    b = ETFShopFetcher.build_etf_record(1, "ABC", df, ref, "NSE MCP", stale)
    assert b["w52_source"] == "NSE history" and b["week52_high"] == float(df["High"][df.index >= pd.Timestamp(ref.replace(year=ref.year - 1))].max())
    c = ETFShopFetcher.build_etf_record(1, "ABC", df, ref, "NSE MCP", None)
    assert c["week52_low"] == b["week52_low"] and c["week52_low_date"] == b["week52_low_date"]
    assert ETFShopFetcher.build_etf_record(2, "GOLDBEES", df, ref, "NSE MCP", None)["underlying"] == "Nippon India ETF Gold BeES"
    young = ETFShopFetcher.build_etf_record(3, "NEW", df.tail(60), ref, "NSE MCP", None)          # 60 sessions: 20 DMA, and a 124 DMA over the 60 it has
    assert young["dma20"] is not None and young["error"] is None
    assert young["dma124_sessions"] == 60 and young["dma124"] == E.mean_up_to(df.tail(60)["Close"], 124)   # all 60 sessions, like the sheet
    few = ETFShopFetcher.build_etf_record(4, "TINY", df.tail(10), ref, "NSE MCP", None)
    assert few["error"] and ETFShopFetcher.build_etf_record(5, "NONE", None, ref, "", None)["error"]


def test_live_prices_replace_the_cmp_but_never_make_it_older_and_leave_the_dmas_alone():
    rows = [dict(symbol="AAA", cmp=100.0, dma20=98.0, ref_date="2026-12-10", error=None),
            dict(symbol="BBB", cmp=50.0, dma20=49.0, ref_date="2026-12-11", error=None),
            dict(symbol="CCC", cmp=None, ref_date="", error="No data")]
    prices = {"AAA": dict(price=101.5, time="11-Dec-2026 15:30:00", prev_close=100.0),
              "BBB": dict(price=40.0, time="10-Dec-2026 15:30:00", prev_close=39.0),               # older than the history: ignored
              "CCC": dict(price=1.0, time="11-Dec-2026 15:30:00")}
    ETFShopFetcher.apply_live_prices(rows, prices, market_open=False)
    a, b, c = rows
    assert (a["cmp"], a["ref_date"], a["prev_close"], a["price_source"], a["dma20"]) == (101.5, "2026-12-11", 100.0, "NSE Close", 98.0)
    assert b["cmp"] == 50.0 and "price_source" not in b and c["cmp"] is None
    ETFShopFetcher.apply_live_prices([a], {"AAA": dict(price=102.0, time="11-Dec-2026 11:05:00")}, market_open=True)
    assert a["cmp"] == 102.0 and a["price_source"] == "NSE Live"


def test_units_use_the_nifty50_formula_ceil_of_gtt_over_price():
    assert E.units_for(3000.0, 295.95) == 11 and E.units_for(3000.0, 150.0) == 20 and E.units_for(0, 100) is None
    assert E.units_for(3000.0, None) is None


def test_the_official_quote_runs_in_parallel_and_yahoo_is_only_for_what_the_mcp_lacks():
    import time
    from src.data import nse_mcp, nse_quote
    idx = pd.bdate_range("2025-11-03", periods=280)
    c = pd.Series([100 + (i % 23) * 0.5 for i in range(280)], index=idx)
    good = pd.DataFrame({"Open": c, "High": c + 1, "Low": c - 1, "Close": c})
    ref = idx[-1].date()
    log, asked = [], {}
    saved = (nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, ETFShopFetcher._mcp_history, ETFShopFetcher._yahoo_history)

    def official(syms, **k):
        log.append(("official_start", time.time())); time.sleep(0.3); log.append(("official_end", time.time()))
        return {"AAA": {"week52_high": 120.0, "week52_high_date": "2026-05-01", "week52_low": 95.0, "week52_low_date": "2026-03-02",
                        "trade_date": str(ref), "company_name": "Aaa ETF"}}

    def history(self, syms, r, **k):
        log.append(("history_start", time.time())); time.sleep(0.1)
        return {"AAA": good}
    nse_mcp.mcp_eligible = lambda r: True
    nse_quote.fetch_official_52w = official
    ETFShopFetcher._mcp_history = history
    ETFShopFetcher._yahoo_history = staticmethod(lambda syms, r: asked.setdefault("y", list(syms)) and {"BBB": good})
    try:
        rows = ETFShopFetcher().fetch_many(["aaa", "NSE:bbb", "ZZZ"], ref_date=ref)
    finally:
        (nse_mcp.mcp_eligible, nse_quote.fetch_official_52w, ETFShopFetcher._mcp_history, ETFShopFetcher._yahoo_history) = saved
    t = dict(log)
    assert t["history_start"] < t["official_end"]                                                  # not waiting for the quote API
    assert [r["symbol"] for r in rows] == ["AAA", "BBB", "ZZZ"] and asked["y"] == ["BBB", "ZZZ"]
    assert [r["data_source"] for r in rows] == ["NSE MCP", "Yahoo Finance", ""] and rows[2]["error"]
    assert rows[0]["w52_source"] == "NSE quote API" and rows[0]["underlying"] == "Aaa ETF"
    assert rows[1]["w52_source"] == "Yahoo Finance history" and rows[1]["week52_high"] is not None


def test_the_nightly_job_rescans_the_saved_list_or_the_sheets_list_when_nothing_is_saved():
    import json
    import scripts.midnight_refresh as mr

    class Log:
        def info(self, m): pass
        warning = info

    class FakeDB:
        def __init__(self, sessions): self.sessions, self.saved = sessions, []
        def get_scan_sessions(self, phone, limit=1, scan_type=""): return self.sessions
        def save_scan_session(self, phone, name, rows, scan_type=""): self.saved.append((phone, name, rows, scan_type))

    seen = {}
    saved = ETFShopFetcher.fetch_many
    ETFShopFetcher.fetch_many = lambda self, syms, ref_date=None, **k: (seen.update(syms=list(syms)) or
                                                                         [{"symbol": s, "error": None, "ref_date": "2026-12-11"} for s in syms])
    try:
        db = FakeDB([{"scan_name": "Mine", "results_json": json.dumps([{"symbol": "GOLDBEES"}, {"symbol": "ESG"}])}])
        mr._refresh_etf_shop(db, "9000000001", Log())
        assert seen["syms"] == ["GOLDBEES", "ESG"] and db.saved[0][1:2] == ("Mine",) and db.saved[0][3] == "etf_shop"
        empty = FakeDB([])
        mr._refresh_etf_shop(empty, "9000000001", Log())
        assert seen["syms"] == E.DEFAULT_SYMBOLS and empty.saved[0][1] == "GURU ETF SHOP" and len(empty.saved[0][2]) == 30
    finally:
        ETFShopFetcher.fetch_many = saved


def test_the_nightly_check_flags_a_tab_that_drifted_from_etf_shop():
    from scripts.verify_freshness import sync_mismatches
    shop = [dict(symbol="GOLDBEES", ref_date="2026-12-11", dma20=104.84, dma124=118.48), dict(symbol="ESG", ref_date="2026-12-11", dma20=43.4),
            dict(symbol="MON100", ref_date="2026-12-10", dma20=1.0), dict(symbol="BAD", error="x", ref_date="2026-12-11", dma20=1.0)]
    other = [dict(symbol="GOLDBEES", ref_date="2026-12-11", dma20=104.84), dict(symbol="ESG", ref_date="2026-12-11", dma20=45.0),
             dict(symbol="MON100", ref_date="2026-12-11", dma20=999.0)]
    assert sync_mismatches(shop, other, "dma20", "dma20") == ["ESG (43.4 vs 45.0)"]              # other session / error rows are skipped


def test_the_shared_table_helpers_understand_the_etf_nse_code_column():
    from src.ui import stock_links, table_pinning
    assert stock_links.clean_symbol("NSE:NIFTYBEES") == "NIFTYBEES" and stock_links.clean_symbol("🟢 SBIN") == "SBIN"
    df = pd.DataFrame({"#": [1], "ETF NSE Code": ["NSE:GOLDBEES"], "Underlying Asset": ["Gold"], "CMP": [104.5]})
    assert stock_links.symbol_column(df, {}) == "ETF NSE Code"
    assert table_pinning._pin_count(list(df.columns)) == 4                                        # # + code + asset + CMP stay in view


def test_a_young_etf_gets_the_average_of_all_its_sessions_like_the_sheets_query_limit_124():
    """=AVERAGE(QUERY(SORT(GOOGLEFINANCE(...)),"select Col2 limit 124")) averages whatever rows exist, up to 124."""
    young = [100.0 + i for i in range(88)]                         # INSUREIETF: 88 sessions
    assert E.mean_of_last(young, 124) is None                       # the strict version (ETF magic SIP) has no value yet
    assert E.mean_up_to(young, 124) == round(sum(young) / 88, 2)
    full = [100.0 + (i % 9) for i in range(200)]
    assert E.mean_up_to(full, 124) == E.mean_of_last(full, 124)     # with 124+ sessions both are the same number
    assert E.mean_up_to([1.0] * 10, 124) is None                    # below 20 sessions: nothing meaningful
    idx = pd.bdate_range("2026-08-03", periods=88)
    df = pd.DataFrame({"Open": young, "High": [x + 1 for x in young], "Low": [x - 1 for x in young], "Close": young}, index=idx)
    r = ETFShopFetcher.build_etf_record(1, "INSUREIETF", df, idx[-1].date(), "NSE MCP", None)
    assert r["dma124"] == round(sum(young) / 88, 2) and r["dma124_sessions"] == 88
    assert E.derive(r)["srtv"] == round(r["cmp"] / r["dma124"], 4)
    # no official 52-week figures: a young ETF's whole listing history (complete NSE data) is its 52-week range
    assert r["week52_low"] == 99.0 and r["week52_high"] == 188.0 and r["w52_source"] == "NSE history"


def test_when_the_mcp_is_down_an_etf_yahoo_only_half_knows_gets_its_history_from_nses_website():
    """NIF100BEES / NIFTYIETF: Yahoo has 28 sessions, NSE has a year. The 124 DMA / SRTV / 52-week range were blank."""
    from src.data import nse_mcp
    idx_short = pd.bdate_range("2026-11-02", periods=28)
    idx_full = pd.bdate_range(end=idx_short[-1], periods=271)
    short = pd.DataFrame({"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5}, index=idx_short)
    full = pd.DataFrame({"Open": 280.0, "High": 285.0, "Low": 275.0, "Close": 280.0}, index=idx_full)
    ref = idx_short[-1].date()
    saved = (nse_mcp.mcp_eligible, ETFShopFetcher._mcp_history, ETFShopFetcher._yahoo_history, ETFShopFetcher._nse_website_history,
             ETFShopFetcher._start_official)
    asked = {}
    nse_mcp.mcp_eligible = lambda r: False
    ETFShopFetcher._start_official = staticmethod(lambda syms, r: None)
    ETFShopFetcher._mcp_history = lambda self, syms, r, **k: {"MCPOK": full}                    # MCP answers for one ETF only
    ETFShopFetcher._yahoo_history = staticmethod(lambda syms, r: {s: short for s in syms})
    ETFShopFetcher._nse_website_history = classmethod(lambda cls, syms, r, **k: asked.setdefault("syms", list(syms)) and {s: full for s in syms})
    try:
        rows = ETFShopFetcher().fetch_many(["MCPOK", "NIF100BEES"], ref_date=ref)
    finally:
        (nse_mcp.mcp_eligible, ETFShopFetcher._mcp_history, ETFShopFetcher._yahoo_history, ETFShopFetcher._nse_website_history,
         ETFShopFetcher._start_official) = saved
    by = {r["symbol"]: r for r in rows}
    assert asked["syms"] == ["NIF100BEES"]                                                       # not for the ETF the MCP answered
    assert by["NIF100BEES"]["data_source"] == "NSE India" and by["NIF100BEES"]["dma124"] == 280.0 and by["NIF100BEES"]["bars"] == 271
    assert by["MCPOK"]["data_source"] == "NSE MCP"


def test_nses_website_history_is_one_row_per_session_and_split_repaired():
    import types
    import sys as _sys
    raw = pd.DataFrame({"CH_TIMESTAMP": ["2026-06-03", "2026-06-04", "2026-06-04", "2026-06-05", "2026-07-17", "2026-07-20", "2026-07-21", "2026-07-22"],
                        "CH_OPENING_PRICE": [830, 831, 831, 832, 84, 85, 84, 85], "CH_TRADE_HIGH_PRICE": [835, 836, 836, 837, 86, 86, 85, 86],
                        "CH_TRADE_LOW_PRICE": [828, 829, 829, 830, 83, 84, 83, 84], "CH_CLOSING_PRICE": [830, 831, 831, 832, 84, 85, 84, 85],
                        "CH_TOT_TRADED_QTY": [1] * 8})
    fake = types.ModuleType("nsepython")
    fake.equity_history = lambda sym, series, a, b: raw
    saved = _sys.modules.get("nsepython")
    _sys.modules["nsepython"] = fake
    try:
        df = ETFShopFetcher._nse_one("PSUBANK", date(2026, 7, 22))
    finally:
        if saved is not None:
            _sys.modules["nsepython"] = saved
        else:
            del _sys.modules["nsepython"]
    assert len(df) == 7 and df.index.is_unique                                                   # the repeated 4-Jun row is gone
    assert df["Close"].max() < 100 and list(df.columns)[:4] == ["Open", "High", "Low", "Close"]   # the 10:1 split is removed


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
