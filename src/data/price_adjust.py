"""Corporate-action price adjustment (splits / bonus) and NSE-style 52-week extremes.

NSE's published 52-week high/low are adjusted for splits and bonus issues (not for
dividends) and use a window that starts on the same calendar date one year before the
latest session. Raw exchange history is NOT adjusted, so a stock that split or issued
bonus shares inside the window shows a bogus 52-week high/low unless it is adjusted here.

Pure functions only (no network) so they can be unit-tested offline.
"""
import re
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Tuple

Action = Tuple[date, float]          # (ex-date, price factor applied to earlier prices)

_BONUS = re.compile(r"bonus\s*(\d+)\s*:\s*(\d+)", re.I)
_SPLIT = re.compile(r"from\s+r[se]\.?\s*([\d.]+).*?to\s+r[se]\.?\s*([\d.]+)", re.I)


def _to_date(v) -> Optional[date]:
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def action_factor(action: dict) -> float:
    """Price factor for one corporate action (e.g. 1:1 bonus -> 0.5, 5->1 split -> 0.2).

    Parsed exactly from the purpose text when possible (the exchange's own factor is
    rounded, e.g. 0.6667 for a 1:2 bonus), otherwise the exchange-supplied factor.
    """
    try:
        given = float(action.get("adjustmentFactor") or 1.0)
    except (TypeError, ValueError):
        given = 1.0
    purpose = str(action.get("purpose") or "")
    exact = None
    m = _BONUS.search(purpose)
    if m:
        a, b = int(m.group(1)), int(m.group(2))          # a bonus shares for every b held
        if a + b > 0:
            exact = b / (a + b)
    else:
        m = _SPLIT.search(purpose)
        if m:
            try:
                old, new = float(m.group(1)), float(m.group(2))
                if old > 0 and new > 0:
                    exact = new / old
            except ValueError:
                pass
    if exact and (given == 1.0 or (0 < given <= 1 and abs(exact - given) / given <= 0.01)):
        return exact                        # exact value (the exchange's factor is rounded / may be missing)
    return given if given > 0 else 1.0


def parse_actions(raw_actions: Iterable[dict]) -> List[Action]:
    """Keep only actions that change the share price (factor != 1), sorted by ex-date."""
    out: List[Action] = []
    for a in raw_actions or []:
        ex, f = _to_date(a.get("exDate")), action_factor(a)
        if ex and abs(f - 1.0) > 1e-6:
            out.append((ex, f))
    return sorted(out)


def adjust_factor(d: date, actions: List[Action]) -> float:
    """Cumulative factor to apply to a price recorded on `d` (actions with ex-date after d)."""
    f = 1.0
    for ex, fac in actions:
        if ex > d:
            f *= fac
    return f


def window_start(latest: date) -> date:
    """NSE's 52-week window starts on the same calendar date one year before the latest session."""
    try:
        return date(latest.year - 1, latest.month, latest.day)
    except ValueError:                                   # 29-Feb
        return date(latest.year - 1, latest.month, 28)


def _clean_rows(rows: Iterable[dict]) -> List[Tuple[date, float, float]]:
    out: Dict[date, Tuple[float, float]] = {}
    for r in rows or []:
        d = _to_date(r.get("date"))
        try:
            h, l = float(r.get("high")), float(r.get("low"))
        except (TypeError, ValueError):
            continue
        if d and h > 0 and l > 0:
            out[d] = (h, l)
    return [(d, h, l) for d, (h, l) in sorted(out.items())]


def adjusted_extremes(rows: Iterable[dict], actions: List[Action],
                      latest: Optional[date] = None) -> Optional[dict]:
    """52-week high/low (with dates) from daily rows, adjusted and windowed like NSE.

    Ties go to the LATER date, which is what NSE reports. Returns None without data.
    """
    data = _clean_rows(rows)
    if not data:
        return None
    latest = latest or data[-1][0]
    start = window_start(latest)
    best_h = best_l = None            # (value, date)
    used = 0
    for d, h, l in data:
        if d < start or d > latest:
            continue
        used += 1
        f = adjust_factor(d, actions)
        hv, lv = round(h * f, 2), round(l * f, 2)
        if best_h is None or hv >= best_h[0]:
            best_h = (hv, d)
        if best_l is None or lv <= best_l[0]:
            best_l = (lv, d)
    if best_h is None:
        return None
    return {
        "week52_high": best_h[0], "week52_high_date": best_h[1].isoformat(),
        "week52_low":  best_l[0], "week52_low_date":  best_l[1].isoformat(),
        "rows_used": used,
    }


