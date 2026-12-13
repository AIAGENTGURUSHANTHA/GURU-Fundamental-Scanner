"""Splits NSE's corporate-action feed does not list (PSUBANK 10:1) and the 124 DMA.  Run: python tests/test_split_repair.py

The user's sheet: 124 DMA = AVERAGE of the latest 124 GOOGLEFINANCE closes (split-adjusted) = 86.13 for PSUBANK; the app showed 178.50.
"""
import os
import sys

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.data.price_adjust import detect_split_events, repair_unadjusted
from src.data.etf_magic_sip import calculate_dma124, calculate_srtv


def _psubank_like(n_before=130, n_after=70):
    """~10 months of closes: ~830 before a 10:1 split, ~85 after (the shape of PSUBANK's raw NSE history)."""
    idx = pd.bdate_range("2026-01-01", periods=n_before + n_after)
    close = [830.0 + (i % 11) for i in range(n_before)] + [84.0 + (i % 9) * 0.5 for i in range(n_after)]
    return pd.DataFrame({"Open": close, "High": [c * 1.01 for c in close], "Low": [c * 0.99 for c in close], "Close": close,
                         "Volume": 1.0}, index=idx)


def test_an_unlisted_ten_for_one_split_is_removed_and_the_124_dma_is_the_adjusted_average():
    raw = _psubank_like()
    assert calculate_dma124(raw["Close"]) > 170                                  # the bug: raw closes straddle the split (178.50)
    fixed, events = repair_unadjusted(raw)
    assert len(events) == 1 and events[0][1] == 0.1
    assert calculate_dma124(fixed["Close"]) < 100                                # the sheet's ~86
    assert fixed["Close"].iloc[0] == 83.0 and fixed["Close"].iloc[-1] == raw["Close"].iloc[-1]   # earlier prices scaled, recent untouched
    assert fixed["High"].iloc[0] == round(83.0 * 1.01, 10) or abs(fixed["High"].iloc[0] - 83.83) < 1e-9
    assert raw["Close"].iloc[0] == 830.0                                         # the input is never modified
    srtv = calculate_srtv(98.05, 86.13)
    assert srtv == 1.14                                                          # the sheet's SRTV for CMP 98.05 / 124 DMA 86.13


def test_nothing_is_adjusted_twice_and_ordinary_moves_are_left_alone():
    fixed, _ = repair_unadjusted(_psubank_like())
    again, events = repair_unadjusted(fixed)                                     # a series already on one basis: no jump left
    assert events == [] and again["Close"].equals(fixed["Close"])
    idx = pd.bdate_range("2026-01-01", periods=80)
    wiggly = pd.Series([100 + (i % 7) - (i % 5) * 2 + i * 0.2 for i in range(80)], index=idx)
    assert repair_unadjusted(pd.DataFrame({"Close": wiggly}))[1] == []
    # a real +/-20% (circuit-limit) day is not a split
    assert detect_split_events([100, 101, 99, 100, 80, 79, 81, 80]) == []
    assert detect_split_events([100, 101, 99, 100, 120, 121, 119, 120]) == []


def test_a_crash_that_keeps_falling_or_does_not_fit_a_split_ratio_is_not_adjusted():
    assert detect_split_events([100, 101, 99, 100, 55, 50, 45, 40]) == []        # keeps falling
    assert detect_split_events([100, 101, 99, 100, 63, 64, 62, 63]) == []        # 1.59x: no split ratio within 8%
    assert detect_split_events([100, 101, 99, 100, 55, 54, 56, 55]) == []        # 1.82x is 9% from 2:1: too far to call it a split


def test_common_split_ratios_and_a_consolidation_are_recognised_with_the_days_own_move_on_top():
    assert detect_split_events([200, 202, 201, 100 * 1.03, 104, 103, 105]) == [(3, 0.5)]               # 2:1, +3% that day
    assert detect_split_events([500, 505, 498, 100 * 0.98, 99, 101, 100]) == [(3, 0.2)]               # 5:1, -2%
    assert detect_split_events([10, 10.2, 10.1, 101, 102, 100, 103]) == [(3, 10.0)]                   # 1:10 consolidation: earlier x10
    fixed, ev = repair_unadjusted(pd.DataFrame({"Close": [10.0, 10.2, 10.1, 101.0, 102.0, 100.0, 103.0]},
                                               index=pd.bdate_range("2026-01-01", periods=7)))
    assert fixed["Close"].iloc[0] == 100.0 and ev[0][1] == 10.0


def test_every_mcp_frame_is_repaired_where_it_is_built():
    from src.data import nse_mcp
    rows = []
    for i, d in enumerate(pd.bdate_range("2026-05-01", periods=40)):
        px = 830.0 + i if i < 20 else 84.0 + (i % 5)
        rows.append({"date": str(d.date()), "open": px, "high": px * 1.01, "low": px * 0.99, "close": px, "volume": 1})
    df = nse_mcp.rows_to_ohlc(rows)
    assert df["Close"].max() < 100 and len(df) == 40                              # ... so the HA / ETF SHOP / candle scans see ~84 throughout


def test_etf_magic_sip_uses_the_shared_official_history_and_one_row_per_session():
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher as F
    idx = pd.bdate_range("2026-02-02", periods=140)
    closes = pd.Series([80.0 + (i % 13) for i in range(140)], index=idx)
    hist = pd.DataFrame({"Close": closes, "Open": closes, "High": closes + 1, "Low": closes - 1})
    ref = idx[-1].date()
    saved = F._fetch_nse_history
    F._fetch_nse_history = staticmethod(lambda s, r: (_ for _ in ()).throw(AssertionError("must not fall back to nsepython")))
    try:
        r = F().fetch("PSUBANK", ref, "", official_history=hist)
    finally:
        F._fetch_nse_history = saved
    assert r["error"] is None and r["history_source"] == "NSE MCP"
    assert r["dma124"] == calculate_dma124(closes) and r["history_close"] == round(float(closes.iloc[-1]), 2)
    # nsepython's chunk boundaries repeat dates: the 124-session window must count each session once
    dup = pd.concat([closes, closes.iloc[60:70]]).sort_index()
    assert dup.index.duplicated().sum() == 10
    assert calculate_dma124(dup[~dup.index.duplicated(keep="last")]) == calculate_dma124(closes)
    assert calculate_dma124(dup) != calculate_dma124(closes)                      # ... which is exactly what went wrong before


def test_the_daily_dukaan_20_dma_ignores_a_split_inside_its_window():
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    idx = pd.bdate_range("2026-11-02", periods=30)
    closes = pd.Series([830.0 + (i % 4) for i in range(12)] + [84.0 + (i % 4) * 0.5 for i in range(18)], index=idx)
    fixed = repair_unadjusted(pd.DataFrame({"Close": closes}), ("Close",))[0]
    d = DailyDukaanFetcher._calc("PSUBANK", "PSU Bank ETF", fixed, idx[-1].date())
    assert d.error is None and d.dma20 < 100 and abs(d.pct_vs_dma20) < 10          # not +300% against a 20-day average of ~300


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("PASS", t.__name__)
    print(f"{len(tests)} tests passed")
