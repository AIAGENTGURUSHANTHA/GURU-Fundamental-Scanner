"""GURU ETF SHOP: the user's ETF sheet (Google Sheets) as app logic.

One row per ETF with the sheet's columns, and the three "Today Buy" lists that tell the user which ETF to purchase today:

  ETF NSE Code · Underlying Asset · CMP · 20 DMA · CMP-20 DMA · % Change 20 DMA Vs CMP · 52 WEEK HIGH (+DATE) ·
  52 WEEK LOW (+DATE) · GTT OUTPUT (green / red zone) · 124 DMA · SRTV · CMP - 52 WEEK LOW · % Change 52 Week Low Vs CMP

The numbers are the SAME as on every other tab, so the tabs always agree:
  * 20 DMA   = mean of the last 20 daily closes, rounded to 2 dp (GURU ETF Strategy / 20DMA ETF: DailyDukaanFetcher._calc)
  * 124 DMA  = mean of the last 124 daily closes, rounded to 2 dp (ETF magic SIP: etf_magic_sip.calculate_dma124)
  * SRTV     = CMP / 124 DMA (ETF magic SIP: etf_magic_sip.calculate_srtv, which rounds it to 2 dp; here it is kept to 4 dp
               so the ranking can tell 0.9173 from 0.9249)
  * zone     = green when the 52-week LOW is more recent than the 52-week HIGH, else red (same rule as the Guru Magic BOX tables)
Pure functions, no I/O.
"""
import math
from typing import Any, Dict, List, Optional, Tuple

# The sheet's ETF list (NSE symbol, "Underlying Asset" as the user wrote it), in the sheet's order.
DEFAULT_ETFS: List[Tuple[str, str]] = [
    ("NIFTYBEES", "Nippon India ETF Nifty 50 BeES"),
    ("BANKBEES", "Nippon India Etf Nifty Bank Bees"),
    ("ITBEES", "Nippon India ETF Nifty IT"),
    ("PHARMABEES", "Nippon India Nifty Pharma ETF"),
    ("CONSUMBEES", "Nippon India ETF Nifty India Consumption"),
    ("INFRAIETF", "ICICI Prudential Nifty Infrastructure ETF"),
    ("CPSEETF", "Cpse Etf"),
    ("GOLDBEES", "Nippon India ETF Gold BeES"),
    ("SILVERBEES", "Nippon India Silver ETF"),
    ("EVINDIA", "Mirae Asset Nifty EV and New Age Automotive ETF"),
    ("MON100", "Motilal Oswal NASDAQ 100 ETF"),
    ("AUTOIETF", "ICICI Prudential Nifty Auto ETF"),
    ("MAKEINDIA", "Mirae Asset Nifty India Manufacturing ETF"),
    ("NEXT50IETF", "ICICI Prudential Nifty Next 50 ETF"),
    ("MODEFENCE", "Motilal Oswal Nifty India Defence ETF"),
    ("MAHKTECH", "Mirae Asset Hang Seng TECH ETF"),
    ("METALIETF", "ICICI Prudential Nifty Metal ETF"),
    ("MIDSMALL", "Mirae Asset Nifty Midsmallcap400 Momentum Quality 100 ETF"),
    ("HDFCMID150", "HDFC NIFTY Midcap 150 ETF"),
    ("HDFCSML250", "HDFC NIFTY Smallcap 250 ETF"),
    ("MAFANG", "Mirae Asset NYSE FANG+ ETF"),
    ("OILIETF", "ICICI Prudential Nifty Oil & Gas ETF"),
    ("PVTBANIETF", "Icici Prudential Nifty Private Bank Etf"),
    ("PSUBNKBEES", "Nippon India ETF Nifty PSU Bank BeES"),
    ("TNIDETF", "Tata Nifty India Digital Exchange Traded Fund"),
    ("FMCGIETF", "Icici Prudential Nifty Fmcg Etf"),
    ("HEALTHY", "Aditya BSL Nifty Healthcare ETF"),
    ("MOREALTY", "Motilal Oswal Nifty Realty ETF"),
    ("MONQ50", "Motilal Oswal NASDAQ Q 50 ETF"),
    ("ESG", "Mirae Asset Nifty 100 ESG Sector Leaders ETF"),
]
DEFAULT_SYMBOLS = [s for s, _ in DEFAULT_ETFS]
UNDERLYING = dict(DEFAULT_ETFS)

