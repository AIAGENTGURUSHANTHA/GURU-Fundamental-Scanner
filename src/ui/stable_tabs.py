"""Keep the selected tab when the page re-runs.

Streamlit forgets which tab was open when the elements ABOVE the tabs change between two runs: a scan run shows a
"Scanning…" line / spinner above the results tabs, the next run (for example the one a row click triggers) does not,
so the tab group is rebuilt and snaps back to its first tab. A tab group that has a `key` is remembered by that key
instead of by its position, so it survives.

`install_stable_tabs()` wraps `st.tabs` once and gives every tab group that has no key one that is stable across
runs: the labels (their trailing "(12)" counts removed, because those change with the data) plus how many groups with
those labels came earlier in the run. Tab groups that already pass a `key` are left exactly as they are.
"""
import re
from typing import Dict, Sequence

_COUNT = re.compile(r"\s*\(\d+\)\s*$")
_counters: Dict[str, int] = {}
MIN_STREAMLIT = "1.55.0"        # st.tabs(key=...) exists from this version (requirements.txt pins it)
SUPPORTED = True                # False when the running Streamlit is older: tabs then jump back to the first one on a rerun


def keys_supported(tabs_fn=None) -> bool:
    """Does this Streamlit's st.tabs accept a `key`?"""
    import inspect
    import streamlit as st
    try:
        return "key" in inspect.signature(tabs_fn or st.tabs).parameters
    except (TypeError, ValueError):
        return False


def reset_counters() -> None:
    """Forget the per-run counters (called at the top of every script run)."""
    _counters.clear()


def stable_key(labels: Sequence[str]) -> str:
    base = "|".join(_COUNT.sub("", str(x)) for x in labels)
    _counters[base] = _counters.get(base, 0) + 1
    return f"_tabs_{base}_{_counters[base]}"


def install_stable_tabs() -> None:
    import streamlit as st
    reset_counters()
    if getattr(st.tabs, "_stable_tabs_wrapper", False):
        return
    global SUPPORTED
    inner = st.tabs
    SUPPORTED = keys_supported(inner)

    def tabs_with_key(tabs, *args, **kwargs):
        if not kwargs.get("key"):
            try:
                return inner(tabs, *args, **{**kwargs, "key": stable_key(list(tabs))})
            except TypeError:                                    # an older Streamlit without `key` on st.tabs
                pass
        return inner(tabs, *args, **kwargs)

    tabs_with_key._stable_tabs_wrapper = True
    st.tabs = tabs_with_key
