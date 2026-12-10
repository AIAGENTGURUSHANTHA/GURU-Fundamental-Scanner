"""NSE MCP (official) data source for the Darvas Box scan.

Returns, per symbol, the same fields _do_darvas_fetch already produces. Any symbol
that cannot be fully resolved is simply omitted so the caller falls back to its
existing nsepython / Yahoo Finance logic.
"""
import asyncio
import json
import logging
import math
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import pandas as pd

logging.getLogger("mcp.client.streamable_http").setLevel(logging.ERROR)

BHAV_URL     = "https://mcp.nseindia.in/bhavcopy/cm/mcp"

LAST_ERROR = ""   # first failure reason seen since the last reset (shown in job logs)


def _note(exc: BaseException) -> None:
    """Remember the root cause of the first failure (unwraps anyio ExceptionGroups)."""
    global LAST_ERROR
    if LAST_ERROR:
        return
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    LAST_ERROR = f"{type(exc).__name__}: {str(exc)[:300]}"

_IST         = timezone(timedelta(hours=5, minutes=30))
_BULK_CHUNK  = 50      # get_bulk_quote limit
_CONCURRENCY = 4
_TIMEOUT_S   = 120


def _f(v) -> Optional[float]:
    try:
        x = float(str(v).replace(",", ""))
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _iso(v) -> Optional[str]:
    try:
        return str(pd.to_datetime(v).date())
    except Exception:
        return None


def today_ist() -> date:
    """Today's date in IST (cloud servers run UTC)."""
    return datetime.now(_IST).date()


def prev_weekday(d: date) -> date:
    """The weekday before `d` (skips Sat/Sun)."""
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def mcp_eligible(ref_date) -> bool:
    """The MCP serves the latest completed session only, so it can answer for any
    reference date at or after the previous weekday (older dates use the legacy path)."""
    return ref_date is None or ref_date >= prev_weekday(today_ist())


def prev_week_bounds(ref_d: date):
    """Same rule as the legacy path: weekend -> this Mon-Fri, weekday -> last Mon-Fri."""
    this_mon = ref_d - timedelta(days=ref_d.weekday())
    if ref_d.weekday() >= 5:
        return this_mon, this_mon + timedelta(days=4)
    return this_mon - timedelta(weeks=1), this_mon - timedelta(days=3)


@asynccontextmanager
async def _open_session(url: str):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def _call(session, tool: str, args: dict) -> dict:
    res  = await session.call_tool(tool, args)
    text = "".join(getattr(c, "text", "") or "" for c in res.content)
    if res.is_error:
        raise RuntimeError(text[:200] or "tool error")
    out = json.loads(text)
    if not isinstance(out, dict) or out.get("error"):
        raise RuntimeError(str((out or {}).get("error"))[:200])
    return out


async def _bulk_quotes(session, symbols: List[str]) -> Dict[str, dict]:
    quotes: Dict[str, dict] = {}
    for i in range(0, len(symbols), _BULK_CHUNK):
        chunk = symbols[i:i + _BULK_CHUNK]
        try:
            out = await _call(session, "get_bulk_quote", {"symbols": chunk})
        except Exception as exc:
            _note(exc)
            continue
        for q in out.get("quotes") or []:
            if isinstance(q, dict) and q.get("symbol") and not q.get("error"):
                quotes[str(q["symbol"]).upper()] = q
    return quotes


async def _one_symbol(session, sem, sym: str, quote: Optional[dict], ref_d: date) -> Optional[dict]:
    async with sem:
        try:
            w52 = await _call(session, "get_52_week_high_low", {"symbol": sym})
            lo, hi = _f(w52.get("52w_low")), _f(w52.get("52w_high"))
            lo_d, hi_d = _iso(w52.get("52w_low_date")), _iso(w52.get("52w_high_date"))
            if lo is None or hi is None or not lo_d or not hi_d:
                return None

            price = prev = pct = None
            if quote:
                price, prev = _f(quote.get("close")), _f(quote.get("prev_close"))
            if price is None:
                price = _f(w52.get("last_close"))
            if price is None:
                return None
            if prev and prev > 0:
                pct = round((price - prev) / prev * 100, 2)

            mon, fri = prev_week_bounds(ref_d)
            hist = await _call(session, "get_stock_history",
                               {"symbol": sym, "months": 1, "endDate": ref_d.isoformat()})
            pw_high = pw_date = None
            for r in hist.get("data") or []:
                d, h = _iso(r.get("date")), _f(r.get("high"))
                if d is None or h is None or not (mon.isoformat() <= d <= fri.isoformat()):
                    continue
                if pw_high is None or h > pw_high:
                    pw_high, pw_date = h, d

            return {
                "current_price":          round(price, 2),
                "prev_close":             round(prev, 2) if prev else None,
                "pct_change":             pct,
                "week52_low":             round(lo, 2),
                "week52_low_date":        lo_d,
                "week52_high":            round(hi, 2),
                "week52_high_date":       hi_d,
                "prev_week_high":         round(pw_high, 2) if pw_high is not None else None,
                "prev_week_high_date":    pw_date,
                "prev_week_high_rounded": math.ceil(pw_high) if pw_high is not None else None,
                "ref_date":               _iso(quote.get("date")) if quote else None,
            }
        except Exception as exc:
            _note(exc)
            return None


async def _run(symbols: List[str], ref_d: date) -> Dict[str, dict]:
    async with _open_session(BHAV_URL) as session:
        quotes = await _bulk_quotes(session, symbols)
        sem    = asyncio.Semaphore(_CONCURRENCY)
        rows   = await asyncio.gather(*[
            _one_symbol(session, sem, s, quotes.get(s.upper()), ref_d) for s in symbols
        ])
    return {s: r for s, r in zip(symbols, rows) if r}


def fetch_darvas_bundle(symbols: List[str], ref_d: Optional[date] = None) -> Dict[str, dict]:
    """Blocking helper. Never raises; returns {} when the MCP is unavailable."""
    ref_d = ref_d or today_ist()
    box: Dict[str, dict] = {}

    def _worker():
        try:
            box.update(asyncio.run(asyncio.wait_for(_run(list(symbols), ref_d), _TIMEOUT_S)))
        except BaseException as exc:
            _note(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(_TIMEOUT_S + 10)
    return dict(box)


def diagnose(symbol: str = "RELIANCE") -> str:
    """One-line health check of the NSE MCP from the machine this runs on."""
    global LAST_ERROR
    LAST_ERROR = ""
    ok = fetch_darvas_bundle([symbol])
    return f"NSE MCP {'OK' if ok else 'FAILED'} for {symbol}" + (f" — {LAST_ERROR}" if LAST_ERROR else "")
