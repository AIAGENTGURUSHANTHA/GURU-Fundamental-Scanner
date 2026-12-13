"""NSE MCP (official) data source for the Guru Magic scan.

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

from src.data import weeks as _weeks
from src.data.price_adjust import (
    adjust_factor, adjusted_extremes, adjusted_period_high, parse_actions, window_start,
)

logging.getLogger("mcp.client.streamable_http").setLevel(logging.ERROR)

BHAV_URL     = "https://mcp.nseindia.in/bhavcopy/cm/mcp"

LAST_ERROR = ""   # first failure reason seen since the last reset (shown in job logs)
_MCP_LOCK = threading.Lock()   # the server rejects overlapping sessions from one client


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
_CONCURRENCY = 3
_TIMEOUT_S   = 240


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
    """Weekend -> this Mon-Fri, weekday -> last Mon-Fri (the single shared rule, see src/data/weeks.py)."""
    return _weeks.prev_week_bounds(ref_d)


@asynccontextmanager
async def _open_session(url: str):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def _call(session, tool: str, args: dict) -> dict:
    # Transport / server-busy errors are retried with backoff; a real answer that says
    # "not found" (an {"error": ...} payload) is final and is not retried.
    for attempt in range(4):
        try:
            res = await session.call_tool(tool, args)
            break
        except Exception:
            if attempt == 3:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))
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


async def _history(session, sym: str, end: date, since: date, chunks: int) -> List[dict]:
    """Daily rows (newest chunk first) back to `since`, at most `chunks` 3-month requests."""
    rows: List[dict] = []
    cur_end = end.isoformat()
    for _ in range(chunks):
        h = await _call(session, "get_stock_history", {"symbol": sym, "months": 3, "endDate": cur_end})
        data = h.get("data") or []
        rows.extend(data)
        earliest = min((str(r.get("date")) for r in data), default=None)
        nxt = h.get("next_end_date")
        if not nxt or not earliest or earliest <= since.isoformat():
            break
        cur_end = nxt
    return rows


async def _one_symbol(session, sem, sym: str, quote: Optional[dict], ref_d: date,
                      official: Optional[dict]) -> Optional[dict]:
    """Full Darvas record from the MCP. 52-week values come from NSE's official quote when
    available; otherwise they are rebuilt from history adjusted for splits/bonus issues."""
    async with sem:
        try:
            # Corporate actions: without them an unadjusted history can't be trusted.
            actions, actions_known = [], True
            try:
                ca = await _call(session, "get_corporate_actions", {
                    "symbol": sym,
                    "fromDate": (ref_d - timedelta(days=400)).isoformat(),
                    "toDate": ref_d.isoformat()})
                actions = parse_actions(ca.get("actions"))
            except Exception as exc:
                _note(exc)
                actions_known = False
            if official is None and not actions_known:
                return None

            mon, fri = prev_week_bounds(ref_d)
            need_full = official is None
            since = window_start(ref_d) - timedelta(days=7) if need_full else mon - timedelta(days=3)
            rows = await _history(session, sym, ref_d, since, 6 if need_full else 1)
            if not rows:
                return None
            latest = max(d for d in (pd.to_datetime(r.get("date")).date() for r in rows))

            if official:
                w = {k: official[k] for k in ("week52_high", "week52_high_date", "week52_low", "week52_low_date")}
                w52_source = "NSE quote API"
            else:
                w = adjusted_extremes(rows, actions, latest)
                if not w or w["rows_used"] < 150:        # too little history to trust
                    return None
                w52_source = "NSE MCP history (adjusted)"

            price = prev = None
            if quote:
                price, prev = _f(quote.get("close")), _f(quote.get("prev_close"))
            if price is None:
                last_row = max(rows, key=lambda r: pd.to_datetime(r.get("date")))
                price = _f(last_row.get("close"))
            if price is None:
                return None
            session_d = _iso(quote.get("date")) if quote else latest.isoformat()
            if prev:
                # on an ex-date the exchange's raw previous close is pre-split: bring it to today's basis
                prev = prev * adjust_factor(latest - timedelta(days=1), actions)
            pct = round((price - prev) / prev * 100, 2) if prev and prev > 0 else None

            pw = adjusted_period_high(rows, actions, mon, fri)
            return {
                "current_price":          round(price, 2),
                "prev_close":             round(prev, 2) if prev else None,
                "pct_change":             pct,
                "week52_low":             w["week52_low"],
                "week52_low_date":        w["week52_low_date"],
                "week52_high":            w["week52_high"],
                "week52_high_date":       w["week52_high_date"],
                "prev_week_high":         pw[0] if pw else None,
                "prev_week_high_date":    pw[1] if pw else None,
                "prev_week_high_rounded": math.ceil(pw[0]) if pw else None,
                "ref_date":               session_d,
                "w52_source":             w52_source,
            }
        except Exception as exc:
            _note(exc)
            return None


async def _run(symbols: List[str], ref_d: date, official: Dict[str, dict]) -> Dict[str, dict]:
    async with _open_session(BHAV_URL) as session:
        quotes = await _bulk_quotes(session, symbols)
        sem    = asyncio.Semaphore(_CONCURRENCY)
        rows   = await asyncio.gather(*[
            _one_symbol(session, sem, s, quotes.get(s.upper()), ref_d, official.get(s.upper()))
            for s in symbols
        ])
    return {s: r for s, r in zip(symbols, rows) if r}


def fetch_darvas_bundle(symbols: List[str], ref_d: Optional[date] = None,
                        official: Optional[Dict[str, dict]] = None) -> Dict[str, dict]:
    """Blocking helper. Never raises; returns {} when the MCP is unavailable.

    `official` is {symbol: NSE quote-API 52-week dict} (see nse_quote.fetch_official_52w);
    symbols without an entry get adjusted-history 52-week values instead.
    """
    ref_d = ref_d or today_ist()
    off   = {k.upper(): v for k, v in (official or {}).items()}
    box: Dict[str, dict] = {}

    def _worker():
        try:
            box.update(asyncio.run(asyncio.wait_for(_run(list(symbols), ref_d, off), _TIMEOUT_S)))
        except BaseException as exc:
            _note(exc)

    with _MCP_LOCK:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(_TIMEOUT_S + 10)
    return dict(box)


async def _quotes_run(symbols: List[str]) -> Dict[str, dict]:
    async with _open_session(BHAV_URL) as session:
        return await _bulk_quotes(session, symbols)


def fetch_last_session_quotes(symbols: List[str], timeout: float = 60.0) -> Dict[str, dict]:
    """{SYMBOL: official OHLCV quote of the latest completed NSE session}. Never raises.

    Each quote is {symbol, open, high, low, close, prev_close, pct_change, volume, date}.
    Symbols the MCP cannot answer are simply absent.
    """
    syms = list(dict.fromkeys(str(x).strip().upper() for x in symbols if x))
    box: Dict[str, dict] = {}
    if not syms:
        return box

    def _worker():
        try:
            box.update(asyncio.run(asyncio.wait_for(_quotes_run(syms), timeout)))
        except BaseException as exc:
            _note(exc)

    with _MCP_LOCK:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout + 10)
    return dict(box)


async def _recent_run(symbols: List[str], end: date, months: int, concurrency: int) -> Dict[str, List[dict]]:
    async with _open_session(BHAV_URL) as session:
        sem = asyncio.Semaphore(concurrency)

        async def one(sym: str):
            async with sem:
                try:
                    h = await _call(session, "get_stock_history",
                                    {"symbol": sym, "months": months, "endDate": end.isoformat()})
                    return sym, (h.get("data") or [])
                except Exception as exc:
                    _note(exc)
                    return sym, None

        pairs = await asyncio.gather(*[one(s) for s in symbols])
    return {s: rows for s, rows in pairs if rows}


def rows_to_ohlc(rows: List[dict]) -> "pd.DataFrame":
    """MCP history rows -> DataFrame(Open, High, Low, Close, Volume) indexed by session date, oldest first."""
    recs = []
    for r in rows or []:
        d = _iso(r.get("date"))
        o, h, lo, c = (_f(r.get(k)) for k in ("open", "high", "low", "close"))
        if d and None not in (o, h, lo, c):
            recs.append({"Date": pd.Timestamp(d), "Open": o, "High": h, "Low": lo, "Close": c,
                         "Volume": _f(r.get("volume")) or 0.0})
    if not recs:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
    df = pd.DataFrame(recs).drop_duplicates("Date", keep="last").set_index("Date").sort_index()
    from src.data.price_adjust import repair_unadjusted     # a split NSE's action feed does not list (PSUBANK 10:1)
    return repair_unadjusted(df)[0]


def fetch_recent_ohlc(symbols: List[str], end: Optional[date] = None, months: int = 1,
                      concurrency: int = 6, timeout: float = 240.0) -> Dict[str, "pd.DataFrame"]:
    """{SYMBOL: DataFrame(Open, High, Low, Close, Volume)} of NSE's official, unadjusted daily candles up to `end`
    (about 22 sessions for months=1). One MCP session serves every symbol (~20-35 symbols/second). Never raises;
    symbols the MCP does not know are simply absent."""
    syms = list(dict.fromkeys(str(x).strip().upper() for x in symbols if x))
    end = end or today_ist()
    box: Dict[str, List[dict]] = {}
    if not syms:
        return {}

    def _worker():
        try:
            box.update(asyncio.run(asyncio.wait_for(_recent_run(syms, end, months, concurrency), timeout)))
        except BaseException as exc:
            _note(exc)

    with _MCP_LOCK:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout + 10)
    out = {}
    for sym, rows in dict(box).items():
        df = rows_to_ohlc(rows)
        if not df.empty:
            out[sym] = df
    return out


async def _history_run(symbols: List[str], end: date, days: int, concurrency: int) -> Dict[str, List[dict]]:
    """Daily rows back `days` calendar days from `end` (3-month requests, chained) plus each symbol's split / bonus
    actions, in ONE MCP session. Rows come back already adjusted for those actions."""
    since = end - timedelta(days=days)
    async with _open_session(BHAV_URL) as session:
        sem = asyncio.Semaphore(concurrency)

        async def one(sym: str):
            async with sem:
                rows, cur_end = [], end.isoformat()
                for n in range(days // 80 + 2):                   # newest 3-month chunk first
                    try:
                        h = await _call(session, "get_stock_history", {"symbol": sym, "months": 3, "endDate": cur_end})
                    except Exception as exc:
                        if n == 0:
                            _note(exc)
                            return sym, None
                        break                                    # chunks before the listing date: keep what we have
                    data = h.get("data") or []
                    rows.extend(data)
                    earliest = min((str(r.get("date")) for r in data), default=None)
                    nxt = h.get("next_end_date")
                    if not nxt or not earliest or earliest <= since.isoformat():
                        break
                    cur_end = nxt
                actions: list = []
                try:
                    ca = await _call(session, "get_corporate_actions", {
                        "symbol": sym, "fromDate": since.isoformat(), "toDate": end.isoformat()})
                    actions = parse_actions(ca.get("actions"))
                except Exception as exc:
                    _note(exc)                                   # unadjusted history is still better than none
                if actions:
                    adj = []
                    for r in rows:
                        d = _iso(r.get("date"))
                        f = adjust_factor(date.fromisoformat(d), actions) if d else 1.0
                        adj.append({**r, **{k: (_f(r.get(k)) * f if _f(r.get(k)) is not None else None)
                                            for k in ("open", "high", "low", "close")}})
                    rows = adj
                return sym, rows

        pairs = await asyncio.gather(*[one(s) for s in symbols])
    return {s: rows for s, rows in pairs if rows}


def fetch_history_ohlc(symbols: List[str], end: Optional[date] = None, days: int = 460,
                       concurrency: int = 6, timeout: float = 300.0) -> Dict[str, "pd.DataFrame"]:
    """{SYMBOL: DataFrame(Open, High, Low, Close, Volume)} of NSE's official daily candles for the last `days` calendar
    days up to `end`, adjusted for splits / bonus issues (what the Heikin-Ashi EMAs need). Never raises; symbols the
    MCP does not know or did not answer are simply absent."""
    syms = list(dict.fromkeys(str(x).strip().upper() for x in symbols if x))
    end = end or today_ist()
    box: Dict[str, List[dict]] = {}
    if not syms:
        return {}

    def _worker():
        try:
            box.update(asyncio.run(asyncio.wait_for(_history_run(syms, end, days, concurrency), timeout)))
        except BaseException as exc:
            _note(exc)

    with _MCP_LOCK:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout + 10)
    out = {}
    for sym, rows in dict(box).items():
        df = rows_to_ohlc(rows)
        if not df.empty:
            out[sym] = df
    return out


async def _actions_run(symbols: List[str], ref_d: date) -> Dict[str, list]:
    out: Dict[str, list] = {}
    async with _open_session(BHAV_URL) as session:
        sem = asyncio.Semaphore(_CONCURRENCY)

        async def one(sym: str):
            async with sem:
                try:
                    ca = await _call(session, "get_corporate_actions", {
                        "symbol": sym,
                        "fromDate": (ref_d - timedelta(days=400)).isoformat(),
                        "toDate": ref_d.isoformat()})
                    out[sym.upper()] = parse_actions(ca.get("actions"))
                except Exception as exc:
                    _note(exc)

        await asyncio.gather(*[one(s) for s in symbols])
    return out


def fetch_price_actions(symbols: List[str], ref_d: date) -> Dict[str, list]:
    """{symbol: [(ex_date, factor), ...]} of split/bonus actions up to ref_d. Never raises;
    symbols whose lookup failed are simply absent."""
    box: Dict[str, list] = {}

    def _worker():
        try:
            box.update(asyncio.run(asyncio.wait_for(_actions_run(list(symbols), ref_d), _TIMEOUT_S)))
        except BaseException as exc:
            _note(exc)

    with _MCP_LOCK:
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(_TIMEOUT_S + 10)
    return dict(box)


def diagnose(symbol: str = "RELIANCE") -> str:
    """One-line health check of the NSE MCP from the machine this runs on."""
    global LAST_ERROR
    LAST_ERROR = ""
    from src.data.nse_quote import fetch_official_52w
    off = fetch_official_52w([symbol])
    ok = fetch_darvas_bundle([symbol], official=off)
    return (f"NSE MCP {'OK' if ok else 'FAILED'} / official quote API {'OK' if off else 'FAILED'} for {symbol}"
            + (f" — {LAST_ERROR}" if LAST_ERROR else ""))
