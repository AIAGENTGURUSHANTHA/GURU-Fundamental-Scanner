"""Data-quality check: every saved scan's Trading Day vs NSE's latest completed session.

A scan whose records are mostly dated before the latest NSE session is stale (this is how the
"ALL ETF STRATEGY" tab once showed Wednesday's date on Friday morning). Prints one line per scan
and exits non-zero, so the scheduled GitHub run fails and notifies instead of serving stale data.

Run:  python scripts/verify_freshness.py
"""
import json
import os
import sys
from collections import Counter
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# scan types whose rows carry a "ref_date" (the Trading Day shown in the app)
SCAN_TYPES = (
    "etf_dma", "reverse_db", "daily_dukaan", "ll_etf", "eff", "etf_magic_sip",
    "dma", "ema", "guru_buy", "smc", "rsi_stock", "rsi_etf",
    "darvas", "darvas_nn50", "khazana", "gold_silver",
)


def majority_date(rows) -> str:
    """Most common ref_date among usable rows ('' when there is none)."""
    days = Counter(str(r.get("ref_date"))[:10] for r in rows
                   if isinstance(r, dict) and not r.get("error") and r.get("ref_date"))
    return days.most_common(1)[0][0] if days else ""


def is_stale(trading_day: str, latest_session: date) -> bool:
    return bool(trading_day) and trading_day < latest_session.isoformat()


def main() -> int:
    from config import config
    config.bootstrap()
    from src.database.db_manager import db, SHARED_PHONE
    from src.data.last_session import latest_session_date

    latest = latest_session_date()
    if latest is None:
        print("::warning::Freshness check INCONCLUSIVE - NSE MCP did not return the latest session date")
        return 0
    print(f"Latest completed NSE session: {latest}")

    admin = config.ADMIN_PHONE or os.getenv("ADMIN_PHONE", "")
    owners = [("admin", admin), ("shared", SHARED_PHONE)] if admin else [("shared", SHARED_PHONE)]
    stale = []
    for scan_type in SCAN_TYPES:
        for who, phone in owners:
            sessions = db.get_scan_sessions(phone, limit=1, scan_type=scan_type)
            if not sessions:
                continue
            rows = json.loads(sessions[0]["results_json"])
            day = majority_date(rows)
            flag = "STALE" if is_stale(day, latest) else "ok"
            print(f"[{scan_type:14}] {who:6} '{sessions[0]['scan_name'][:28]}': "
                  f"{len(rows):3} rows, Trading Day {day or '-'}  {flag}")
            if flag == "STALE":
                stale.append(f"{scan_type} ({who}): {day} < {latest}")

    if stale:
        for s in stale:
            print(f"::error::STALE scan - {s}")
        print(f"RESULT: {len(stale)} STALE SCAN(S)")
        return 1
    print("RESULT: ALL SCANS ARE ON THE LATEST NSE SESSION")
    return 0


if __name__ == "__main__":
    sys.exit(main())
