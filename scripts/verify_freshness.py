"""Data-quality check: every saved scan's Trading Day vs NSE's latest completed session.

A scan whose records are mostly dated before the latest NSE session is stale (this is how the
"ALL ETF STRATEGY" tab once showed Wednesday's date on Friday morning). Prints one line per scan
and exits non-zero, so the scheduled GitHub run fails and notifies instead of serving stale data.

Run:  python scripts/verify_freshness.py
"""
import json
import os
import sys
import time
from collections import Counter
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# scan types whose rows carry a "ref_date" (the Trading Day shown in the app)
SCAN_TYPES = (
    "etf_dma", "reverse_db", "daily_dukaan", "ll_etf", "eff", "etf_magic_sip",
    "dma", "ema", "guru_buy", "smc", "rsi_stock", "rsi_etf",
    "darvas", "darvas_nn50", "khazana", "gold_silver", "bullish_candle", "heikin_ashi",
)


def majority_date(rows) -> str:
    """Most common ref_date among usable rows ('' when there is none)."""
    days = Counter(str(r.get("ref_date"))[:10] for r in rows
                   if isinstance(r, dict) and not r.get("error") and r.get("ref_date"))
    return days.most_common(1)[0][0] if days else ""


def is_stale(trading_day: str, latest_session: date) -> bool:
    return bool(trading_day) and trading_day < latest_session.isoformat()


def rows_behind(rows, bar_for) -> list:
    """Symbols whose saved Trading Day is older than that symbol's own official last session.

    This catches the minority a majority vote hides (a failed symbol that kept yesterday's row).
    A thinly traded ETF that really did not trade on the latest session has an older official
    date too, so it is not flagged.
    """
    behind = []
    for r in rows:
        if not isinstance(r, dict) or r.get("error") or not r.get("ref_date") or not r.get("symbol"):
            continue
        bar = bar_for(str(r["symbol"]))
        if bar and str(r["ref_date"])[:10] < str(bar["date"])[:10]:
            behind.append(f'{r["symbol"]} ({str(r["ref_date"])[:10]} < {str(bar["date"])[:10]})')
    return behind


# scans that show a "previous week high": which saved field holds its date
PREV_WEEK_FIELDS = {
    "darvas": "prev_week_high_date", "darvas_nn50": "prev_week_high_date",
    "khazana": "prev_week_high_date", "gold_silver": "prev_week_high_date",
    "reit": "Prev Wk High Date",
}


def outside_week(rows, field, mon: date, fri: date) -> list:
    """Symbols whose saved previous-week-high date is not inside the expected Mon-Fri week
    (rows with no date at all are not flagged: a symbol may simply not have traded)."""
    bad = []
    for r in rows:
        if not isinstance(r, dict) or r.get("error") or not r.get(field):
            continue
        d = str(r[field])[:10]
        if not (mon.isoformat() <= d <= fri.isoformat()):
            bad.append(f'{r.get("symbol") or r.get("Symbol")} ({d})')
    return bad


def official_latest_session(get, tries: int = 4, wait: float = 20.0):
    """The latest completed NSE session date, asking again when the MCP errors (it does so in bursts).
    `get` is last_session.latest_session_date; a failed lookup is remembered briefly, so each retry
    first forgets it."""
    from src.data import last_session
    for n in range(tries):
        if n:
            time.sleep(wait)
            last_session._cache.clear()
        day = get()
        if day is not None:
            return day
        print(f"   official session date unavailable (try {n + 1}/{tries})")
    return None


def main() -> int:
    from config import config
    config.bootstrap()
    from src.database.db_manager import db, SHARED_PHONE
    from src.data import last_session
    from src.data.last_session import latest_session_date

    latest = official_latest_session(latest_session_date)
    if latest is None:
        print("::warning::Freshness check INCONCLUSIVE - NSE MCP did not return the latest session date")
        return 0
    print(f"Latest completed NSE session: {latest}")

    admin = config.ADMIN_PHONE or os.getenv("ADMIN_PHONE", "")
    owners = [("admin", admin), ("shared", SHARED_PHONE)] if admin else [("shared", SHARED_PHONE)]

    scans = []                                   # (scan_type, who, name, rows)
    for scan_type in tuple(SCAN_TYPES) + ("reit",):
        for who, phone in owners:
            sessions = db.get_scan_sessions(phone, limit=1, scan_type=scan_type)
            if sessions:
                scans.append((scan_type, who, sessions[0]["scan_name"], json.loads(sessions[0]["results_json"])))

    # one MCP session for every symbol of every scan: each row is checked against its own official date
    last_session.prefetch({str(r.get("symbol")).upper() for *_, rows in scans for r in rows
                           if isinstance(r, dict) and r.get("symbol")})

    from src.data.weeks import scan_week_bounds
    mon, fri = scan_week_bounds(None)
    print(f"Expected previous week: {mon} .. {fri}")

    stale = []
    for scan_type, who, name, rows in scans:
        if scan_type in PREV_WEEK_FIELDS:                      # previous-week-high must be from the right week
            off = outside_week(rows, PREV_WEEK_FIELDS[scan_type], mon, fri)
            print(f"[{scan_type:14}] {who:6} previous-week high dates: "
                  + (f"{len(off)} OUTSIDE {mon}..{fri}  STALE" if off else "all inside the expected week  ok"))
            if off:
                stale.append(f"{scan_type} ({who}): previous-week high outside {mon}..{fri} - {', '.join(off[:8])}")
        if scan_type == "reit":
            continue                                           # no ref_date / price rows to compare
        day = majority_date(rows)
        behind = rows_behind(rows, last_session.get_bar)
        flag = "STALE" if (is_stale(day, latest) or behind) else "ok"
        print(f"[{scan_type:14}] {who:6} '{name[:28]}': {len(rows):3} rows, Trading Day {day or '-'}  "
              f"{flag}" + (f"  ({len(behind)} row(s) behind their official session)" if behind else ""))
        if flag == "STALE":
            why = f"majority {day} < {latest}" if is_stale(day, latest) else f"{len(behind)} row(s) behind"
            stale.append(f"{scan_type} ({who}): {why}" + (f" - {', '.join(behind[:8])}" if behind else ""))

    if stale:
        for s in stale:
            print(f"::error::STALE scan - {s}")
        print(f"RESULT: {len(stale)} STALE SCAN(S)")
        return 1
    print("RESULT: ALL SCANS ARE ON THE LATEST NSE SESSION")
    return 0


if __name__ == "__main__":
    sys.exit(main())
