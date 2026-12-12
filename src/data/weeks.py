"""The ONE definition of "previous week" used by every strategy tab (Guru Magic NIFTY50 / NIFTYNEXT50 /
Tension Free / Gold and Silver, REIT & InvIT, and the nightly refresh).

Rule: the most recently COMPLETED Monday-Friday week as of the calendar day the scan is for.
  * Saturday / Sunday -> the week that just ended (Mon-Fri of THIS calendar week);
  * Monday - Friday   -> the calendar week before (Mon-Fri of LAST week).

`scan_week_bounds` keys the rule on the calendar day, not on the last trading day. A scan run on Saturday
(or on Monday before the open) has a Reference Date of Friday, but its "previous week" must still be the
week that just finished -- otherwise the table keeps showing the week before until Tuesday. A deliberately
chosen older Reference Date is evaluated as of that date.

Pure functions, no I/O: safe to import anywhere.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple

_IST = timezone(timedelta(hours=5, minutes=30))


def today_ist() -> date:
    return datetime.now(_IST).date()


def prev_weekday(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def prev_week_bounds(d: date) -> Tuple[date, date]:
    """(Monday, Friday) of the most recently completed trading week as of calendar day `d`."""
    this_mon = d - timedelta(days=d.weekday())
    if d.weekday() >= 5:                                   # weekend: this week just completed
        return this_mon, this_mon + timedelta(days=4)
    prev_mon = this_mon - timedelta(weeks=1)
    return prev_mon, prev_mon + timedelta(days=4)


def scan_week_bounds(ref_date: Optional[date] = None, today: Optional[date] = None) -> Tuple[date, date]:
    """Previous-week (Mon, Fri) for a scan with Reference Date `ref_date`.

    A Reference Date that is today or the latest session (>= the previous weekday of `today`) means "the
    current data", so the calendar day decides. An older, deliberately chosen date is judged as of itself.
    """
    today = today or today_ist()
    if ref_date is None or ref_date >= prev_weekday(today):
        return prev_week_bounds(today)
    return prev_week_bounds(ref_date)
