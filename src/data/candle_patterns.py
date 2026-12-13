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

DOJI_BODY_PCT = 0.25      # a body this small (% of the open) has no real colour: the chart colours it by the previous close


def is_bearish(open_: float, close: float, prev_close: Optional[float] = None) -> bool:
    """A red candle as a trader sees it on the chart: it closed below its own open, or - for a doji-like candle whose body
    is under DOJI_BODY_PCT of the open - below the previous day's close (TradingView's "colour by previous close").
    SBIN opened 1130.0 and closed 1130.5 (a 0.04% body) but closed below the day before (1132.5): the chart paints it red.
    A candle with a real green body is never treated as red."""
    if close < open_:
        return True
    return (prev_close is not None and close < prev_close and open_ > 0
            and abs(close - open_) / open_ * 100.0 <= DOJI_BODY_PCT)


PATTERNS = (
    ("harami", "Bullish Harami"),
    ("engulfing", "Bullish Engulfing"),
    ("piercing", "Piercing Line"),
)


def is_bullish_harami(prev_open: float, prev_close: float, curr_open: float, curr_close: float,
                      prev_prev_close: Optional[float] = None) -> bool:
    """Red candle, then a green candle whose body sits entirely INSIDE yesterday's red body."""
    prev_bearish = is_bearish(prev_open, prev_close, prev_prev_close)
    curr_bullish = curr_close > curr_open
    inside_body = curr_open > prev_close and curr_close < prev_open
    return prev_bearish and curr_bullish and inside_body


def is_bullish_engulfing(prev_open: float, prev_close: float, curr_open: float, curr_close: float,
                         strict: bool = STRICT_MODE, min_body_ratio: float = MIN_BODY_RATIO,
                         prev_prev_close: Optional[float] = None) -> bool:
    """Red candle, then a green candle whose body covers yesterday's whole body (and, in strict mode, is clearly bigger)."""
    prev_bearish = is_bearish(prev_open, prev_close, prev_prev_close)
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
                     min_penetration: float = MIN_PENETRATION, prev_prev_close: Optional[float] = None) -> bool:
    """Red candle, then a green candle that gaps DOWN below yesterday's close and closes back up to at least the
    midpoint of yesterday's red body - but not above yesterday's open (that would be an Engulfing)."""
    prev_bearish = is_bearish(prev_open, prev_close, prev_prev_close)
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
             prev_prev_close: Optional[float] = None) -> Dict[str, bool]:
    """All three detectors on one pair of candles: {'harami': bool, 'engulfing': bool, 'piercing': bool}.
    `prev_prev_close` (the close before yesterday) lets yesterday count as red the way the chart colours it."""
    return {
        "harami": is_bullish_harami(prev_open, prev_close, curr_open, curr_close, prev_prev_close),
        "engulfing": is_bullish_engulfing(prev_open, prev_close, curr_open, curr_close, prev_prev_close=prev_prev_close),
        "piercing": is_piercing_line(prev_open, prev_close, curr_open, curr_close, prev_prev_close=prev_prev_close),
    }
