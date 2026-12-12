"""Bullish candlestick pattern detectors: Bullish Harami, Bullish Engulfing, Piercing Line.

A direct port of the Google Apps Script scanner (isBullishHarami / isBullishEngulfing / isPiercingLine), same
rules and the same default settings, so the app and the sheet agree. Each detector compares YESTERDAY's candle
(open, close) with TODAY's candle (open, close); "today" is the latest completed session.

Pure functions, no I/O.
"""
from typing import Dict, Optional

STRICT_MODE = True        # Engulfing: today's body must meaningfully exceed yesterday's ...
MIN_BODY_RATIO = 1.1      # ... by at least this factor (today's body >= 1.1 x yesterday's body)
MIN_PENETRATION = 0.5     # Piercing Line: today's close must reach >= 50% into yesterday's red body

PATTERNS = (
    ("harami", "Bullish Harami"),
    ("engulfing", "Bullish Engulfing"),
    ("piercing", "Piercing Line"),
)


def is_bullish_harami(prev_open: float, prev_close: float, curr_open: float, curr_close: float) -> bool:
    """Red candle, then a green candle whose body sits entirely INSIDE yesterday's red body."""
    prev_bearish = prev_close < prev_open
    curr_bullish = curr_close > curr_open
    inside_body = curr_open > prev_close and curr_close < prev_open
    return prev_bearish and curr_bullish and inside_body


def is_bullish_engulfing(prev_open: float, prev_close: float, curr_open: float, curr_close: float,
                         strict: bool = STRICT_MODE, min_body_ratio: float = MIN_BODY_RATIO) -> bool:
    """Red candle, then a green candle whose body covers yesterday's whole body (and, in strict mode, is clearly bigger)."""
    prev_bearish = prev_close < prev_open
    curr_bullish = curr_close > curr_open
    engulfing = curr_open <= prev_close and curr_close >= prev_open
    if not (prev_bearish and curr_bullish and engulfing):
        return False
    if strict:
        prev_body = abs(prev_open - prev_close)
        curr_body = abs(curr_open - curr_close)
        if prev_body == 0:
            return True                      # avoid divide-by-zero on a doji-like previous candle
        return curr_body >= prev_body * min_body_ratio
    return True


def is_piercing_line(prev_open: float, prev_close: float, curr_open: float, curr_close: float,
                     min_penetration: float = MIN_PENETRATION) -> bool:
    """Red candle, then a green candle that gaps DOWN below yesterday's close and closes back up to at least the
    midpoint of yesterday's red body - but not above yesterday's open (that would be an Engulfing)."""
    prev_bearish = prev_close < prev_open
    curr_bullish = curr_close > curr_open
    gaps_down = curr_open < prev_close
    does_not_engulf = curr_close < prev_open
    if not (prev_bearish and curr_bullish and gaps_down and does_not_engulf):
        return False
    midpoint = prev_close + (prev_open - prev_close) * min_penetration
    return curr_close >= midpoint


def body_ratio(prev_open: float, prev_close: float, curr_open: float, curr_close: float) -> Optional[float]:
    """Today's candle body divided by yesterday's (None when yesterday had no body)."""
    prev_body = abs(prev_open - prev_close)
    return round(abs(curr_open - curr_close) / prev_body, 2) if prev_body else None


def evaluate(prev_open: float, prev_close: float, curr_open: float, curr_close: float) -> Dict[str, bool]:
    """All three detectors on one pair of candles: {'harami': bool, 'engulfing': bool, 'piercing': bool}."""
    return {
        "harami": is_bullish_harami(prev_open, prev_close, curr_open, curr_close),
        "engulfing": is_bullish_engulfing(prev_open, prev_close, curr_open, curr_close),
        "piercing": is_piercing_line(prev_open, prev_close, curr_open, curr_close),
    }