def adjusted_period_high(rows: Iterable[dict], actions: List[Action],
                         start: date, end: date) -> Optional[Tuple[float, str]]:
    """Highest adjusted 'high' (and its date) within [start, end]; earliest date wins ties."""
    best = None
    for d, h, _l in _clean_rows(rows):
        if not (start <= d <= end):
            continue
        v = round(h * adjust_factor(d, actions), 2)
        if best is None or v > best[0]:
            best = (v, d)
    return (best[0], best[1].isoformat()) if best else None


# ── Splits / consolidations that NO feed told us about ────────────────────────────────────────────
# NSE's raw history is unadjusted, and its corporate-action feed does not list every ETF split (PSUBANK's 10-for-1 in
# June-July 2026 is missing: the 124 DMA came out as 178.50 instead of ~86 - Google Finance adjusts splits, hence the sheet's
# 86.13). A split shows up as one day-to-day price jump of an exact ratio (10x, 5x, 2x ...) that stays permanent on both sides.
# Run AFTER corporate-action adjustment: an adjusted series has no such jump left, so nothing is ever adjusted twice.

SPLIT_RATIOS = (2, 3, 4, 5, 6, 8, 10, 20, 25, 50, 100)      # whole-number ratios only: bonus issues (3:2 ...) are in the corporate-action feed
_MIN_JUMP = 1.4          # a one-day close-to-close move of 40%+ (a drop to <=71%, or a rise to >=140%) is a candidate
_SNAP_TOLERANCE = 0.08   # the jump must be within 8% of an exact ratio (the day's own market move rides on top of it)
_STABLE_TOLERANCE = 0.15  # ... and the price must stay on the new level (and have been on the old one) for the days around it


def detect_split_events(closes, dates=None) -> List[Tuple[int, float]]:
    """[(index of the first post-event day, factor for ALL earlier prices)] found in an oldest-first close series.

    factor < 1 for a split (earlier prices were too high), > 1 for a consolidation (earlier prices were too low)."""
    vals = [float(x) for x in list(closes)]
    out: List[Tuple[int, float]] = []
    for i in range(1, len(vals)):
        prev, cur = vals[i - 1], vals[i]
        if not (prev > 0 and cur > 0):
            continue
        r = prev / cur                                   # > 1: the price fell, < 1: it rose
        magnitude = r if r >= 1 else 1 / r
        if magnitude < _MIN_JUMP:
            continue
        snapped = min(SPLIT_RATIOS, key=lambda n: abs(magnitude / n - 1))
        if abs(magnitude / snapped - 1) > _SNAP_TOLERANCE:
            continue
        before = [v for v in vals[max(0, i - 3):i] if v > 0]
        after = [v for v in vals[i + 1:i + 4] if v > 0]
        if any(abs(v / prev - 1) > _STABLE_TOLERANCE for v in before) or any(abs(v / cur - 1) > _STABLE_TOLERANCE for v in after):
            continue                                     # not a clean step: a crash / spike, not a split
        out.append((i, (1 / snapped) if r >= 1 else float(snapped)))
    return out


def repair_unadjusted(df, price_cols=("Open", "High", "Low", "Close")):
    """(DataFrame with every unlisted split / consolidation removed, [(date, factor), ...]). Never raises, never mutates `df`.

    Earlier prices are scaled so the whole series is on today's basis (what Google Finance and NSE's 52-week figures use)."""
    try:
        import pandas as pd
        if df is None or df.empty or "Close" not in df.columns:
            return df, []
        d = df.sort_index().copy()
        events = detect_split_events(d["Close"].tolist())
        if not events:
            return df, []
        cols = [c for c in price_cols if c in d.columns]
        d[cols] = d[cols].astype(float)
        for i, factor in events:                         # oldest event first: each one scales everything before it
            d.iloc[:i, [d.columns.get_loc(c) for c in cols]] = d.iloc[:i][cols] * factor
        return d, [(pd.Timestamp(d.index[i]).date(), f) for i, f in events]
    except Exception:
        return df, []
