"""Bullish candlestick pattern detectors: Bullish Harami, Bullish Engulfing, Piercing Line.

A direct port of the Google Apps Script scanner (isBullishHarami / isBullishEngulfing / isPiercingLine), same
rules and the same default settings, so the app and the sheet agree. Each detector compares YESTERDAY's candle
(open, close) with TODAY's candle (open, close); "today" is the latest completed session.

Pure functions, no I/O.
"""
from typing import Dict, Optional

MIN_BODY_RATIO = 1.0      # Engulfing: today's body covers yesterday's whole body, so it is never smaller; no extra margin
DOJI_BODY_FRACTION = 0.10  # a candle whose body is <= 10% of its high-low range is a doji (no real colour)
DOJI_BODY_PCT = 0.10      # ... or, when the range is unknown, a body <= 0.10% of the open
MIN_PENETRATION = 0.5     # Piercing Line: today's close must reach >= 50% into yesterday's red body

PATTERNS = (
    ("harami", "Bullish Harami"),
    ("engulfing", "Bullish Engulfing"),
    ("piercing", "Piercing Line"),
)


def is_doji(open_: float, close: float, high: Optional[float] = None, low: Optional[float] = None) -> bool:
    """A candle with (almost) no body: it has no colour on the chart, so a big green candle swallowing it is read as an
    engulfing (SBIN 10-Dec-2026: open 1130.0, close 1130.5, range 1127.0-1142.9 -> a thin cross inside 1124.0 -> 1141.0)."""
    body = abs(close - open_)
    if high is not None and low is not None:
        if high <= low:                          # open = high = low = close: nothing traded (frozen / circuit day)
            return False
        return body <= (high - low) * DOJI_BODY_FRACTION
    return open_ > 0 and body / open_ * 100.0 <= DOJI_BODY_PCT


def is_bullish_harami(prev_open: float, prev_close: float, curr_open: float, curr_close: float) -> bool:
    """Red candle, then a green candle whose body sits entirely INSIDE yesterday's red body."""
    prev_bearish = prev_close < prev_open
    curr_bullish = curr_close > curr_open
    inside_body = curr_open > prev_close and curr_close < prev_open
    return prev_bearish and curr_bullish and inside_body


def is_bullish_engulfing(prev_open: float, prev_close: float, curr_open: float, curr_close: float,
                         min_body_ratio: float = MIN_BODY_RATIO,
                         prev_high: Optional[float] = None, prev_low: Optional[float] = None) -> bool:
    """A green candle whose body covers yesterday's WHOLE body, after a red candle - or after a doji, which has no colour
    of its own (the textbook pattern needs a red first candle; a doji inside a big green candle is read the same way)."""
    curr_bullish = curr_close > curr_open
    if not curr_bullish:
        return False
    if not (prev_close < prev_open or is_doji(prev_open, prev_close, prev_high, prev_low)):
        return False
    lo, hi = min(prev_open, prev_close), max(prev_open, prev_close)      # yesterday's body, whichever way it points
    if not (curr_open <= lo and curr_close >= hi):
        return False
    prev_body = hi - lo
    return prev_body == 0 or (curr_close - curr_open) >= prev_body * min_body_ratio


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


def evaluate(prev_open: float, prev_close: float, curr_open: float, curr_close: float,
             prev_high: Optional[float] = None, prev_low: Optional[float] = None) -> Dict[str, bool]:
    """All three detectors on one pair of candles: {'harami': bool, 'engulfing': bool, 'piercing': bool}.
    `prev_high` / `prev_low` (yesterday's range) let a doji yesterday be recognised as one."""
    return {
        "harami": is_bullish_harami(prev_open, prev_close, curr_open, curr_close),
        "engulfing": is_bullish_engulfing(prev_open, prev_close, curr_open, curr_close, prev_high=prev_high, prev_low=prev_low),
        "piercing": is_piercing_line(prev_open, prev_close, curr_open, curr_close),
    }
