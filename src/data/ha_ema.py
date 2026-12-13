"""Heikin-Ashi EMA scanner maths: a straight port of the user's Google Apps Script (EMA7 x EMA22, HA Close above every
EMA, HA Close just above / nearly crossing EMA7).

HA Close = (Open + High + Low + Close) / 4 of each daily candle. EMAs (7, 10, 20, 22, 50, 100, 200) are taken on that
series, seeded with the simple average of the first `period` values, exactly like the script.
"""
import math
from typing import Dict, List, Optional, Sequence

EMA_PERIODS = (7, 10, 20, 22, 50, 100, 200)
CROSS_WITHIN_BARS = 1            # "crossed above" = the condition became true within the last N bars
NEAR_ABOVE_PCT = 1.0             # HA Close up to 1% above EMA7 = "just above"
NEAR_BELOW_PCT = 1.0             # up to 1% below EMA7 and rising = "nearly crossing"
NEAR_REQUIRE_RISING = True
MIN_BARS = 30                    # fewer candles than this = NO DATA

SIG_722_CROSS = "CROSSED ABOVE"
SIG_ALL_CROSS = "CROSSED ABOVE ALL"
NEAR_SIGNALS = ("CROSSED ABOVE EMA7", "JUST ABOVE EMA7", "NEARLY CROSSING")


def ha_close(opens: Sequence[float], highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> List[float]:
    return [(o + h + l + c) / 4.0 for o, h, l, c in zip(opens, highs, lows, closes)]


def ema_series(values: Sequence[float], period: int) -> List[Optional[float]]:
    """EMA seeded with the SMA of the first `period` values; None until then."""
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    ema = sum(values[:period]) / period
    out[period - 1] = ema
    k = 2.0 / (period + 1)
    for i in range(period, len(values)):
        ema = values[i] * k + ema * (1 - k)
        out[i] = ema
    return out


def _streak_signal(cond, last: int, cross_label: str, above_label: str, below_label: str, is_defined) -> str:
    s = 0
    i = last
    while i >= 0 and cond(i):
        s += 1
        i -= 1
    if s == 0:
        return below_label
    prior = last - s
    if s <= CROSS_WITHIN_BARS and prior >= 0 and is_defined(prior):
        return cross_label
    return above_label


def _r2(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v + 0.0, 2)


def analyze(opens: Sequence[float], highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> Dict:
    """Signals for the LAST candle of the series (oldest first)."""
    n = len(closes)
    last = n - 1
    hc = ha_close(opens, highs, lows, closes)
    emas = {p: ema_series(hc, p) for p in EMA_PERIODS}
    e7, e22 = emas[7], emas[22]

    # EMA7 vs EMA22
    if e7[last] is None or e22[last] is None:
        sig722 = "N/A"
    else:
        sig722 = _streak_signal(lambda i: i >= 0 and e7[i] is not None and e22[i] is not None and e7[i] > e22[i],
                                last, SIG_722_CROSS, "ABOVE", "BELOW",
                                lambda i: i >= 0 and e7[i] is not None and e22[i] is not None)

    # HA Close vs ALL EMAs
    def above_all(i: int) -> bool:
        if i < 0:
            return False
        return all(emas[p][i] is not None and hc[i] > emas[p][i] for p in EMA_PERIODS)

    def all_defined(i: int) -> bool:
        return i >= 0 and all(emas[p][i] is not None for p in EMA_PERIODS)

    sig_all = "N/A" if not all_defined(last) else _streak_signal(
        above_all, last, SIG_ALL_CROSS, "ABOVE ALL", "NOT ABOVE ALL", all_defined)

    # HA Close vs EMA7 (just above / nearly crossing)
    sig_e7, gap = "N/A", None
    if e7[last] is not None and e7[last] != 0:
        gap = (hc[last] - e7[last]) / e7[last] * 100.0
        prev_known = last >= 1 and e7[last - 1] is not None
        prev_below = prev_known and hc[last - 1] <= e7[last - 1]
        rising = last >= 1 and hc[last] > hc[last - 1]
        if gap >= 0:
            sig_e7 = ("CROSSED ABOVE EMA7" if prev_below else "JUST ABOVE EMA7") if gap <= NEAR_ABOVE_PCT else "ABOVE EMA7"
        elif gap >= -NEAR_BELOW_PCT and (not NEAR_REQUIRE_RISING or rising):
            sig_e7 = "NEARLY CROSSING"
        else:
            sig_e7 = "BELOW EMA7"

    return {
        "ha_close": _r2(hc[last]),
        "emas": {p: _r2(emas[p][last]) for p in EMA_PERIODS},
        "sig_7_22": sig722, "sig_all": sig_all, "sig_e7": sig_e7,
        "gap_e7": _r2(gap),
        "cross722": sig722 == SIG_722_CROSS,
        "crossall": sig_all == SIG_ALL_CROSS,
        "nearema7": sig_e7 in NEAR_SIGNALS,
    }
