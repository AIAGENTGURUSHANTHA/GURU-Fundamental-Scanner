"""Official NSE 52-week high/low from NSE's own quote API.

These are the exact figures shown on nseindia.com: adjusted for splits/bonus issues,
with NSE's own 52-week window. They are the source of truth for the Darvas tabs; any
number we compute ourselves (MCP history, nsepython, Yahoo) is only a fallback.
"""
import concurrent.futures
import threading
import time
from datetime import datetime
from typing import Dict, Iterable, Optional
from urllib.parse import quote

import requests

_BASES  = ("www.nseindia.in", "www.nseindia.com")
_SERIES = ("EQ", "BE", "BZ", "SM", "ST")
_HDR = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
_local = threading.local()


def _f(v) -> Optional[float]:
    try:
        x = float(str(v).replace(",", ""))
        return x if x == x and x > 0 else None
    except (TypeError, ValueError):
        return None


def _iso(raw) -> Optional[str]:
    """'09-Dec-2026 00:00:00' -> '2026-12-09'."""
    if not raw:
        return None
    s = str(raw).strip().split(" ")[0]
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.title(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _session(base: str) -> requests.Session:
    cache = getattr(_local, "sessions", None)
    if cache is None:
        cache = _local.sessions = {}
    s = cache.get(base)
    if s is None:
        s = requests.Session()
        try:
            s.get(f"https://{base}", headers=_HDR, timeout=6)
        except Exception:
            pass
        cache[base] = s
    return s


def fetch_one(symbol: str) -> Optional[dict]:
    """Official 52-week figures for one equity symbol, or None when unavailable."""
    sym = symbol.strip().upper()
    for base in _BASES:
        s = _session(base)
        for series in _SERIES:
            try:
                r = s.get(
                    f"https://{base}/api/NextApi/apiClient/GetQuoteApi"
                    f"?functionName=getSymbolData&marketType=N&series={series}&symbol={quote(sym, safe='')}",
                    headers={**_HDR, "Referer": f"https://{base}/"}, timeout=8,
                )
                if r.status_code in (401, 403):
                    break                                  # blocked on this host -> try the other
                if r.status_code != 200:
                    continue
                eq = (r.json().get("equityResponse") or [{}])[0]
                pi = eq.get("priceInfo") or {}
                hi, lo = _f(pi.get("yearHigh")), _f(pi.get("yearLow"))
                hd, ld = _iso(pi.get("yearHightDt")), _iso(pi.get("yearLowDt"))
                if hi and lo and hd and ld:
                    return {
                        "week52_high": round(hi, 2), "week52_high_date": hd,
                        "week52_low":  round(lo, 2), "week52_low_date":  ld,
                        "trade_date":  _iso(eq.get("lastUpdateTime")),
                    }
            except Exception:
                continue
    return None


def fetch_official_52w(symbols: Iterable[str], workers: int = 6) -> Dict[str, dict]:
    """{symbol: official 52-week dict} for every symbol NSE could answer. Never raises."""
    syms = list(dict.fromkeys(s.strip().upper() for s in symbols if s))
    out: Dict[str, dict] = {}
    for pause in (0, 3, 8):                       # NSE throttles bursts: retry the ones it skipped
        todo = [s for s in syms if s not in out]
        if not todo:
            break
        if pause:
            time.sleep(pause)
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                for sym, res in zip(todo, ex.map(fetch_one, todo)):
                    if res:
                        out[sym] = res
        except Exception:
            pass
    return out


def apply_official(rec: dict, off: Optional[dict]) -> bool:
    """Overwrite a Darvas record's 52-week fields (and zone) with the official values."""
    if not off:
        return False
    rec["week52_high"], rec["week52_high_date"] = off["week52_high"], off["week52_high_date"]
    rec["week52_low"],  rec["week52_low_date"]  = off["week52_low"],  off["week52_low_date"]
    rec["zone"] = "🟢 Green" if off["week52_low_date"] > off["week52_high_date"] else "🔴 Red"
    rec["w52_source"] = "NSE quote API"
    return True
