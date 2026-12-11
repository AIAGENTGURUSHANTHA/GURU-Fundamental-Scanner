"""Official last-completed-session bar from the NSE MCP, used to correct stale price history.

Why this exists: every technical fetcher builds its history from Yahoo Finance (or NSE history),
and Yahoo's daily bars for ".NS" tickers can lag a full session -- e.g. at 06:30 IST on Friday it
still ended on Wednesday. When the follow-up NSE call also failed, the stale bar was shown as the
"Trading Day" with no warning. `patch_history` appends NSE's own OHLCV bar for the latest completed
session whenever the history ends before it, so the Trading Day, price and every indicator
(DMA / EMA / RSI / zones ...) are computed on a series that includes the latest close.

Everything here fails soft: if the MCP is unreachable the history is returned unchanged
(the previous behaviour), and the failure is remembered briefly so threads don't all retry.
"""
import threading
import time
from datetime import date
from typing import Dict, Iterable, Optional

import pandas as pd

_TTL_OK   = 600.0      # a fetched bar is reused for 10 minutes
_TTL_FAIL = 90.0       # a failed lookup is not retried for 90 seconds
_BATCH_WAIT = 0.25     # let concurrent workers queue up so one MCP session serves them all

_network = True                        # False: serve only what is already cached (see set_network)
_cache: Dict[str, tuple] = {}          # SYMBOL -> (expires_monotonic, bar-or-None)
_pending: set = set()
_batch_lock = threading.Lock()
_MISS = object()


def _lookup(sym: str):
    hit = _cache.get(sym)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    return _MISS


def set_network(enabled: bool) -> None:
    """Allow/forbid MCP calls. The nightly job prefetches everything once, then forbids more so that
    the parallel sections never open extra MCP sessions next to the Darvas scan's own."""
    global _network
    _network = bool(enabled)


def prefetch(symbols: Iterable[str], ttl: float = _TTL_OK, force: bool = False) -> None:
    """Load the official bars of all `symbols` not already cached in a single MCP session
    (`force` re-reads them even if cached: used by the in-app Refresh / Live buttons)."""
    if not _network:
        return
    todo = [s for s in dict.fromkeys(str(x).strip().upper() for x in symbols if x)
            if force or _lookup(s) is _MISS]
    if not todo:
        return
    try:
        from src.data.nse_mcp import fetch_last_session_quotes
        quotes = fetch_last_session_quotes(todo)
    except Exception:
        quotes = {}
    now = time.monotonic()
    for s in todo:
        q = quotes.get(s)
        ok = bool(q and q.get("date") and q.get("close") not in (None, 0))
        _cache[s] = (now + (ttl if ok else _TTL_FAIL), q if ok else None)


def get_bar(symbol: str) -> Optional[dict]:
    """Official bar of the latest completed session for one symbol (batched across threads)."""
    sym = str(symbol).strip().upper()
    hit = _lookup(sym)
    if hit is not _MISS:
        return hit
    if not _network:
        return None
    _pending.add(sym)
    with _batch_lock:                      # first thread in becomes the batch leader
        hit = _lookup(sym)
        if hit is not _MISS:
            return hit                     # an earlier leader already fetched this symbol
        time.sleep(_BATCH_WAIT)
        batch = list(_pending)
        _pending.clear()
        prefetch(batch + [sym])
    hit = _lookup(sym)
    return None if hit is _MISS else hit


def latest_session_date(probe=("NIFTYBEES", "RELIANCE", "HDFCBANK")) -> Optional[date]:
    """The latest completed NSE session date, or None if the MCP is unreachable."""
    prefetch(probe)
    dates = []
    for s in probe:
        b = _lookup(s)
        if b not in (_MISS, None):
            try:
                dates.append(date.fromisoformat(str(b["date"])[:10]))
            except ValueError:
                pass
    return max(dates) if dates else None


def patch_history(symbol: str, hist: pd.DataFrame, ref_date: date,
                  bar: Optional[dict] = None) -> pd.DataFrame:
    """Return `hist` with NSE's official latest-session bar appended when `hist` ends before it.

    No-op when: the history already reaches the bar's date, the bar is after `ref_date`
    (the user picked an older Reference Date), or the official bar is unavailable.
    """
    try:
        if hist is None or hist.empty:
            return hist
        bar = bar or get_bar(symbol)
        if not bar:
            return hist
        bar_day = date.fromisoformat(str(bar["date"])[:10])
        if bar_day > ref_date:
            return hist
        # Yahoo often ends with a placeholder row for the newest session whose prices are all NaN;
        # the fetchers drop such rows, so judge freshness by the last row that has a real close.
        base = hist[hist["Close"].notna()].copy() if "Close" in hist else hist.copy()
        if base.empty:
            return hist
        idx = pd.to_datetime(base.index)
        if idx.tz is not None:
            idx = idx.tz_localize(None)
        if idx.max().date() >= bar_day:
            return hist
        close = float(bar["close"])
        row = {"Open": bar.get("open"), "High": bar.get("high"), "Low": bar.get("low"),
               "Close": close, "Volume": bar.get("volume")}
        row = {c: (row[c] if row.get(c) is not None else close) if c != "Volume" else row[c]
               for c in row}
        base.index = idx
        new = pd.DataFrame([{c: row.get(c, float("nan")) for c in base.columns}],
                           index=pd.DatetimeIndex([pd.Timestamp(bar_day)]))
        return pd.concat([base, new])
    except Exception:
        return hist
