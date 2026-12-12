"""Top 5 suggestions on every current strategy.  Run: python tests/test_top_picks.py

Guru Magic BOX / Peace Of Mind / REIT & InvIT: the Top 5 are the first 5 rows of the Screener Results table right
below (most recent 52-week low first) - never a separate ranking. ETF pages: the 5 furthest below their 20 DMA.

GURU ETF Strategy + GURU Reverse BOX : the 5 ETFs furthest below their 20 DMA          (was 3)
GURU Magic BOX (NIFTY50, NIFTYNEXT50, REIT & InvIT) and GURU Peace Of Mind (+ Gold and Silver):
                                        the 5 instruments closest to their 52-week low  (new)
"""
import ast
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _lift(*names):
    """Pure helpers out of app.py (importing it would start Streamlit)."""
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    body = [n for n in ast.parse(src).body
            if (isinstance(n, ast.FunctionDef) and n.name in names)
            or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) in names)]
    ns = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), "app_picks", "exec"), ns)
    return ns


def test_top_picks_are_the_first_rows_of_the_results_table_in_the_tables_own_order():
    import pandas as pd
    ns = _lift("_picks_from_results_table", "_fmt_pick_date")
    ns["pd"] = pd
    from datetime import datetime
    ns["datetime"] = datetime
    df = pd.DataFrame({
        "Symbol": ["A", "B", "NOLOW", "C", "D", "E", "F", "G"],
        "Company": ["a", "b", "x", "c", "d", "e", "f", "g"],
        "Current Price (₹)": [110.0, 101.0, 50.0, 150.0, 100.5, 103.0, 120.0, 130.0],
        "Prev Close (₹)": [109.0, 100.0, None, 149.0, 100.0, 102.0, 119.0, 129.0],
        "52W Low (₹)": [100.0, 100.0, None, 100.0, 100.0, 100.0, 100.0, 100.0],
        "52W Low Date": pd.to_datetime(["2026-12-11", "2026-12-09", None, "2026-12-08", "2026-11-30", "2026-11-20",
                                        "2026-11-10", "2026-10-01"]),
        "% from 52W Low": [10.0, 1.0, None, 50.0, 0.5, 3.0, 20.0, 30.0],
    })
    picks = ns["_picks_from_results_table"](df)
    # exactly the table's order (the row without a low is skipped) - NOT re-ranked by the % column
    assert [p["symbol"] for p in picks] == ["A", "B", "C", "D", "E"]
    assert [p["metric"] for p in picks] == [10.0, 1.0, 50.0, 0.5, 3.0]
    assert picks[0]["extra"]["52W Low Date"] == "11-Dec-2026" and "52W Low ₹100.00 on 11-Dec-2026" in picks[0]["detail"]
    assert len(ns["_picks_from_results_table"](df, n=2)) == 2 and ns["_picks_from_results_table"](df.iloc[0:0]) == []


def test_pick_dates_are_formatted_and_blanks_stay_blank():
    import pandas as pd
    from datetime import datetime
    ns = _lift("_fmt_pick_date")
    ns["pd"], ns["datetime"] = pd, datetime
    f = ns["_fmt_pick_date"]
    assert f("2026-12-11") == "11-Dec-2026" and f(pd.Timestamp("2026-03-27")) == "27-Mar-2026"
    assert f(None) == "" and f("—") == "" and f(pd.NaT) == "" and f("") == ""