DMA_SHORT, DMA_LONG = 20, 124
GREEN_ZONE, RED_ZONE = "Stock in green zone", "Stock in red zone"
TOP_N = 5


def _num(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def mean_of_last(closes: Any, n: int) -> Optional[float]:
    """Mean of the last `n` valid closes, rounded to 2 dp; None when there are fewer than `n` (as in the other tabs)."""
    vals = [x for x in (_num(c) for c in list(closes)) if x is not None]
    if len(vals) < n:
        return None
    return round(sum(vals[-n:]) / n, 2)


def mean_up_to(closes: Any, n: int, min_n: int = DMA_SHORT) -> Optional[float]:
    """The sheet's AVERAGE(QUERY(... limit 124)): the mean of the last `n` closes, or of ALL of them when the ETF has fewer
    than `n` sessions (a young ETF). None below `min_n` sessions. Identical to mean_of_last() whenever n sessions exist."""
    vals = [x for x in (_num(c) for c in list(closes)) if x is not None]
    if len(vals) < min_n:
        return None
    return round(sum(vals[-n:]) / min(n, len(vals)), 2)


def zone_text(low_date: Optional[str], high_date: Optional[str]) -> str:
    """'Stock in green zone' when the 52-week low is more recent than the 52-week high, else 'Stock in red zone'."""
    if not low_date or not high_date:
        return "—"
    return GREEN_ZONE if str(low_date) > str(high_date) else RED_ZONE


def derive(rec: Dict[str, Any]) -> Dict[str, Any]:
    """The sheet's calculated columns for one stored record (cmp, dma20, dma124, week52_*)."""
    cmp_, d20, d124 = _num(rec.get("cmp")), _num(rec.get("dma20")), _num(rec.get("dma124"))
    hi, lo = _num(rec.get("week52_high")), _num(rec.get("week52_low"))
    out: Dict[str, Any] = {"cmp_minus_dma20": None, "pct_vs_dma20": None, "srtv": None,
                           "cmp_minus_low": None, "pct_vs_low": None, "gtt_output": "—"}
    if cmp_ and d20:
        out["cmp_minus_dma20"] = round(cmp_ - d20, 2)
        out["pct_vs_dma20"] = round((cmp_ - d20) / d20 * 100, 2)               # identical to the 20DMA ETF tab
    if cmp_ and d124 and cmp_ > 0 and d124 > 0:
        out["srtv"] = round(cmp_ / d124, 4)
    if cmp_ and lo and lo > 0:
        out["cmp_minus_low"] = round(cmp_ - lo, 2)
        out["pct_vs_low"] = round((cmp_ - lo) / lo * 100, 2)
    if hi and lo:
        out["gtt_output"] = zone_text(rec.get("week52_low_date"), rec.get("week52_high_date"))
    return out


def units_for(gtt_amount: Any, price: Any) -> Optional[int]:
    """Units a GTT amount buys at `price`: ceil(GTT / price), the NIFTY50 Strategy's formula."""
    g, p = _num(gtt_amount), _num(price)
    return math.ceil(g / p) if g and g > 0 and p and p > 0 else None


def _ranked(rows: List[Dict[str, Any]], key: str, n: int) -> List[Dict[str, Any]]:
    have = [r for r in rows if not r.get("error") and r.get(key) is not None]
    return sorted(have, key=lambda r: (r[key], r.get("symbol", "")))[:n]


def top_lists(rows: List[Dict[str, Any]], n: int = TOP_N) -> Dict[str, List[Dict[str, Any]]]:
    """The sheet's three 'Today Buy' lists. `rows` are records already merged with derive():

      by_dma20   the n ETFs furthest BELOW their 20 DMA        (lowest '% Change 20 DMA Vs CMP')
      by_srtv    the n ETFs cheapest against their 124 DMA     (lowest SRTV)         - shows the GTT OUTPUT zone
      by_low52   the n ETFs closest to their 52-week low       (lowest '% Change 52 Week Low Vs CMP')
    """
    return {"by_dma20": _ranked(rows, "pct_vs_dma20", n),
            "by_srtv": _ranked(rows, "srtv", n),
            "by_low52": _ranked(rows, "pct_vs_low", n)}


def with_derived(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{**r, **derive(r)} for r in rows]
