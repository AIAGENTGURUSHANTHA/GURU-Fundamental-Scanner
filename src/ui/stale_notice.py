"""Never show an out-of-date "Trading Day" without saying so.

`install_stale_notice()` wraps `DeltaGenerator.metric` once. Whenever a metric labelled "Trading Day..."
carries a date older than NSE's latest completed session (from the official NSE MCP, cached for 10 minutes
by `last_session`), a small caption under it says so and points at the Refresh button. Fails silent:
if the official date cannot be obtained, or anything goes wrong, the metric renders exactly as before.
"""
import re
from datetime import date
from typing import Any, Optional

_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def stale_message(label: Any, value: Any, latest: Optional[date]) -> Optional[str]:
    """The notice for a metric, or None when the metric is not a Trading Day or is current."""
    if latest is None or not str(label).strip().lower().startswith("trading day"):
        return None
    v = str(value).strip()
    if not _ISO.match(v) or v >= latest.isoformat():
        return None
    return (f"⚠️ Older than NSE's latest session ({latest.isoformat()}). Click 🔄 Refresh, "
            f"unless you picked an earlier Reference Date.")


def install_stale_notice() -> None:
    from streamlit.delta_generator import DeltaGenerator
    original = DeltaGenerator.metric
    if getattr(original, "_stale_notice_wrapper", False):
        return

    def metric(self, label, value, *args, **kwargs):
        out = original(self, label, value, *args, **kwargs)
        try:
            if str(label).strip().lower().startswith("trading day"):
                from src.data.last_session import latest_session_date
                msg = stale_message(label, value, latest_session_date())
                if msg:
                    self.caption(msg)
        except Exception:
            pass
        return out

    metric._stale_notice_wrapper = True
    DeltaGenerator.metric = metric