def _app_env():
    from config import Config
    Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    import scripts.midnight_refresh as mr
    mr.refresh_due = lambda *a, **k: False
    mr.run_refresh = lambda *a, **k: None
    import src.data.last_session as ls
    ls.set_network(False)
    from src.database.db_manager import db
    from datetime import datetime, timedelta, timezone      # close the app's own "10 PM nightly refresh" gate so these
    db.set_system_setting("last_scheduled_refresh_date",    # tests behave the same at any hour of the day
                          datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d"))
    if not db.get_user("9000000044"):                       # the database object is shared by every test in this run
        db.add_user("9000000044", is_active=True, is_admin=False, added_by="test")
    return db, db.get_user("9000000044")


def _run(user, section):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(os.path.join(ROOT, "app.py"), default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["user"] = user
    at.session_state["section"] = section
    at.run()
    assert not at.exception, (section, [str(e.value) for e in at.exception])
    return at


def _top5_tables(at, metric_col):
    return [d.value for d in at.dataframe if "Rank" in d.value.columns and metric_col in d.value.columns]


def _low_date(i):
    """Distinct low dates in a shuffled order, so the table order (most recent low first) differs from the data order."""
    from datetime import date, timedelta
    return (date(2026, 12, 10) - timedelta(days=(i * 37) % 90)).isoformat()


def _darvas_rows(n=8):
    return [{"number": i + 1, "symbol": f"S{i}", "company_name": f"Stock {i}", "current_price": 100.0 + i * 7,
             "prev_close": 99.0 + i * 7, "pct_change": 1.0, "week52_low": 100.0 - i, "week52_low_date": _low_date(i),
             "week52_high": 300.0, "week52_high_date": "2026-01-05", "zone": "🟢 Green", "ref_date": "2026-12-11",
             "prev_week_high": 120.0, "prev_week_high_date": "2026-12-07", "prev_week_high_rounded": 120, "error": None}
            for i in range(n)]


def _reit_rows(n=7):
    return [{"Symbol": f"R{i}", "Company Name": f"Trust {i}", "Type": "REIT", "Current Price": 100.0 + i * 3,
             "Previous Close": 100.0 + i * 3, "% Change": 0.0, "52W Low": 90.0 - i, "52W Low Date": _low_date(i),
             "52W High": 130.0, "52W High Date": "2026-12-03", "Current Date": "2026-12-11", "Zone": "RED",
             "Prev Week High": 110.0, "Prev Wk High Date": "2026-12-07", "Source": "NSE MCP"} for i in range(n)]


def _etf_rows(n=9):
    from src.data.daily_dukaan_models import DailyDukaanData
    return [DailyDukaanData(symbol=f"ETF{i}", company_name=f"Fund {i}", ref_date="2026-12-11", current_price=100.0 + i,
                            prev_close=100.0, dma20=110.0 + i, price_vs_dma20=-10.0 - i * 0.1,
                            pct_vs_dma20=-9.0 + i * 0.5).model_dump() for i in range(n)]


def _results_tables(at):
    """The Screener Results tables (not the Top 5 ones): they have a 'Zone' column and the '#' column."""
    return [d.value for d in at.dataframe if "Zone" in d.value.columns and "52W Low Date" in d.value.columns]


def test_guru_magic_box_and_peace_of_mind_top_5_equal_the_first_five_rows_of_the_table_below():
    db, user = _app_env()
    phone = user["phone_number"]
    for st_, rows in (("darvas", _darvas_rows()), ("darvas_nn50", _darvas_rows(6)), ("reit", _reit_rows()),
                      ("khazana", _darvas_rows(7)), ("gold_silver", _darvas_rows(3))):
        db.save_scan_session(phone, "Seed", rows, scan_type=st_)
    for section, n_tops in (("nicolas_darvas", 3), ("khazana", 2)):                 # (NIFTY50, REIT, NIFTYNEXT50) / (Peace, Gold+Silver)
        at = _run(user, section)
        tops = _top5_tables(at, "% from 52W Low")
        results = _results_tables(at)
        stock_tables = [t for t in results if "Type" not in t.columns]               # Guru Magic style tables, in page order
        reit_all = next((t for t in results if "Type" in t.columns), None)           # the REIT table's "All" tab comes first
        if section == "nicolas_darvas":
            assert reit_all is not None
            expected = [stock_tables[0], reit_all, stock_tables[1]]                  # tab order: NIFTY50, REIT & InvIT, NIFTYNEXT50
        else:
            expected = stock_tables[:2]
        assert len(tops) == n_tops == len(expected), (section, len(tops), len(expected))
        for top, res in zip(tops, expected):
            want = list(res["Symbol"].head(len(top)))                                # the table's own first rows ...
            assert list(top["Symbol"]) == want, (section, list(top["Symbol"]), want)  # ... in the table's own order
            assert len(top) == min(5, len(res)) and list(top["Rank"]) == list(range(1, len(top) + 1))
            dates = list(pd_to_dt(res["52W Low Date"].head(len(top))))
            assert dates == sorted(dates, reverse=True)                              # most recent 52-week low first
            assert {"52W Low Date", "52W Low (₹)", "Symbol", "Company Name", "Current Price", "Prev Close",
                    "% Day Change"} <= set(top.columns)
    page = " ".join(m.value for m in at.markdown)
    assert "TOP PICK — Most Recent 52-Week Low" in page and "5️⃣" in page


def pd_to_dt(series):
    import pandas as pd
    return pd.to_datetime(series, errors="coerce")


def test_etf_strategy_and_reverse_box_pages_show_top_5_most_below_the_20_dma():
    db, user = _app_env()
    phone = user["phone_number"]
    db.save_scan_session(phone, "Seed", _etf_rows(), scan_type="etf_dma")
    db.save_scan_session(phone, "Seed", _etf_rows(), scan_type="reverse_db")
    for section in ("etf_strategy", "reverse_db"):
        at = _run(user, section)
        tables = _top5_tables(at, "% vs 20 DMA")
        assert len(tables) == 1, (section, len(tables))
        t = tables[0]
        assert len(t) == 5 and list(t["% vs 20 DMA"]) == sorted(t["% vs 20 DMA"])      # most below the DMA first
        assert list(t["Symbol"]) == ["ETF0", "ETF1", "ETF2", "ETF3", "ETF4"]
        page = " ".join(m.value for m in at.markdown)
        assert "MUST BUY — Best Value ETF Pick (Most Below 20 DMA)" in page and "5️⃣" in page      # 5 cards + the big card
        assert "Top 3" not in page


def _flatten(block):
    """Every element of the page in document order (tabs and expanders included)."""
    for i in sorted(block.children):
        node = block.children[i]
        yield node
        if hasattr(node, "children"):
            yield from _flatten(node)


def _top5_expanders(at):
    return [e for e in at.expander if "Top 5 Suggestions" in e.label]


def test_top_5_is_collapsed_by_default_on_every_page():
    db, user = _app_env()
    phone = user["phone_number"]
    for st_, rows in (("darvas", _darvas_rows()), ("darvas_nn50", _darvas_rows(6)), ("reit", _reit_rows()),
                      ("khazana", _darvas_rows(7)), ("gold_silver", _darvas_rows(3)),
                      ("etf_dma", _etf_rows()), ("reverse_db", _etf_rows())):
        db.save_scan_session(phone, "Seed", rows, scan_type=st_)
    # Magic BOX: NIFTY50 + NIFTYNEXT50 + REIT & InvIT; Peace Of Mind: its screener + Gold and Silver; one each for the ETF pages
    expected = {"nicolas_darvas": 3, "khazana": 2, "etf_strategy": 1, "reverse_db": 1}
    for section, count in expected.items():
        at = _run(user, section)
        exps = _top5_expanders(at)
        assert len(exps) == count, (section, [e.label for e in exps])
        assert all(e.proto.expanded is False for e in exps), section                  # collapsed
        for e in exps:                                                                # table + cards + top-pick card inside
            assert any(d.value is not None for d in e.dataframe) and "🥇" in " ".join(m.value for m in e.markdown)


def test_top_5_sits_between_the_investment_calculator_and_the_strategy_section():
    db, user = _app_env()
    phone = user["phone_number"]
    for st_, rows in (("darvas", _darvas_rows()), ("darvas_nn50", _darvas_rows(6)), ("reit", _reit_rows()),
                      ("khazana", _darvas_rows(7))):
        db.save_scan_session(phone, "Seed", rows, scan_type=st_)
    for section, strategies in (("nicolas_darvas", ("NIFTY50 GURU Magic BOX Strategy", "REIT & InvIT Tracker Results",
                                                     "NIFTYNEXT50 GURU Magic BOX Strategy")),
                                ("khazana", ("GURU Peace Of Mind Strategy",))):
        at = _run(user, section)
        seq = []
        for n in _flatten(at.main):
            kind = getattr(n, "type", "")
            if kind == "expander":
                seq.append(("top5" if "Top 5 Suggestions" in n.label else "exp", n.label))
            elif kind == "markdown" and "Investment Calculator" in str(n.value):
                seq.append(("calc", ""))
        labels = [k for k, _ in seq]
        # each Guru Magic box: calculator -> Top 5 -> strategy section, never the other way round
        for strat in strategies:
            i_strat = next(i for i, (k, l) in enumerate(seq) if k == "exp" and l.endswith(strat))
            assert labels[i_strat - 1] == "top5" and labels[i_strat - 2] == "calc", (section, strat, seq)


def test_spacing_css_cancels_streamlits_negative_markdown_margin():
    """Streamlit gives markdown blocks margin-bottom:-1rem. With the gap/paragraph margins shrunk, HTML cards then
    spilled 1rem past their box and the next element overlapped them (measured: -6.4px between two card rows)."""
    from src.ui.styles import get_theme_css
    for dark in (False, True):
        css = get_theme_css(dark)
        assert '[data-testid="stMarkdownContainer"] { margin-bottom: 0 !important; }' in css
        assert '> *:last-child { margin-bottom: 0 !important; }' in css
        gap = float(css.split('[data-testid="stVerticalBlock"]   { gap:')[1].split("rem")[0])
        assert gap >= 0.6                                    # a real gap between elements, never touching


def test_page_content_starts_below_streamlits_fixed_header():
    """Streamlit's header bar is 60px (3.75rem). The page banner started at 38px once the padding was cut to 1rem, so
    22px of it sat behind the header. Measured in headless Chrome: padding 3.1rem puts the banner 12px below the
    header on desktop, tablet and phone widths. Anything under 3rem would clip it again."""
    import re
    from src.ui.styles import get_theme_css
    for dark in (False, True):
        m = re.search(r'stMainBlockContainer"\] \{ padding-top: ([0-9.]+)rem', get_theme_css(dark))
        assert m and 3.0 <= float(m.group(1)) <= 6.0, (dark, m and m.group(1))


def test_compact_spacing_css_is_applied_in_both_themes():
    from src.ui.styles import get_theme_css
    for dark in (False, True):
        css = get_theme_css(dark)
        assert 'stMainBlockContainer"] [data-testid="stVerticalBlock"]' in css and "gap: 0.7rem" in css
        assert "hr { margin: 0.5rem 0" in css and "h2 { font-size: 1.4rem" in css
        assert css.count("<style>") == css.count("</style>")                         # well-formed
    assert get_theme_css(True) != get_theme_css(False)                               # the theme itself still differs


def test_etf_magic_sip_shows_five_cards_not_three():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "top3_sip_cards = ranked_srtv[:5]" in src and "medal      = _PICK_MEDALS[_rank - 1]" in src


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t(); print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
