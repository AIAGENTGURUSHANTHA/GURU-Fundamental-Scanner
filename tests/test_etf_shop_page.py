"""GURU ETF SHOP page + holdings.  Run: python tests/test_etf_shop_page.py

Drives the real app (AppTest, throw-away database) with the data source stubbed, so it checks the page, not NSE.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_bullish_candle_page as B
import test_etf_shop as T
from test_bullish_candle_page import _env, _run, PHONE
from src.data import etf_shop as E

SECTION, PREFIX = "etf_shop", "etf_shop"


def _stub():
    from src.scrapers.etf_shop_fetcher import ETFShopFetcher as F
    sheet = {r["symbol"]: r for r in T._sheet()}

    def fetch_many(self, symbols, ref_date=None, use_yahoo=True, enrich=True, price_provider=None, market_open=False):
        syms = list(dict.fromkeys(str(s).strip().upper().replace("NSE:", "") for s in symbols if s))
        F.scans.append(syms)
        rows = []
        for i, sym in enumerate(syms, 1):
            base = F.build_etf_record(i, sym, None, ref_date, "", None)
            if sym in sheet:
                r = sheet[sym]
                base.update(error=None, cmp=r["cmp"], dma20=r["dma20"], dma124=r["dma124"], week52_high=r["week52_high"],
                            week52_high_date=r["week52_high_date"], week52_low=r["week52_low"], week52_low_date=r["week52_low_date"],
                            ref_date="2026-12-11", prev_close=r["cmp"] - 1, data_source="NSE MCP", price_source="NSE Close",
                            w52_source="NSE quote API", underlying=r["underlying"])
            rows.append(base)
        return rows
    real = F.fetch_many
    F.scans = []
    F.fetch_many = fetch_many
    return F, real


def _tables(at):
    return [d.value for d in at.dataframe if "% Change 20 DMA Vs CMP" in d.value.columns]


SHEET_COLUMNS = ["#", "ETF NSE Code", "Underlying Asset", "CMP", "20 DMA", "CMP-20 DMA", "% Change 20 DMA Vs CMP", "52 WEEK HIGH",
                 "52 WEEK HIGH DATE", "52 WEEK LOW", "52 WEEK LOW DATE", "Zone", "124 DMA", "SRTV", "124 DMA Sessions", "CMP - 52 WEEK LOW",
                 "% Change 52 Week Low Vs CMP", "GTT Amt (₹)", "Units", "Trading Day", "Source"]


def test_the_page_is_under_current_strategies_and_loads_the_sheets_etfs_on_the_first_visit():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
    finally:
        F.fetch_many = real
    assert at.button(key="nav_es").label == "🛍️ GURU ETF SHOP"
    assert {"nav_nd", "nav_kh", "nav_etf_strat", "nav_rdb", "nav_bc", "nav_ha"} <= {b.key for b in at.button}
    assert F.scans == [E.DEFAULT_SYMBOLS]                                                       # nothing saved: the 30 ETFs load by themselves
    labels = [t.label for t in at.tabs]
    assert "🛍️ GURU ETF SHOP" in labels and "📂 GURU ETF SHOP Holdings" in labels
    assert "📋 All ETFs (30)" in labels and any(l.startswith("🟢 Green zone") for l in labels) and any(l.startswith("🔴 Red zone") for l in labels)
    assert any("Today Buy" in m.value for m in at.markdown)


def test_the_table_has_the_sheets_columns_and_the_today_buy_lists_show_the_sheets_etfs():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
    finally:
        F.fetch_many = real
    full = _tables(at)[0]
    assert list(full.columns) == SHEET_COLUMNS and len(full) == 30
    g = full.set_index("ETF NSE Code")
    assert g.loc["NSE:SILVERBEES", "% Change 20 DMA Vs CMP"] == -3.87 and g.loc["NSE:SILVERBEES", "SRTV"] == 0.7194
    assert g.loc["NSE:SILVERBEES", "Zone"] == "Stock in green zone" and g.loc["NSE:NIFTYBEES", "Zone"] == "Stock in red zone"
    assert g.loc["NSE:NIFTYBEES", "CMP - 52 WEEK LOW"] == 44.25 and g.loc["NSE:NIFTYBEES", "% Change 52 Week Low Vs CMP"] == 17.58
    assert g.loc["NSE:NIFTYBEES", "Underlying Asset"] == "Nippon India ETF Nifty 50 BeES" and g.loc["NSE:NIFTYBEES", "Trading Day"] == "2026-12-11"
    cards = " ".join(m.value for m in at.markdown if "Today Buy" in m.value)
    for code in ("NSE:SILVERBEES", "NSE:METALIETF", "NSE:MAHKTECH", "NSE:MON100", "NSE:MONQ50", "NSE:GOLDBEES", "NSE:CPSEETF", "NSE:INFRAIETF"):
        assert code in cards, code
    assert "0.7194" in cards and "Stock in green zone" in cards and "Stock in red zone" in cards and "-3.87" in cards and "4.64" in cards
    # every Today Buy table has a Current Price column right after the ETF Code, holding that ETF's CMP
    import re
    for html in (m.value for m in at.markdown if "Today Buy" in m.value and "<table" in m.value):
        heads = re.findall(r"<th[^>]*>(.*?)</th>", html)
        assert heads[heads.index("ETF Code") + 1] == "Current Price", heads
    tables = [m.value for m in at.markdown if "Today Buy" in m.value and "<table" in m.value]
    assert len(tables) == 3                                                                          # one table per list, stacked
    for html in tables:                                                                              # every list shows the Zone
        heads = re.findall(r"<th[^>]*>(.*?)</th>", html)
        assert heads == ["Rank", heads[1], "ETF Code", "Current Price", "Zone", "Units"], heads
    row1 = re.findall(r"<td[^>]*>(.*?)</td>", tables[0].split("</tr>")[1])                          # first ETF of the first table
    assert row1[:5] == ["#1", "-3.87", "NSE:SILVERBEES", "144.66", "Stock in green zone"], row1
    row_srtv = re.findall(r"<td[^>]*>(.*?)</td>", tables[1].split("</tr>")[1])
    assert row_srtv[:5] == ["#1", "0.7194", "NSE:SILVERBEES", "144.66", "Stock in green zone"], row_srtv
    row_low = re.findall(r"<td[^>]*>(.*?)</td>", tables[2].split("</tr>")[1])
    assert row_low[:3] == ["#1", "4.64", "NSE:GOLDBEES"] and "zone" in row_low[4], row_low
    assert "#2e6b3d" in tables[2] and "#e4002b" not in "".join(tables) and "#2fe025" not in "".join(tables)   # soft colours, no neon
    # the Today Buy lists come out in the sheet's order
    assert cards.index("NSE:SILVERBEES") < cards.index("NSE:METALIETF") < cards.index("NSE:MAHKTECH")
    green = [d for d in _tables(at)][1]
    assert set(green["Zone"]) == {"Stock in green zone"} and len(green) == 10


def test_the_calculator_gives_gtt_amount_and_units_and_a_saved_plan():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
        assert at.number_input(key=f"{PREFIX}_invest_input").value == 30000.0
        at.number_input(key=f"{PREFIX}_invest_input").set_value(60000.0).run()
        at.button(key=f"{PREFIX}_plan_save").click()
        at = _run(None, at=at)
    finally:
        F.fetch_many = real
    assert db.get_user_plan(PHONE, f"{PREFIX}_plan")["data"] == {"amount": 60000.0}
    assert at.button(key=f"{PREFIX}_plan_delete").label == "🗑 Delete plan"
    assert any("₹6,000.00" in m.value for m in at.markdown)
    g = _tables(at)[0].set_index("ETF NSE Code")
    assert g.loc["NSE:NIFTYBEES", "GTT Amt (₹)"] == 6000.0 and g.loc["NSE:NIFTYBEES", "Units"] == 21         # ceil(6000 / 295.95)


def test_an_uploaded_file_replaces_the_list_scans_once_and_save_restores_it_next_time():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
        assert len(F.scans) == 1
        at.file_uploader(key=f"{PREFIX}_file_uploader").upload("mine.csv", b"symbol\nNSE:GOLDBEES\nSILVERBEES\n", "text/csv")
        at = _run(None, at=at)
        assert F.scans[-1] == ["GOLDBEES", "SILVERBEES"] and at.session_state[f"{PREFIX}_active_scan_name"] == "mine.csv"
        n = len(F.scans)
        at = _run(None, at=at)
        assert len(F.scans) == n                                                                  # a rerun (row click) does not re-scan
        assert "📋 All ETFs (2)" in [t.label for t in at.tabs]
        at.button(key=f"{PREFIX}_save_btn").click()
        _run(None, at=at)
        back = _run(user, section=SECTION)                                                        # new session: auto-restore, no default scan
        assert "📋 All ETFs (2)" in [t.label for t in back.tabs] and len(F.scans) == n
        assert any("My GURU ETF SHOP Scans" in e.label or "My GURU ETF SHOP" in e.label for e in back.expander)
    finally:
        F.fetch_many = real
        db.delete_scan_sessions_by_type(PHONE, SECTION)


def test_clear_keeps_the_page_empty_and_a_saved_scan_with_blanks_is_completed_once():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
        at.button(key=f"{PREFIX}_clear_btn").click()
        at = _run(None, at=at)
        n = len(F.scans)
        at = _run(None, at=at)
        assert len(F.scans) == n and "📋 All ETFs (0)" in [t.label for t in at.tabs]             # Clear is respected
        blank = [F.build_etf_record(1, "GOLDBEES", None, None, "", None) | {"error": None, "cmp": 104.0, "ref_date": "2026-12-11"}]
        db.save_scan_session(PHONE, "old", blank, scan_type=SECTION)                              # saved while NSE was erroring
        F.scans.clear()
        back = _run(user, section=SECTION)
        assert F.scans == [["GOLDBEES"]]                                                          # completed on login, once
        assert back.session_state[f"{PREFIX}_data"][0]["dma124"] is not None
    finally:
        F.fetch_many = real
        db.delete_scan_sessions_by_type(PHONE, SECTION)


def test_a_young_etf_shows_its_srtv_and_the_page_says_how_many_sessions_it_is_based_on():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    young_rows = None
    from src.scrapers.etf_shop_fetcher import ETFShopFetcher as _F
    inner = _F.fetch_many

    def with_young(self, symbols, ref_date=None, **k):
        rows = inner(self, symbols, ref_date)
        for r in rows:
            if r["symbol"] == "GOLDBEES":
                r.update(dma124=100.0, dma124_sessions=88)
        return rows
    _F.fetch_many = with_young
    try:
        at = _run(user, section=SECTION)
    finally:
        _F.fetch_many = real
    g = _tables(at)[0].set_index("ETF NSE Code")
    assert g.loc["NSE:GOLDBEES", "SRTV"] == round(104.51 / 100.0, 4) and g.loc["NSE:GOLDBEES", "124 DMA Sessions"] == 88
    assert g.loc["NSE:NIFTYBEES", "124 DMA Sessions"] == 124 or str(g.loc["NSE:NIFTYBEES", "124 DMA Sessions"]) in ("nan", "<NA>", "None")
    assert any("fewer than 124 trading sessions" in c.value and "GOLDBEES 88" in c.value for c in at.caption)


def test_holdings_book_exists_for_the_etf_shop():
    db, user = _env()
    db.delete_scan_sessions_by_type(PHONE, SECTION)
    F, real = _stub()
    try:
        at = _run(user, section=SECTION)
    finally:
        F.fetch_many = real
    assert any("Add New BUY" in e.label for e in at.expander)
    hid = db.add_holding(PHONE, "etf_shop_equity", {"symbol": "GOLDBEES", "company_name": "Gold", "buy_date": "2026-12-10",
                         "buy_price": 104.0, "buy_qty": 10, "notes": ""})
    try:
        assert len(db.get_holdings(PHONE, "etf_shop_equity")) == 1
        assert db.get_holdings(PHONE, "etf_20dma_equity") == []                                  # its own book
    finally:
        db.delete_holding(hid, PHONE)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
