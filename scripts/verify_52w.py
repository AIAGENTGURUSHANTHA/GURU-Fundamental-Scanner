"""Data-quality check: saved Darvas rows vs NSE's official 52-week figures.

Compares the admin's latest NIFTY50 / NIFTYNEXT50 Darvas scans (as stored in the DB, i.e.
what users see) with NSE's own quote API. Prints every mismatch and exits non-zero so the
scheduled GitHub run fails (and notifies) instead of silently serving wrong numbers.

Run:  python scripts/verify_52w.py
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SCAN_TYPES = ("darvas", "darvas_nn50", "khazana", "gold_silver")
TOLERANCE  = 0.011          # rupees: official figures are 2-decimal


def check(rows, official):
    """Return (n_compared, [problem strings]) for saved rows vs official dict."""
    problems, compared = [], 0
    for r in rows:
        sym = (r.get("symbol") or "").upper()
        off = official.get(sym)
        if not sym or r.get("error") or not off:
            continue
        compared += 1
        diffs = []
        for k in ("week52_high", "week52_low"):
            if r.get(k) is None or abs(float(r[k]) - off[k]) > TOLERANCE:
                diffs.append(f"{k} saved {r.get(k)} vs NSE {off[k]}")
        for k in ("week52_high_date", "week52_low_date"):
            if str(r.get(k)) != off[k]:
                diffs.append(f"{k} saved {r.get(k)} vs NSE {off[k]}")
        if diffs:
            problems.append(f"{sym}: " + "; ".join(diffs))
    return compared, problems


def main() -> int:
    from config import config
    config.bootstrap()
    from src.database.db_manager import db
    from src.data.nse_quote import fetch_official_52w

    admin = config.ADMIN_PHONE or os.getenv("ADMIN_PHONE", "")
    if not admin:
        print("ADMIN_PHONE not set — cannot select the scans to verify")
        return 1

    total_problems = 0
    inconclusive: list = []
    for scan_type in SCAN_TYPES:
        sessions = db.get_scan_sessions(admin, limit=1, scan_type=scan_type)
        if not sessions:
            print(f"[{scan_type}] no saved scan — skipped")
            continue
        rows = json.loads(sessions[0]["results_json"])
        syms = [r.get("symbol") for r in rows if r.get("symbol")]
        official: dict = {}
        for attempt in range(1, 5):               # NSE throttles bursts: retry for the missing ones
            official.update(fetch_official_52w([s for s in syms if s.upper() not in official]))
            if len(official) >= len(set(s.upper() for s in syms)) * 0.9 or attempt == 4:
                break
            print(f"   [{scan_type}] NSE answered {len(official)}/{len(syms)} - waiting 45s and retrying")
            time.sleep(45)
        compared, problems = check(rows, official)
        print(f"[{scan_type}] '{sessions[0]['scan_name']}': {len(rows)} rows, "
              f"{len(official)} answered by NSE, {compared} compared, {len(problems)} mismatched")
        for p in problems:
            print("   MISMATCH", p)
        total_problems += len(problems)
        if rows and len(official) < len(rows) * 0.5:
            inconclusive.append(f"{scan_type}: NSE answered only {len(official)}/{len(rows)} symbols")

    for msg in inconclusive:                      # never claim "all match" when nothing was compared
        print(f"::warning::52-week check INCONCLUSIVE - {msg}")
    if total_problems:
        print(f"RESULT: {total_problems} MISMATCHES")
    elif inconclusive:
        print("RESULT: INCONCLUSIVE (no mismatches found, but NSE did not answer enough symbols to be sure)")
    else:
        print("RESULT: ALL 52-WEEK VALUES MATCH NSE")
    return 1 if total_problems else 0


if __name__ == "__main__":
    sys.exit(main())
