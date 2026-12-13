"""
GURU Fundamental Scanner — Main Streamlit Application
Run:  streamlit run app.py
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone, timedelta

# NSE runs on IST but cloud servers run UTC, which made every naive date.today() /
# datetime.now() a day behind until 05:30 IST. Pin the whole process to IST.
if hasattr(time, "tzset"):
    os.environ["TZ"] = "Asia/Kolkata"
    time.tzset()

# Indian Standard Time — used for all displayed timestamps
IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> datetime:
    """Current datetime in IST (works correctly on cloud servers running UTC)."""
    return datetime.now(IST)


def _today_ist():
    """Today's calendar date in IST (cloud servers run UTC, so date.today() lags by a day until 05:30 IST)."""
    return datetime.now(IST).date()
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))

import pandas as pd
import streamlit as st

# Bootstrap secrets from Streamlit Cloud (or .env locally) before anything else reads config
from config import config
config.bootstrap()

from src.auth.auth_manager import auth_manager
from src.data.aggregator import DataAggregator
from src.data.cache_manager import cache_manager
from src.data.models import StockData
from src.data import reit_invit_tracker as _nd
from src.database.db_manager import db, SHARED_PHONE as _SHARED_PHONE, SHARED_SCAN_NAME as _SHARED_SCAN_NAME
from src.data.investment_plan import tension_free_plan as _tf_plan
from src.ui.table_pinning import install_pinned_dataframe
install_pinned_dataframe()   # freeze the leading columns (through the price column) of every securities table
from src.data.weeks import scan_week_bounds as _scan_week_bounds
from src.ui.stock_links import install_stock_links
install_stock_links()        # click a row of any securities table -> NSE Chart / TradingView / Screener.in

from src.ui.stable_tabs import install_stable_tabs
install_stable_tabs()        # a tab group keeps the selected tab when the page re-runs (row click, refresh, ...)
from src.ui.stale_notice import install_stale_notice
install_stale_notice()       # a "Trading Day" older than NSE's latest session is flagged on screen
from src.ui.styles import get_theme_css
from src.utils.file_parser import FileParser


st.set_page_config(
    page_title=config.APP_NAME,
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
    menu_items={"About": f"**{config.APP_NAME}** v{config.VERSION}"},
)

# PWA / mobile meta tags — enables "Add to Home Screen" on Android & iPhone
st.markdown("""
<link rel="manifest" href="/app/static/manifest.json">
<link rel="apple-touch-icon" href="/app/static/icon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="GURU Scanner">
<meta name="mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#1f4e79">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=5">
""", unsafe_allow_html=True)


@st.cache_resource
def _get_aggregator() -> DataAggregator:
    """Cache the aggregator (and its scraper session) across Streamlit reruns.
    Without this, every rerun creates a fresh ScreenerScraper session which
    causes screener.in to rate-limit the server IP after a few page loads."""
    return DataAggregator()


_aggregator = _get_aggregator()
_parser = FileParser()


# ── Session token store (L1 memory cache + L2 SQLite — survives restarts) ────

@st.cache_resource
def _get_session_store() -> dict:
    """In-memory L1 cache for session tokens. Warmed from DB on first miss."""
    return {}


@st.cache_resource
def _start_midnight_scheduler() -> str:
    """Start one daemon thread that runs the daily data refresh at 05:30 AM IST.
    @st.cache_resource ensures it only starts once per server process lifetime."""
    import threading
    import time as _time

    def _worker() -> None:
        # Catch up if the daily run was missed (app asleep or redeployed at that time).
        # The last-run marker lives in the DB, so redeploys don't trigger repeat runs.
        try:
            from datetime import datetime as _dt0
            import pytz as _tz0
            from src.database.db_manager import db as _db0
            from scripts.midnight_refresh import refresh_due, run_refresh as _run0
            if refresh_due(_dt0.now(_tz0.timezone("Asia/Kolkata")),
                           _db0.get_system_setting("last_data_refresh_at") or ""):
                _run0()
        except Exception:
            pass
        while True:
            try:
                from datetime import datetime as _dt, timedelta as _td
                import pytz as _tz
                from scripts.midnight_refresh import REFRESH_HOUR, REFRESH_MINUTE, run_refresh
                now = _dt.now(_tz.timezone("Asia/Kolkata"))
                target = now.replace(hour=REFRESH_HOUR, minute=REFRESH_MINUTE, second=0, microsecond=0)
                if now >= target:            # today's slot already passed -> tomorrow's
                    target += _td(days=1)
                _time.sleep(max((target - now).total_seconds(), 60))
                run_refresh()
            except Exception:
                _time.sleep(300)   # on error wait 5 min then retry

    t = threading.Thread(target=_worker, daemon=True, name="midnight-refresh")
    t.start()
    return "midnight-scheduler-active"


def _create_session_token(user: dict) -> str:
    import secrets
    token = secrets.token_urlsafe(32)
    # Write to both memory cache and persistent DB
    _get_session_store()[token] = {"user": user, "ts": datetime.utcnow()}
    db.save_session_token(token, user["phone_number"])
    # Opportunistically remove expired tokens from DB
    try:
        db.cleanup_expired_sessions()
    except Exception:
        pass
    return token


def _get_session_user(token: str):
    # L1: memory cache (fast path)
    store = _get_session_store()
    entry = store.get(token)
    if entry:
        if (datetime.utcnow() - entry["ts"]).days > 30:
            store.pop(token, None)
        else:
            return entry["user"]
    # L2: SQLite (survives server restart / redeploy)
    try:
        phone = db.get_session_phone(token)
        if phone:
            user = db.get_user(phone)
            if user:
                # Warm L1 cache for subsequent requests
                store[token] = {"user": user, "ts": datetime.utcnow()}
                return user
    except Exception:
        pass
    return None


def _revoke_session_token(token: str) -> None:
    _get_session_store().pop(token, None)
    try:
        db.delete_session_token(token)
    except Exception:
        pass


# ── Browser-cookie helpers (persist login across hard reloads / new tabs) ─────

def _set_auth_cookie(token: str) -> None:
    """Write session token to a 30-day browser cookie."""
    import streamlit.components.v1 as _cv1
    _safe = token.replace('"', '').replace(';', '').replace(' ', '')
    _cv1.html(
        f'<script>document.cookie="guru_session={_safe};max-age=2592000;path=/;SameSite=Lax";</script>',
        height=0,
    )


def _clear_auth_cookie() -> None:
    """Delete the session cookie on logout."""
    import streamlit.components.v1 as _cv1
    _cv1.html(
        '<script>document.cookie="guru_session=;max-age=0;path=/;SameSite=Lax";</script>',
        height=0,
    )


def _restore_from_cookie() -> None:
    """
    If guru_session cookie exists but ?_s= is missing from the URL,
    redirect the parent window to add the token so _init() can restore the session.
    Called only when the user is not yet authenticated and no token is in the URL.
    """
    import streamlit.components.v1 as _cv1
    _cv1.html(
        """
        <script>
        try {
            var m = document.cookie.match(/(?:^|;)\\s*guru_session=([^;]+)/);
            if (m) {
                var tok = decodeURIComponent(m[1]);
                var p   = new URLSearchParams(window.parent.location.search);
                if (!p.get('_s')) {
                    p.set('_s', tok);
                    window.parent.location.replace(
                        window.parent.location.pathname + '?' + p.toString()
                    );
                }
            }
        } catch(e) {}
        </script>
        """,
        height=0,
    )


def _spinner_html(msg: str) -> str:
    """Return HTML for an inline circular spinner + message."""
    return (
        "<div style='display:flex;align-items:center;gap:0.6rem;"
        "padding:0.55rem 0.85rem;background:rgba(59,130,246,0.08);"
        "border-radius:8px;margin:0.1rem 0'>"
        "<div style='width:20px;height:20px;border:2.5px solid #cbd5e1;"
        "border-top-color:#3b82f6;border-radius:50%;"
        "animation:_guru_spin 0.7s linear infinite;flex-shrink:0'></div>"
        f"<span style='font-size:0.88rem;font-weight:500;color:#1d4ed8'>{msg}</span>"
        "</div>"
        "<style>@keyframes _guru_spin{to{transform:rotate(360deg)}}</style>"
    )


# ── Session defaults ──────────────────────────────────────────────────────────

def _init():
    # Auto-restore session from persisted query param (survives page refresh)
    _tok = st.query_params.get("_s", "")
    if _tok and not st.session_state.get("authenticated"):
        _stored = _get_session_user(_tok)
        if _stored:
            _db_user = db.get_user(_stored["phone_number"])
            if _db_user and _db_user.get("is_active"):
                st.session_state["authenticated"]              = True
                st.session_state["user"]                       = _db_user
            else:
                _revoke_session_token(_tok)
                _clear_auth_cookie()   # stale token — wipe cookie to stop redirect loop
                st.session_state["_skip_cookie_restore"] = True
                st.query_params.clear()
        else:
            _clear_auth_cookie()       # unrecognised token — wipe cookie to stop redirect loop
            st.session_state["_skip_cookie_restore"] = True  # block next run too (JS is async)
            st.query_params.clear()
    elif not _tok and not st.session_state.get("authenticated"):
        # Skip cookie restore when mid-login OR when we just cleared a stale cookie
        # (_restore_from_cookie does a hard browser navigation that kills the Streamlit session)
        if (not st.session_state.get("otp_sent")
                and not st.session_state.get("_skip_cookie_restore")):
            _restore_from_cookie()

    # Restore last active section from URL (survives browser refresh)
    _valid_sections = {
        "fundamentals", "technicals", "guru_smart_business",
        "base_price_screener", "rsi_screener", "turtle_trading",
        "etf_strategy", "nicolas_darvas", "khazana", "reverse_db", "bullish_candle", "heikin_ashi", "etf_shop", "reit_reference",
        "my_holdings", "paiso_ka_jungle", "admin",
    }
    _qsec = st.query_params.get("_p", "")
    if _qsec in _valid_sections and "section" not in st.session_state:
        st.session_state["section"] = _qsec

    defaults = {
        "authenticated": False,
        "user": None,
        "dark_mode": False,
        "page": "dashboard",
        "section": "nicolas_darvas",
        "otp_sent": False,
        "dev_otp": None,
        "phone_input": "",
        # Fundamentals
        "stock_data": [],
        "active_scan_name": None,
        "last_fetched_at": None,
        "last_scan_symbols": [],
        "_do_refresh": False,
        # DMA / Technicals
        "dma_data": [],
        "dma_last_fetched_at": None,
        "dma_last_scan_symbols": [],
        "dma_do_refresh": False,
        "dma_active_scan_name": None,
        "dma_ref_date": None,
        # EMA / Technicals
        "ema_data": [],
        "ema_last_fetched_at": None,
        "ema_last_scan_symbols": [],
        "ema_do_refresh": False,
        "ema_active_scan_name": None,
        "ema_ref_date": None,
        # GURU BUY / Technicals
        "guru_data": [],
        "guru_last_fetched_at": None,
        "guru_last_scan_symbols": [],
        "guru_do_refresh": False,
        "guru_active_scan_name": None,
        "guru_ref_date": None,
        # SMC Premium/Discount Zones / Technicals
        "smc_data": [],
        "smc_last_fetched_at": None,
        "smc_last_scan_symbols": [],
        "smc_do_refresh": False,
        "smc_active_scan_name": None,
        "smc_ref_date": None,
        "smc_alert_stocks": [],   # stocks in Discount zone with Bullish FVG → MUST BUY signal
        # Daily Dukaan / GURU SMART BUSINESS
        "dd_data": [],
        "dd_last_fetched_at": None,
        "dd_last_scan_symbols": [],
        "dd_do_refresh": False,
        "dd_active_scan_name": None,
        "dd_ref_date": None,
        # 20DMA ETF SHOP DAILY
        "etf_dma_data": [],
        "etf_dma_last_fetched_at": None,
        "etf_dma_last_scan_symbols": [],
        "etf_dma_do_refresh": False,
        "etf_dma_active_scan_name": None,
        "etf_dma_ref_date": None,
        # ETF Analysis
        "etf_live_data": [],          # List[ETFLiveData] from NSE API
        "etf_live_fetched_at": None,
        "etf_live_summary": None,     # ETFMarketSummary
        "etf_ema_data": [],           # List[EMAData] for selected ETFs
        "etf_ema_last_fetched_at": None,
        "etf_ema_last_scan_symbols": [],
        "etf_ema_do_refresh": False,
        "etf_ema_active_scan_name": None,
        "etf_ema_ref_date": None,
        # Life Long ETFs
        "ll_etf_data": [],
        "ll_etf_last_fetched_at": None,
        "ll_etf_last_scan_symbols": [],
        "ll_etf_do_refresh": False,
        "ll_etf_active_scan_name": None,
        "ll_etf_ref_date": None,
        # Eshwarana Fruit Forest
        "eff_data": [],
        "eff_last_fetched_at": None,
        "eff_last_scan_symbols": [],
        "eff_do_refresh": False,
        "eff_active_scan_name": None,
        "eff_ref_date": None,
        # RSI Screener — Stocks
        "rsi_stock_data": [],
        "rsi_stock_last_fetched_at": None,
        "rsi_stock_last_scan_symbols": [],
        "rsi_stock_do_refresh": False,
        "rsi_stock_active_scan_name": None,
        "rsi_stock_ref_date": None,
        # RSI Screener — ETFs
        "rsi_etf_data": [],
        "rsi_etf_last_fetched_at": None,
        "rsi_etf_last_scan_symbols": [],
        "rsi_etf_do_refresh": False,
        "rsi_etf_active_scan_name": None,
        "rsi_etf_ref_date": None,
        # Base Price Screener
        "bps_stock_data": [],
        "bps_stock_last_fetched_at": None,
        "bps_stock_last_scan_symbols": [],
        "bps_stock_do_refresh": False,
        "bps_stock_active_scan_name": None,
        "bps_etf_data": [],
        "bps_etf_last_fetched_at": None,
        "bps_etf_last_scan_symbols": [],
        "bps_etf_do_refresh": False,
        "bps_etf_active_scan_name": None,
        # Turtle Trading
        "tt_data": [],
        "tt_last_fetched_at": None,
        "tt_last_scan_symbols": [],
        "tt_do_refresh": False,
        "tt_active_scan_name": None,
        "tt_ref_date": None,
        # GURU Magic BOX
        "darvas_data": [],
        "darvas_last_fetched_at": None,
        "darvas_last_scan_symbols": [],
        "darvas_do_refresh": False,
        "darvas_active_scan_name": None,
        "darvas_ref_date": None,
        # Long Term Holding Stocks Analysis
        "ltha_data": [],
        "ltha_last_fetched_at": None,
        "ltha_last_scan_symbols": [],
        "ltha_do_refresh": False,
        "ltha_active_scan_name": None,
        "ltha_ref_date": None,
        "ltha_screener_username": "",
        "ltha_screener_password": "",
        "ltha_screener_logged_in": False,
        # Long Term Holding Stocks Analysis — 52W NSE data for top 20
        "ltha_52w_data": {},
        "ltha_do_top20": False,
        "ltha_top20_fetched": False,
        # Valuation Stocks Analysis
        "valuation_data": [],
        "valuation_last_fetched_at": None,
        "valuation_last_scan_symbols": [],
        "valuation_do_refresh": False,
        "valuation_active_scan_name": None,
        "valuation_ref_date": None,
        "valuation_screener_username": "",
        "valuation_screener_password": "",
        "valuation_screener_logged_in": False,
        # My Holdings
        "holdings_active_tab": "equity",
        "holdings_edit_id": None,
        "holdings_sell_buy_id": None,
        "holdings_live_prices": {},    # {symbol: price} refreshed on demand
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

    # ── 10 PM nightly scheduled refresh ──────────────────────────────────────
    # After market close, any authenticated user's first page load past 22:00 IST
    # triggers a full data refresh. The DB gate ensures it fires only once per day
    # across all sessions. Per-session flag avoids repeated DB checks on reruns.
    _now_ist = datetime.now(IST)
    if (st.session_state.get("authenticated")
            and _now_ist.hour >= 22
            and st.session_state.get("_sched_check_date") != _now_ist.strftime("%Y-%m-%d")):
        st.session_state["_sched_check_date"] = _now_ist.strftime("%Y-%m-%d")
        if _check_scheduled_refresh():
            for _rk in [
                "_do_refresh", "dma_do_refresh", "ema_do_refresh", "guru_do_refresh",
                "smc_do_refresh", "dd_do_refresh", "etf_dma_do_refresh", "etf_ema_do_refresh",
                "ll_etf_do_refresh", "eff_do_refresh",
                "rsi_stock_do_refresh", "rsi_etf_do_refresh",
                "bps_stock_do_refresh", "bps_etf_do_refresh", "tt_do_refresh",
                "darvas_do_refresh", "bullish_candle_do_refresh", "heikin_ashi_do_refresh", "etf_shop_do_refresh",
            ]:
                st.session_state[_rk] = True

    # ── Auto-create admin on first run (cloud deployment) ─────────────────
    if not st.session_state.get("_admin_checked"):
        st.session_state["_admin_checked"] = True
        admin_phone = config.ADMIN_PHONE
        if admin_phone:
            existing = db.get_user(admin_phone)
            if not existing:
                db.add_user(admin_phone, is_active=True, is_admin=True, added_by="auto-setup")
            elif not existing.get("is_admin"):
                db.update_user(admin_phone, is_admin=True, is_active=True)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _chg_color(pct):
    if pct is None:
        return "#888"
    return "#16a34a" if pct >= 0 else "#dc2626"


def _chg_arrow(pct):
    if pct is None:
        return ""
    return "▲" if pct >= 0 else "▼"


def _is_market_open() -> bool:
    """True when the current IST time is within NSE normal market hours (Mon–Fri, 09:15–15:30)."""
    now = datetime.now(IST)
    if now.weekday() >= 5:                              # Saturday / Sunday
        return False
    start = now.replace(hour=9,  minute=15, second=0, microsecond=0)
    end   = now.replace(hour=15, minute=30, second=0, microsecond=0)
    return start <= now <= end


def _live_btn(tab_prefix: str, refresh_key: str, btn_key: str) -> None:
    """
    Render a 📡 Live button for any tab.
    - During market hours (09:15–15:30 IST): green primary button, fetches real-time prices.
    - Outside market hours: secondary button, fetches the latest official NSE close.

    Sets _live_pending_<tab_prefix> so the render function can apply today's date
    to the date picker BEFORE the widget is instantiated on the next run, avoiding
    StreamlitWidgetAlreadyInstantiatedError.
    """
    market_open = _is_market_open()
    if st.button(
        "📡 Live",
        key=btn_key,
        use_container_width=True,
        type="primary" if market_open else "secondary",
        help=(
            "🟢 Market OPEN — fetches real-time NSE prices for all loaded symbols."
            if market_open
            else "⏸ Market closed — fetches the latest official NSE close price."
        ),
    ):
        st.session_state[f"_live_pending_{tab_prefix}"] = True
        st.session_state[refresh_key] = True
        st.rerun()


_NSE_IN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def _nse_in_session():
    """Create a requests.Session with fresh cookies from nseindia.in."""
    import requests as _req
    s = _req.Session()
    try:
        s.get("https://www.nseindia.in", headers=_NSE_IN_HEADERS, timeout=10)
    except Exception:
        pass
    return s


def _expected_session_by_clock() -> date:
    """The NSE session date that should already be available from the exchange right now (IST):
    today once the 15:30 close has passed on a weekday, otherwise the previous weekday."""
    now = datetime.now(IST)
    d = now.date()
    if d.weekday() < 5 and (now.hour, now.minute) >= (15, 30):
        return d
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _price_date(v: dict):
    """Session date of a price record's NSE timestamp ('10-Dec-2026 15:30:00'), or None."""
    t = str((v or {}).get("time") or "").strip()
    for fmt, n in (("%d-%b-%Y %H:%M:%S", 20), ("%d-%b-%Y", 11)):
        try:
            return datetime.strptime(t[:n], fmt).date()
        except ValueError:
            continue
    return None


def _official_closes(symbols: list) -> dict:
    """{symbol: {"price","time","prev_close"}} from the official NSE MCP (latest completed session).
    The same source the nightly refresh and the stale-history guard use, so every tab agrees."""
    from src.data import last_session
    last_session.prefetch(symbols, force=True)
    out = {}
    for sym in symbols:
        b = last_session.get_bar(sym)
        if b and b.get("close"):
            out[sym] = {
                "price":      round(float(b["close"]), 2),
                "time":       datetime.fromisoformat(str(b["date"])[:10]).strftime("%d-%b-%Y") + " 15:30:00",
                "prev_close": round(float(b["prev_close"]), 2) if b.get("prev_close") else None,
                "source":     "NSE MCP",
            }
    return out


def _fetch_nse_live_prices_bulk(symbols: list) -> dict:
    """NSE prices for `symbols`, uniform across the whole app: {symbol: {"price","time","prev_close"}}.

    1. The official NSE MCP close of the latest completed session. When it is as recent as the
       clock says it should be (and the market is closed) it is used as is: one call, no scraping.
    2. Everything else -- live quotes during market hours, or the minutes after the close before
       the MCP publishes -- goes through the scraping layers below. Per symbol the record with
       the later session date wins, so the MCP can never make a price older than before.
    """
    syms = list(dict.fromkeys(str(x).strip().upper() for x in symbols if x))
    if not syms:
        return {}
    market_open = _is_market_open()
    try:
        official = _official_closes(syms)
    except Exception:
        official = {}
    expected = _expected_session_by_clock()
    out = {s: v for s, v in official.items()
           if not market_open and (_price_date(v) or date.min) >= expected}
    rest = [s for s in syms if s not in out]
    if rest:
        for s, v in _fetch_nse_prices_scraped(rest).items():
            m = official.get(s)
            if m and (_price_date(v) or date.min) < (_price_date(m) or date.min):
                out[s] = m
            else:
                out[s] = v
        for s, m in official.items():
            out.setdefault(s, m)
    return out


def _fetch_nse_prices_scraped(symbols: list) -> dict:
    """
    Fetch live prices from NSE India only — no yfinance fallback.
    Four parallel layers:
      1. GetQuoteApi series=EQ / no-series  (equity stocks & some ETFs)
      2. nsepython nse_eq()                  (NSE equity-quote page)
      3. NSE /api/etf                        (bulk ETF endpoint — single request)
      4. NSE /api/quote-equity               (direct quote for still-missing symbols)
    Returns {symbol: {"price": float, "time": str, "prev_close": float|None}}.
    """
    import threading
    out: dict = {}
    _lock = threading.Lock()

    # ── Layer 1: Parallel NSE GetQuoteApi (series=EQ, nseindia.in) ──────────────
    try:
        sess = _nse_in_session()

        def _parse_get_quote(j: dict) -> tuple:
            eq = j.get("equityResponse", [{}])
            if not eq:
                return None, "", None
            r     = eq[0]
            order = r.get("orderBook", {}) or {}
            trade = r.get("tradeInfo", {}) or {}
            price = order.get("lastPrice") or trade.get("lastPrice")
            ts    = r.get("lastUpdateTime", "") or ""
            pc_raw = (trade.get("previousPrice") or trade.get("previousClose")
                      or order.get("previousClose") or r.get("previousPrice")
                      or (r.get("priceInfo") or {}).get("previousClose"))
            try:
                prev_c = round(float(str(pc_raw).replace(",", "")), 2) if pc_raw else None
            except Exception:
                prev_c = None
            return price, ts, prev_c

        def _l1_fetch(sym: str) -> None:
            for _url in (
                f"https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
                f"?functionName=getSymbolData&marketType=N&series=EQ&symbol={sym}",
                f"https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
                f"?functionName=getSymbolData&marketType=N&symbol={sym}",
            ):
                try:
                    resp = sess.get(_url, headers=_NSE_IN_HEADERS, timeout=8)
                    if resp.status_code == 200:
                        price, ts, prev_c = _parse_get_quote(resp.json())
                        if price is not None:
                            with _lock:
                                out[sym] = {
                                    "price":      float(str(price).replace(",", "")),
                                    "time":       str(ts),
                                    "prev_close": prev_c,
                                }
                            return
                except Exception:
                    pass

        with ThreadPoolExecutor(max_workers=20) as _ex1:
            list(_ex1.map(_l1_fetch, symbols))
    except Exception:
        pass

    # ── Layer 1b: NSE GetQuoteApi for REIT/InvIT (RR/IV series on nseindia.in) ─
    # Layer 1 uses series=EQ which doesn't match REIT (RR) or InvIT (IV/IL).
    # Reuses _get_nse_52w() which already works via the new nseindia.in domain.
    _missing1b = [s for s in symbols if s not in out]
    if _missing1b:
        try:
            from src.data.reit_invit_tracker import (
                SYMBOL_REGISTRY as _reit_reg1b,
                _get_nse_52w as _gq52w1b,
            )
            _reit_ser1b = {e["symbol"]: ("RR" if e["type"] == "REIT" else "IV")
                           for e in _reit_reg1b}

            def _l1b_fetch(sym: str) -> None:
                _ser = _reit_ser1b.get(sym)
                if not _ser:
                    return  # not a known REIT/InvIT — skip this layer
                for _s in (_ser, "IV" if _ser == "RR" else "RR"):
                    _q = _gq52w1b(sym, _s)
                    if _q:
                        _px = _q.get("cur_price") or _q.get("prev_close")
                        if _px:
                            with _lock:
                                if sym not in out:
                                    out[sym] = {
                                        "price":      _px,
                                        "time":       "NSE GetQuoteApi",
                                        "prev_close": _q.get("prev_close"),
                                    }
                            return

            with ThreadPoolExecutor(max_workers=12) as _ex1b:
                list(_ex1b.map(_l1b_fetch, _missing1b))
        except Exception:
            pass

    # ── Layer 2: Parallel nsepython nse_eq() ─────────────────────────────────
    _missing2 = [s for s in symbols if s not in out]
    if _missing2:
        try:
            import logging as _lg
            _lg.disable(_lg.WARNING)
            from nsepython import nse_eq as _nse_eq
            _lg.disable(_lg.NOTSET)

            def _l2_fetch(sym: str) -> None:
                try:
                    _d  = _nse_eq(sym.upper())
                    _px = (
                        _d.get("priceInfo", {}).get("lastPrice")
                        or _d.get("marketDeptOrderBook", {}).get("tradeInfo", {}).get("lastPrice")
                    )
                    if _px is not None:
                        _pc_raw = _d.get("priceInfo", {}).get("previousClose")
                        try:
                            _pc = round(float(str(_pc_raw).replace(",", "")), 2) if _pc_raw else None
                        except Exception:
                            _pc = None
                        with _lock:
                            out[sym] = {
                                "price":      float(str(_px).replace(",", "")),
                                "time":       _d.get("metadata", {}).get("lastUpdateTime", "nse_eq"),
                                "prev_close": _pc,
                            }
                except Exception:
                    pass

            with ThreadPoolExecutor(max_workers=15) as _ex2:
                list(_ex2.map(_l2_fetch, _missing2))
        except Exception:
            pass

    # ── Layer 3: NSE /api/etf bulk endpoint (single request) ─────────────────
    _missing3 = [s for s in symbols if s not in out]
    if _missing3:
        try:
            _sess3 = _nse_in_session()
            _resp3 = _sess3.get(
                "https://www.nseindia.in/api/etf",
                headers=_NSE_IN_HEADERS, timeout=12,
            )
            if _resp3.status_code == 200:
                _etf_map: dict = {}
                for _row in _resp3.json().get("data", []):
                    _s = str(_row.get("symbol", "")).upper()
                    _p = _row.get("lastPrice") or _row.get("last")
                    if _s and _p is not None:
                        _pc_raw = _row.get("previousClose") or _row.get("prevClose")
                        try:
                            _pc = round(float(str(_pc_raw).replace(",", "")), 2) if _pc_raw else None
                        except Exception:
                            _pc = None
                        _etf_map[_s] = {"price": float(str(_p).replace(",", "")), "prev_close": _pc}
                for sym in _missing3:
                    if sym.upper() in _etf_map:
                        out[sym] = {
                            "price":      _etf_map[sym.upper()]["price"],
                            "time":       "nse_etf",
                            "prev_close": _etf_map[sym.upper()]["prev_close"],
                        }
        except Exception:
            pass

    # ── Layer 4: NSE /api/quote-equity — direct quote for still-missing ───────
    _missing4 = [s for s in symbols if s not in out]
    if _missing4:
        try:
            _sess4 = _nse_in_session()

            def _l4_fetch(sym: str) -> None:
                for _url in (
                    f"https://www.nseindia.in/api/quote-equity?symbol={sym}&series=EQ",
                    f"https://www.nseindia.in/api/quote-equity?symbol={sym}",
                ):
                    try:
                        _r = _sess4.get(_url, headers=_NSE_IN_HEADERS, timeout=8)
                        if _r.status_code == 200:
                            _j   = _r.json()
                            _pi  = _j.get("priceInfo") or {}
                            _px  = _pi.get("lastPrice") or _pi.get("close")
                            if _px is not None:
                                _pc_raw = _pi.get("previousClose")
                                try:
                                    _pc = round(float(str(_pc_raw).replace(",", "")), 2) if _pc_raw else None
                                except Exception:
                                    _pc = None
                                _ts = (_j.get("metadata") or {}).get("lastUpdateTime", "nse_quote")
                                with _lock:
                                    out[sym] = {
                                        "price":      float(str(_px).replace(",", "")),
                                        "time":       str(_ts),
                                        "prev_close": _pc,
                                    }
                                return
                    except Exception:
                        pass

            with ThreadPoolExecutor(max_workers=20) as _ex4:
                list(_ex4.map(_l4_fetch, _missing4))
        except Exception:
            pass

    # ── Layer 4b: NSE quote-equity — REIT (series=RR) and InvIT (series=IV) ────
    _missing4b = [s for s in symbols if s not in out]
    if _missing4b:
        try:
            _sess4b = _nse_in_session()

            def _l4b_fetch(sym: str) -> None:
                for _url in (
                    # Correct series: RR for REITs, IV for InvITs on NSE India
                    f"https://www.nseindia.in/api/quote-equity?symbol={sym}&series=RR",
                    f"https://www.nseindia.in/api/quote-equity?symbol={sym}&series=IV",
                    f"https://www.nseindia.in/api/quote-equity?symbol={sym}&series=IL",
                ):
                    try:
                        _r = _sess4b.get(_url, headers=_NSE_IN_HEADERS, timeout=8)
                        if _r.status_code == 200:
                            _j  = _r.json()
                            _pi = _j.get("priceInfo") or {}
                            _px = _pi.get("lastPrice") or _pi.get("close")
                            if _px is None:
                                _px = _j.get("lastPrice") or _j.get("last")
                            if _px is not None:
                                _pc_raw = _pi.get("previousClose") or _j.get("previousClose")
                                try:
                                    _pc = round(float(str(_pc_raw).replace(",", "")), 2) if _pc_raw else None
                                except Exception:
                                    _pc = None
                                with _lock:
                                    out[sym] = {
                                        "price":      float(str(_px).replace(",", "")),
                                        "time":       "NSE REIT/InvIT",
                                        "prev_close": _pc,
                                    }
                                return
                    except Exception:
                        pass

            with ThreadPoolExecutor(max_workers=20) as _ex4b:
                list(_ex4b.map(_l4b_fetch, _missing4b))
        except Exception:
            pass

    # ── Layer 4c: NSE REIT/InvIT bulk endpoints ───────────────────────────────
    _missing4c = [s for s in symbols if s not in out]
    if _missing4c:
        try:
            _sess4c = _nse_in_session()
            for _bulk_url in (
                "https://www.nseindia.in/api/live-analysis-emerge-market-symbols?index=REIT",
                "https://www.nseindia.in/api/live-analysis-emerge-market-symbols?index=InvIT",
            ):
                try:
                    _rb = _sess4c.get(_bulk_url, headers=_NSE_IN_HEADERS, timeout=10)
                    if _rb.status_code == 200:
                        for _row in (_rb.json().get("data") or []):
                            _s  = str(_row.get("symbol", "") or _row.get("TckrSymb", "")).upper()
                            _px = (_row.get("lastPrice") or _row.get("last")
                                   or _row.get("LTP") or _row.get("TradPric"))
                            if _s and _s in _missing4c and _px is not None:
                                _pc_raw = _row.get("previousClose") or _row.get("prevClose")
                                try:
                                    _pc = round(float(str(_pc_raw).replace(",", "")), 2) if _pc_raw else None
                                except Exception:
                                    _pc = None
                                out[_s] = {
                                    "price":      float(str(_px).replace(",", "")),
                                    "time":       "NSE REIT/InvIT",
                                    "prev_close": _pc,
                                }
                except Exception:
                    pass
        except Exception:
            pass

    # ── Layer 5: Yahoo Finance (.NS = NSE India data) — covers ETFs + prev_close
    # Runs for: (a) symbols still missing a price, (b) symbols with price but
    # no prev_close (Layer 1/GetQuoteApi gets lastPrice from orderBook but
    # previousClose is NOT in that sub-object, so it stays None).
    _l5_syms = [s for s in symbols
                if s not in out or out.get(s, {}).get("prev_close") is None]
    if _l5_syms:
        try:
            import yfinance as _yf5

            def _l5_fetch(sym: str) -> None:
                try:
                    _t5      = _yf5.Ticker(f"{sym}.NS")
                    _fi5     = _t5.fast_info
                    _px5     = getattr(_fi5, "last_price", None)
                    _pc5_raw = getattr(_fi5, "previous_close", None)
                    _pc5     = round(float(_pc5_raw), 2) if _pc5_raw else None
                    with _lock:
                        if sym not in out:
                            # Full entry for symbols with no price yet
                            if _px5 is not None and float(_px5) > 0:
                                out[sym] = {
                                    "price":      round(float(_px5), 2),
                                    "time":       "NSE Close",
                                    "prev_close": _pc5,
                                }
                        elif out[sym].get("prev_close") is None and _pc5 is not None:
                            # Only fill missing prev_close for symbols already priced
                            out[sym]["prev_close"] = _pc5
                except Exception:
                    pass

            with ThreadPoolExecutor(max_workers=20) as _ex5:
                list(_ex5.map(_l5_fetch, _l5_syms))
        except Exception:
            pass

    # ── Layer 6: NSE equity_history — REITs / InvITs (fast, accurate) ──────────
    # REITs (RR) and InvITs (IV/IL) are not served by any live-quote endpoint.
    # equity_history is a single API call per symbol → no bulk download, no
    # rate-limiting. load_nse_year() bhavcopy kept only as a fallback for symbols
    # not in SYMBOL_REGISTRY.
    _missing6 = [s for s in symbols if s not in out]
    if _missing6:
        try:
            from src.data import reit_invit_tracker as _reit_mod6
            from nsepython import equity_history as _eqh6
            import pandas as _pd6
            from datetime import timedelta as _td6, date as _date6
            import concurrent.futures as _cf6

            _today6 = _date6.today()
            _start6 = _today6 - _td6(days=14)   # 2 weeks enough for recent close
            _known6 = {e["symbol"]: ("RR" if e["type"] == "REIT" else "IV")
                       for e in _reit_mod6.SYMBOL_REGISTRY}
            _found6: dict  = {}
            _unfound6: list = []

            def _fetch_one6(sym6):
                series6 = _known6.get(sym6)
                if not series6:
                    return sym6, None, True   # (sym, result, is_unfound)
                try:
                    raw6 = _eqh6(sym6, series6,
                                 _start6.strftime("%d-%m-%Y"),
                                 _today6.strftime("%d-%m-%Y"))
                    if raw6 is None or not isinstance(raw6, _pd6.DataFrame) or raw6.empty:
                        return sym6, None, True
                    raw6["_dt6"] = _pd6.to_datetime(raw6["CH_TIMESTAMP"], errors="coerce")
                    raw6 = raw6.sort_values("_dt6")
                    last6 = raw6.iloc[-1]
                    px6 = _pd6.to_numeric(last6.get("CH_CLOSING_PRICE"),      errors="coerce")
                    pc6 = _pd6.to_numeric(last6.get("CH_PREVIOUS_CLS_PRICE"), errors="coerce")
                    if not _pd6.isna(px6) and float(px6) > 0:
                        return sym6, {
                            "price":      round(float(px6), 2),
                            "time":       f"NSE India {str(last6['_dt6'].date())}",
                            "prev_close": round(float(pc6), 2) if not _pd6.isna(pc6) else None,
                        }, False
                    return sym6, None, True
                except Exception:
                    return sym6, None, True

            with _cf6.ThreadPoolExecutor(max_workers=6) as _ex6:
                for _sym6, _val6, _uf6 in _ex6.map(_fetch_one6, _missing6):
                    if _uf6:
                        _unfound6.append(_sym6)
                    elif _val6:
                        _found6[_sym6] = _val6

            with _lock:
                for _sym6, _val6 in _found6.items():
                    if _sym6 not in out:
                        out[_sym6] = _val6

            # Fallback: bhavcopy for symbols not in SYMBOL_REGISTRY
            if _unfound6:
                try:
                    _all6 = _reit_mod6.load_nse_year()
                    if not _all6.empty:
                        _ri6 = _all6[_all6["SERIES"].isin({"RR", "IV", "IL"})].copy()
                        _fb6: dict = {}
                        for _sym6 in _unfound6:
                            _sym_df6 = _ri6[_ri6["SYMBOL"] == _sym6]
                            if _sym_df6.empty:
                                continue
                            _recent6 = None
                            for _off6 in range(7):
                                _d6   = _today6 - _td6(days=_off6)
                                _day6 = _sym_df6[_sym_df6["_date"] == _d6]
                                if not _day6.empty:
                                    _recent6 = _day6.iloc[0]
                                    break
                            if _recent6 is None:
                                _lat6 = _sym_df6[_sym_df6["_date"] == _sym_df6["_date"].max()]
                                if not _lat6.empty:
                                    _recent6 = _lat6.iloc[0]
                            if _recent6 is not None:
                                _px6 = _pd6.to_numeric(_recent6.get("CLOSE_PRICE"), errors="coerce")
                                _pc6 = _pd6.to_numeric(_recent6.get("PREV_CLOSE"),  errors="coerce")
                                if _px6 and not _pd6.isna(_px6):
                                    _fb6[_sym6] = {
                                        "price":      round(float(_px6), 2),
                                        "time":       f"NSE Bhavcopy {_recent6.get('_date')}",
                                        "prev_close": round(float(_pc6), 2) if _pc6 and not _pd6.isna(_pc6) else None,
                                    }
                        with _lock:
                            for _sym6, _val6 in _fb6.items():
                                if _sym6 not in out:
                                    out[_sym6] = _val6
                except Exception:
                    pass
        except Exception:
            pass

    return out


def _load_scan_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(StockData(**rd))
        except Exception:
            pass
    st.session_state.stock_data = results
    st.session_state.active_scan_name = s["scan_name"]
    st.session_state.last_fetched_at = None   # loaded from history, not live
    st.session_state.last_scan_symbols = [r.symbol for r in results]


def _load_dma_session(s: dict) -> None:
    from src.data.dma_models import DMAData as _DMAData
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_DMAData(**rd))
        except Exception:
            pass
    st.session_state.dma_data = results
    st.session_state.dma_active_scan_name = s["scan_name"]
    st.session_state.dma_last_fetched_at = None
    st.session_state.dma_last_scan_symbols = [r.symbol for r in results]


def _fmt_ts(ts: datetime) -> str:
    """Format a datetime (tz-aware or naive) as a readable IST string."""
    if ts is None:
        return ""
    # Ensure IST — convert if tz-aware, assume IST if naive (legacy values)
    if ts.tzinfo is not None:
        ts = ts.astimezone(IST)
    hour = ts.hour % 12 or 12
    ampm = "a.m." if ts.hour < 12 else "p.m."
    return f"{ts.day} {ts.strftime('%b %Y')}, {hour}:{ts.strftime('%M')} {ampm} IST"


def _fmt_fetched_at() -> str:
    """Return a human-readable 'Fetched at' string from session state."""
    return _fmt_ts(st.session_state.get("last_fetched_at"))


def _do_fetch(symbols: list, scan_name: str, save_to_history: bool = False,
              force_refresh: bool = False) -> None:
    """Fetch symbols, update session state. Save to scan history only when requested."""
    # Invalidate cache for each symbol so a forced refresh always hits screener.in
    if force_refresh:
        from src.data.cache_manager import cache_manager as _cm
        for sym in symbols:
            _cm.invalidate(sym.strip().upper())
    progress = st.progress(0.0, text="Starting…")
    slot = st.empty()
    results = []
    for i, sym in enumerate(symbols):
        slot.markdown(_spinner_html(f"⏳ Fetching <b>{sym}</b> ({i+1}/{len(symbols)})…"), unsafe_allow_html=True)
        results.append(_aggregator.fetch_stock(sym))
        progress.progress((i + 1) / len(symbols))
        if i < len(symbols) - 1:
            time.sleep(0.8)
    progress.empty()
    slot.empty()

    st.session_state.stock_data = results
    st.session_state.last_fetched_at = _now_ist()
    st.session_state.last_scan_symbols = symbols

    # Only save file-upload scans to history (once); never on refresh or single-stock lookups
    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts)


def _do_dma_fetch(symbols: list, scan_name: str, ref_date=None,
                   save_to_history: bool = False) -> None:
    """Fetch DMA in parallel (5 workers), show live count, optionally save to history."""
    from src.scrapers.dma_fetcher import DMAFetcher
    from src.data.dma_models import DMAData as _DMAData

    fetcher = DMAFetcher()
    slot = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching DMA for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch_dma(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Fetching DMA for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)

        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch_dma, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _DMAData(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching DMA for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )

        slot.empty()
        results = [results_map.get(s, _DMAData(symbol=s, error="Not fetched")) for s in symbols]

    # NSE live price enrichment — mirrors Daily Dukaan two-scenario logic
    nse_slot   = st.empty()
    market_open = _is_market_open()
    today_str   = str(date.today())
    is_today    = (ref_date is not None and str(ref_date) == today_str)
    is_weekday  = date.today().weekday() < 5
    today_sess  = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_sess
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"
                nse_date = r.ref_date
                if today_sess:
                    if lp.get("time"):
                        try:
                            nse_date = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                nse_date = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    if lp.get("time"):
                        try:
                            candidate = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                candidate = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate
                dmas = [r.dma1, r.dma2, r.dma3, r.dma4, r.dma5, r.dma6, r.dma7,
                        r.dma10, r.dma20, r.dma22, r.dma50, r.dma100, r.dma200]
                above_count = sum(1 for v in dmas if v is not None and cp > v)
                enriched.append(r.model_copy(update={
                    "current_price": cp, "ref_date": nse_date,
                    "price_source": source, "nse_live_time": lp["time"],
                    "above_dma_count": above_count,
                }))
            else:
                enriched.append(r)
        # Post-enrichment: snap all NSE-enriched records to max NSE date
        nse_dates = [r.ref_date for r in enriched if r.ref_date and r.price_source in ("NSE Live", "NSE Close")]
        if nse_dates:
            max_nse_date = max(nse_dates)
            enriched = [
                r.model_copy(update={"ref_date": max_nse_date})
                if (r.price_source in ("NSE Live", "NSE Close") and r.ref_date and r.ref_date < max_nse_date)
                else r
                for r in enriched
            ]
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.dma_data = results
    st.session_state.dma_last_fetched_at = _now_ist()
    st.session_state.dma_last_scan_symbols = symbols
    st.session_state.dma_active_scan_name = scan_name

    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="dma")


def _load_ema_session(s: dict) -> None:
    from src.data.ema_models import EMAData as _EMAData
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_EMAData(**rd))
        except Exception:
            pass
    st.session_state.ema_data = results
    st.session_state.ema_active_scan_name = s["scan_name"]
    st.session_state.ema_last_fetched_at = None
    st.session_state.ema_last_scan_symbols = [r.symbol for r in results]


def _do_ema_fetch(symbols: list, scan_name: str, ref_date=None,
                   save_to_history: bool = False) -> None:
    """Fetch EMA in parallel (5 workers), show live count, optionally save to history."""
    from src.scrapers.ema_fetcher import EMAFetcher
    from src.data.ema_models import EMAData as _EMAData

    fetcher = EMAFetcher()
    slot = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching EMA for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch_ema(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Fetching EMA for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)

        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch_ema, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _EMAData(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching EMA for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )

        slot.empty()
        results = [results_map.get(s, _EMAData(symbol=s, error="Not fetched")) for s in symbols]

    # NSE live price enrichment — mirrors Daily Dukaan two-scenario logic
    nse_slot   = st.empty()
    market_open = _is_market_open()
    today_str   = str(date.today())
    is_today    = (ref_date is not None and str(ref_date) == today_str)
    is_weekday  = date.today().weekday() < 5
    today_sess  = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_sess
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"
                nse_date = r.ref_date
                if today_sess:
                    if lp.get("time"):
                        try:
                            nse_date = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                nse_date = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    if lp.get("time"):
                        try:
                            candidate = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                candidate = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate
                emas = [r.ema1, r.ema2, r.ema3, r.ema4, r.ema5, r.ema6, r.ema7,
                        r.ema10, r.ema20, r.ema22, r.ema50, r.ema100, r.ema200]
                above_count = sum(1 for v in emas if v is not None and cp > v)
                enriched.append(r.model_copy(update={
                    "current_price": cp, "ref_date": nse_date,
                    "price_source": source, "nse_live_time": lp["time"],
                    "above_ema_count": above_count,
                }))
            else:
                enriched.append(r)
        # Post-enrichment: snap all NSE-enriched records to max NSE date
        nse_dates = [r.ref_date for r in enriched if r.ref_date and r.price_source in ("NSE Live", "NSE Close")]
        if nse_dates:
            max_nse_date = max(nse_dates)
            enriched = [
                r.model_copy(update={"ref_date": max_nse_date})
                if (r.price_source in ("NSE Live", "NSE Close") and r.ref_date and r.ref_date < max_nse_date)
                else r
                for r in enriched
            ]
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.ema_data = results
    st.session_state.ema_last_fetched_at = _now_ist()
    st.session_state.ema_last_scan_symbols = symbols
    st.session_state.ema_active_scan_name = scan_name

    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="ema")


def _load_guru_buy_session(s: dict) -> None:
    from src.data.guru_buy_models import GURUBuyData as _GBD
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_GBD(**rd))
        except Exception:
            pass
    st.session_state.guru_data = results
    st.session_state.guru_active_scan_name = s["scan_name"]
    st.session_state.guru_last_fetched_at = None
    st.session_state.guru_last_scan_symbols = [r.symbol for r in results]


def _do_guru_buy_fetch(symbols: list, scan_name: str, ref_date=None,
                        save_to_history: bool = False) -> None:
    from src.scrapers.guru_buy_fetcher import GURUBuyFetcher
    from src.data.guru_buy_models import GURUBuyData as _GBD

    fetcher = GURUBuyFetcher()
    slot = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching GURU BUY for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Calculating GURU BUY for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)
        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _GBD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Calculating GURU BUY for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )
        slot.empty()
        results = [results_map.get(s, _GBD(symbol=s, error="Not fetched")) for s in symbols]

    # NSE live price enrichment — mirrors Daily Dukaan two-scenario logic
    nse_slot   = st.empty()
    market_open = _is_market_open()
    today_str   = str(date.today())
    is_today    = (ref_date is not None and str(ref_date) == today_str)
    is_weekday  = date.today().weekday() < 5
    today_sess  = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_sess
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"
                nse_date = r.ref_date
                if today_sess:
                    if lp.get("time"):
                        try:
                            nse_date = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                nse_date = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    if lp.get("time"):
                        try:
                            candidate = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                candidate = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate
                enriched.append(r.model_copy(update={
                    "current_price": cp, "ref_date": nse_date,
                    "price_source": source, "nse_live_time": lp["time"],
                }))
            else:
                enriched.append(r)
        # Post-enrichment: snap all NSE-enriched records to max NSE date
        nse_dates = [r.ref_date for r in enriched if r.ref_date and r.price_source in ("NSE Live", "NSE Close")]
        if nse_dates:
            max_nse_date = max(nse_dates)
            enriched = [
                r.model_copy(update={"ref_date": max_nse_date})
                if (r.price_source in ("NSE Live", "NSE Close") and r.ref_date and r.ref_date < max_nse_date)
                else r
                for r in enriched
            ]
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.guru_data = results
    st.session_state.guru_last_fetched_at = _now_ist()
    st.session_state.guru_last_scan_symbols = symbols
    st.session_state.guru_active_scan_name = scan_name

    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="guru_buy")


def _load_smc_session(s: dict) -> None:
    from src.data.smc_models import SMCData as _SMCD
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_SMCD(**rd))
        except Exception:
            pass
    st.session_state.smc_data = results
    st.session_state.smc_active_scan_name = s["scan_name"]
    st.session_state.smc_last_fetched_at = None
    st.session_state.smc_last_scan_symbols = [r.symbol for r in results]


def _load_dd_session(s: dict) -> None:
    from src.data.daily_dukaan_models import DailyDukaanData as _DD
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_DD(**rd))
        except Exception:
            pass
    st.session_state.dd_data                = results
    st.session_state.dd_active_scan_name    = s["scan_name"]
    st.session_state.dd_last_fetched_at     = None
    st.session_state.dd_last_scan_symbols   = [r.symbol for r in results]


def _load_etf_dma_session(s: dict, prefix: str = "etf_dma") -> None:
    from src.data.daily_dukaan_models import DailyDukaanData as _DD
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_DD(**rd))
        except Exception:
            pass
    st.session_state[f"{prefix}_data"]              = results
    st.session_state[f"{prefix}_active_scan_name"]  = s["scan_name"]
    st.session_state[f"{prefix}_last_fetched_at"]   = None
    st.session_state[f"{prefix}_last_scan_symbols"] = [r.symbol for r in results]


def _load_darvas_session(s: dict, prefix: str = "darvas") -> None:
    raw = json.loads(s["results_json"])
    st.session_state[f"{prefix}_data"]              = raw if isinstance(raw, list) else []
    st.session_state[f"{prefix}_active_scan_name"]  = s["scan_name"]
    st.session_state[f"{prefix}_last_fetched_at"]   = None
    st.session_state[f"{prefix}_last_scan_symbols"] = [r.get("symbol", "") for r in (raw or [])]
    _rdates = [r.get("ref_date") for r in (raw or []) if r.get("ref_date") and not r.get("error")]
    if _rdates:
        from collections import Counter as _C
        from datetime import date as _d
        try:
            st.session_state[f"{prefix}_ref_date"] = _d.fromisoformat(_C(_rdates).most_common(1)[0][0])
        except Exception:
            pass
    st.session_state.pop(f"{prefix}_holdings_live_prices", None)


def _load_reit_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    st.session_state["reit_data"]              = raw if isinstance(raw, list) else []
    st.session_state["reit_active_scan_name"]  = s["scan_name"]
    st.session_state["reit_last_scan_symbols"] = [r.get("Symbol", "") for r in (raw or [])]
    st.session_state["reit_fetched_at"] = _created_ist(s)


def _do_reit_fetch(symbols: list, scan_name: str, ref_date=None, series_map: dict | None = None) -> None:
    """Fetch REIT/InvIT data via GetQuoteApi, store in session state."""
    slot = st.empty()
    slot.markdown(
        _spinner_html(f"⏳ Fetching NSE quotes for {len(symbols)} symbol(s)…"),
        unsafe_allow_html=True,
    )
    try:
        rows, failed, info = _nd.fetch_symbols(symbols, ref_date=ref_date, series_map=series_map)
    except Exception as exc:
        slot.empty()
        st.error(f"Fetch error: {exc}")
        return
    slot.empty()

    if failed:
        st.warning(f"Could not fetch NSE data for: {', '.join(failed)}")

    st.session_state["reit_data"]              = rows
    st.session_state["reit_active_scan_name"]  = scan_name
    st.session_state["reit_last_scan_symbols"] = symbols
    st.session_state["reit_fetched_at"]        = _now_ist()

    if rows and st.session_state.get("user"):
        _save_scan(st.session_state.user["phone_number"], scan_name, rows, scan_type="reit")


def _load_ltha_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    st.session_state["ltha_data"]              = raw if isinstance(raw, list) else []
    st.session_state["ltha_active_scan_name"]  = s["scan_name"]
    st.session_state["ltha_last_fetched_at"]   = None
    st.session_state["ltha_last_scan_symbols"] = [r.get("symbol", "") for r in (raw or [])]
    _rdates = [r.get("ref_date") for r in (raw or []) if r.get("ref_date") and not r.get("error")]
    if _rdates:
        from collections import Counter as _C
        from datetime import date as _d
        try:
            st.session_state["ltha_ref_date"] = _d.fromisoformat(_C(_rdates).most_common(1)[0][0])
        except Exception:
            pass


def _do_ltha_fetch(symbols: list, scan_name: str, ref_date=None) -> None:
    """Fetch LTHA fundamental data from Screener.in."""
    import threading
    from src.scrapers.screener_scraper import ScreenerScraper

    slot = st.empty()
    slot.markdown(
        _spinner_html(f"⏳ Fetching data from Screener.in for {len(symbols)} symbol(s)…"),
        unsafe_allow_html=True,
    )

    # Use in-page login credentials if the user has entered them; fall back to .env
    _sc_user = st.session_state.get("ltha_screener_username") or ""
    _sc_pass = st.session_state.get("ltha_screener_password") or ""

    scraper = ScreenerScraper()
    scraper._ensure_session(
        username=_sc_user or None,
        password=_sc_pass or None,
    )   # authenticate once before parallel fetch

    results = [None] * len(symbols)
    lock    = threading.Lock()

    def _fetch_one(args):
        idx, sym = args
        rec = {
            "number": idx + 1, "symbol": sym, "company_name": sym,
            "sector": None, "current_price": None,
            "market_cap_cr": None, "book_value": None,
            "roe": None, "ronw": None, "pledged_pct": None,
            "eps": None, "enterprise_value_cr": None,
            "revenue_cr": None, "nsps": None,
            "pb_ratio": None, "stock_pe": None,
            "pronw": None, "pnsps": None, "ltvi": None,
            "ref_date": None, "error": None,
        }
        try:
            data = scraper.fetch_company_data(sym)
            if data is None:
                rec["error"] = f"No data found for {sym} on Screener.in"
            else:
                rec["company_name"]       = data.get("company_name") or sym
                rec["sector"]             = data.get("sector")
                rec["current_price"]      = data.get("current_price")
                rec["market_cap_cr"]      = data.get("market_cap_cr")
                rec["book_value"]         = data.get("book_value")
                rec["roe"]                = data.get("roe")
                rec["ronw"]               = data.get("ronw") or data.get("roe")
                rec["pledged_pct"]        = data.get("pledged_pct")
                rec["eps"]                = data.get("eps") or data.get("eps_ttm")
                rec["enterprise_value_cr"]= data.get("enterprise_value_cr")
                rec["revenue_cr"]         = data.get("revenue_cr")
                rec["nsps"]               = data.get("nsps")
                rec["pb_ratio"]           = data.get("pb_ratio")
                rec["stock_pe"]           = data.get("stock_pe")
                rec["pronw"]              = data.get("pronw")
                rec["pnsps"]              = data.get("pnsps")
                # LTVI = P/B + P/E + PRONW + PNSPS
                _pb    = rec["pb_ratio"]  or 0
                _pe    = rec["stock_pe"]  or 0
                _pronw = rec["pronw"]     or 0
                _pnsps = rec["pnsps"]     or 0
                if any([rec["pb_ratio"], rec["stock_pe"], rec["pronw"], rec["pnsps"]]):
                    rec["ltvi"] = round(_pb + _pe + _pronw + _pnsps, 2)
        except Exception as exc:
            rec["error"] = str(exc)

        with lock:
            results[idx] = rec

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(_fetch_one, enumerate(symbols)))

    slot.empty()
    final = [r for r in results if r is not None]
    st.session_state["ltha_data"]              = final
    st.session_state["ltha_last_fetched_at"]   = datetime.now(IST)
    st.session_state["ltha_last_scan_symbols"] = symbols
    st.session_state["ltha_active_scan_name"]  = scan_name
    st.session_state["ltha_52w_data"]          = {}  # cleared; use TOP 20 button to populate
    st.session_state["ltha_top20_fetched"]     = False


def _load_valuation_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    st.session_state["valuation_data"]              = raw if isinstance(raw, list) else []
    st.session_state["valuation_active_scan_name"]  = s["scan_name"]
    st.session_state["valuation_last_fetched_at"]   = None
    st.session_state["valuation_last_scan_symbols"] = [r.get("symbol", "") for r in (raw or [])]
    _rdates = [r.get("ref_date") for r in (raw or []) if r.get("ref_date") and not r.get("error")]
    if _rdates:
        from collections import Counter as _C
        from datetime import date as _d
        try:
            st.session_state["valuation_ref_date"] = _d.fromisoformat(_C(_rdates).most_common(1)[0][0])
        except Exception:
            pass


def _do_valuation_fetch(symbols: list, scan_name: str, ref_date=None) -> None:
    """Fetch Valuation Stocks fundamental data from Screener.in (same mechanism as LTHA)."""
    import threading
    from src.scrapers.screener_scraper import ScreenerScraper

    slot = st.empty()
    slot.markdown(
        _spinner_html(f"⏳ Fetching data from Screener.in for {len(symbols)} symbol(s)…"),
        unsafe_allow_html=True,
    )

    _sc_user = st.session_state.get("valuation_screener_username") or ""
    _sc_pass = st.session_state.get("valuation_screener_password") or ""

    scraper = ScreenerScraper()
    scraper._ensure_session(
        username=_sc_user or None,
        password=_sc_pass or None,
    )

    results = [None] * len(symbols)
    lock    = threading.Lock()

    def _fetch_one(idx: int, sym: str) -> None:
        try:
            d = scraper.scrape(sym, ref_date=ref_date)
            d["number"] = idx + 1
            with lock:
                results[idx] = d
        except Exception as exc:
            with lock:
                results[idx] = {"symbol": sym, "error": str(exc), "number": idx + 1}

    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = {ex.submit(_fetch_one, i, s): s for i, s in enumerate(symbols)}
        done = [0]
        for future in as_completed(futures):
            future.result()
            done[0] += 1
            slot.markdown(
                _spinner_html(f"⏳ Fetching {len(symbols)} symbol(s)… {done[0]} / {len(symbols)}"),
                unsafe_allow_html=True,
            )

    slot.empty()
    final = [r for r in results if r is not None]
    st.session_state["valuation_data"]              = final
    st.session_state["valuation_last_fetched_at"]   = datetime.now(IST)
    st.session_state["valuation_last_scan_symbols"] = symbols
    st.session_state["valuation_active_scan_name"]  = scan_name


def _do_etf_dma_fetch(symbols: list, scan_name: str, ref_date=None,
                      save_to_history: bool = False, prefix: str = "etf_dma",
                      scan_type: str = "etf_dma") -> None:
    """
    Fetch 20-DMA data for NSE ETFs from NSE India (nsepython) with Yahoo Finance fallback.
    Identical logic to _do_dd_fetch but stores to etf_dma_* session state keys.
    """
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    from src.data.daily_dukaan_models import DailyDukaanData as _DD

    fetcher = DailyDukaanFetcher()
    slot    = st.empty()

    # ── Step 1: 20 DMA via NSE India (nsepython) with Yahoo Finance fallback ───
    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching 20 DMA for <b>{symbols[0]}</b> from NSE India…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Fetching 20 DMA from NSE India for {len(symbols)} ETFs…  0 / {len(symbols)}"), unsafe_allow_html=True)

        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _DD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching 20 DMA from NSE India for {len(symbols)} ETFs…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )

        slot.empty()
        results = [results_map.get(s, _DD(symbol=s, error="Not fetched")) for s in symbols]

    # ── Step 2: NSE price enrichment ─────────────────────────────────────────
    nse_slot = st.empty()
    market_open  = _is_market_open()
    today_str    = str(date.today())
    is_today     = (ref_date is not None and str(ref_date) == today_str)
    is_weekday   = date.today().weekday() < 5
    today_session = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_session
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp    = round(lp["price"], 2)
                dma20 = r.dma20
                source = "NSE Live" if market_open else "NSE Close"

                if today_session:
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            nse_date = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                nse_date = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            candidate = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                candidate = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate

                enriched.append(r.model_copy(update={
                    "current_price":  cp,
                    "ref_date":       nse_date,
                    "price_source":   source,
                    "nse_live_time":  lp["time"],
                    "prev_close":     lp.get("prev_close"),
                    "price_vs_dma20": round(cp - dma20, 2) if dma20 else None,
                    "pct_vs_dma20":   round((cp - dma20) / dma20 * 100, 2) if dma20 else None,
                }))
            else:
                enriched.append(r)
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state[f"{prefix}_data"]              = results
    st.session_state[f"{prefix}_last_fetched_at"]   = _now_ist()
    st.session_state[f"{prefix}_last_scan_symbols"] = symbols
    st.session_state[f"{prefix}_active_scan_name"]  = scan_name

    if save_to_history:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type=scan_type)


def _do_dd_fetch(symbols: list, scan_name: str, ref_date=None,
                 save_to_history: bool = False) -> None:
    """
    Fetch 20-DMA data from NSE India (nsepython), then enrich with NSE quote-equity prices.

    Two-step approach:
    - Step 1 (nsepython equity_history): 35 days of OHLC → 20-day SMA.
      Bhavcopy is published after end-of-day processing, so today's close only
      appears here ~15–60 min after market close. During market hours it returns
      the previous trading day as the last row.
    - Step 2 (NSE quote-equity API): live lastPrice during market hours; official
      close price immediately after market close. Always authoritative for today's
      price and trading date.
    """
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    from src.data.daily_dukaan_models import DailyDukaanData as _DD

    fetcher = DailyDukaanFetcher()
    slot    = st.empty()

    # ── Step 1: 20 DMA via NSE India (nsepython) with Yahoo Finance fallback ───
    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching 20 DMA for <b>{symbols[0]}</b> from NSE India…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Fetching 20 DMA from NSE India for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)

        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _DD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching 20 DMA from NSE India for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )

        slot.empty()
        results = [results_map.get(s, _DD(symbol=s, error="Not fetched")) for s in symbols]

    # ── Step 2: NSE price enrichment ─────────────────────────────────────────
    # Always fetch from NSE quote-equity (the only authoritative source).
    # Three scenarios:
    #   A. Today is a weekday and user picked today's date
    #      → Trust the NSE timestamp as the definitive trading date.
    #        Liquid ETFs will show today; low-liquidity ones show their last
    #        actual trade date (correct — they didn't trade today).
    #   B. Weekend / holiday selected
    #      → Use max(historical_date, nse_timestamp) to fix any yfinance lag.
    nse_slot = st.empty()
    market_open  = _is_market_open()
    today_str    = str(date.today())
    is_today     = (ref_date is not None and str(ref_date) == today_str)
    is_weekday   = date.today().weekday() < 5          # Mon–Fri
    today_session = is_today and is_weekday            # any weekday (open OR just closed)

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_session
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp    = round(lp["price"], 2)
                dma20 = r.dma20
                source = "NSE Live" if market_open else "NSE Close"

                if today_session:
                    # Scenario A — weekday, today selected:
                    # Trust the NSE timestamp directly as the trading date.
                    # This covers both intraday (market open) and post-close correctly.
                    nse_date = r.ref_date  # historical fallback
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            nse_date = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                nse_date = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    # Scenario B — weekend / holiday / past date selected:
                    # max(yfinance_date, nse_timestamp) fixes yfinance weekend lag
                    # without letting low-liquidity ETFs pull the date backward.
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            candidate = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                candidate = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate

                enriched.append(r.model_copy(update={
                    "current_price":  cp,
                    "ref_date":       nse_date,
                    "price_source":   source,
                    "nse_live_time":  lp["time"],
                    "prev_close":     lp.get("prev_close"),
                    "price_vs_dma20": round(cp - dma20, 2) if dma20 else None,
                    "pct_vs_dma20":   round((cp - dma20) / dma20 * 100, 2) if dma20 else None,
                }))
            else:
                enriched.append(r)
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.dd_data              = results
    st.session_state.dd_last_fetched_at   = _now_ist()
    st.session_state.dd_last_scan_symbols = symbols
    st.session_state.dd_active_scan_name  = scan_name

    if save_to_history:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="daily_dukaan")


def _do_smc_fetch(symbols: list, scan_name: str, ref_date=None,
                  save_to_history: bool = False) -> None:
    from src.scrapers.smc_fetcher import SMCFetcher
    from src.data.smc_models import SMCData as _SMCD

    fetcher = SMCFetcher()
    slot = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Calculating SMC zones for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Calculating SMC zones for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)
        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _SMCD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Calculating SMC zones for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )
        slot.empty()
        results = [results_map.get(s, _SMCD(symbol=s, error="Not fetched")) for s in symbols]

    # NSE live price enrichment — mirrors Daily Dukaan two-scenario logic
    nse_slot   = st.empty()
    market_open = _is_market_open()
    today_str   = str(date.today())
    is_today    = (ref_date is not None and str(ref_date) == today_str)
    is_weekday  = date.today().weekday() < 5
    today_sess  = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_sess
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"
                nse_date = r.ref_date
                if today_sess:
                    if lp.get("time"):
                        try:
                            nse_date = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                nse_date = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    if lp.get("time"):
                        try:
                            candidate = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S").strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                candidate = datetime.strptime(lp["time"][:11], "%d-%b-%Y").strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate
                # Reclassify SMC zone with the live/close price
                p = cp
                top = r.swing_high
                bot = r.swing_low
                if top and bot and top > bot:
                    if p >= r.premium_bottom:
                        zone = "Premium"
                    elif p >= r.eq_top:
                        zone = "Near Premium"
                    elif p >= r.eq_bottom:
                        zone = "Equilibrium"
                    elif p >= r.discount_top:
                        zone = "Near Discount"
                    else:
                        zone = "Discount"
                    zone_pct   = round((p - bot) / (top - bot) * 100, 1)
                    buy_signal = (zone in ("Discount", "Near Discount") and r.fvg == "Bullish")
                else:
                    zone, zone_pct, buy_signal = r.zone, r.zone_pct, r.buy_signal
                enriched.append(r.model_copy(update={
                    "current_price": cp, "ref_date": nse_date,
                    "price_source": source, "nse_live_time": lp["time"],
                    "zone": zone, "zone_pct": zone_pct, "buy_signal": buy_signal,
                }))
            else:
                enriched.append(r)
        # Post-enrichment: snap all NSE-enriched records to max NSE date
        nse_dates = [r.ref_date for r in enriched if r.ref_date and r.price_source in ("NSE Live", "NSE Close")]
        if nse_dates:
            max_nse_date = max(nse_dates)
            enriched = [
                r.model_copy(update={"ref_date": max_nse_date})
                if (r.price_source in ("NSE Live", "NSE Close") and r.ref_date and r.ref_date < max_nse_date)
                else r
                for r in enriched
            ]
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.smc_data = results
    st.session_state.smc_last_fetched_at = _now_ist()
    st.session_state.smc_last_scan_symbols = symbols
    st.session_state.smc_active_scan_name = scan_name
    # Persist alert stocks (Discount / Near Discount zone + Bullish FVG) across reruns — after enrichment
    st.session_state.smc_alert_stocks = [r for r in results if r.buy_signal]

    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="smc")


def _load_ll_etf_session(s: dict) -> None:
    from src.data.ll_etf_models import LLETFData as _LLD
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_LLD(**rd))
        except Exception:
            pass
    st.session_state.ll_etf_data              = results
    st.session_state.ll_etf_active_scan_name  = s["scan_name"]
    st.session_state.ll_etf_last_fetched_at   = None
    st.session_state.ll_etf_last_scan_symbols = [r.symbol for r in results]


def _do_ll_etf_fetch(symbols: list, scan_name: str, ref_date=None,
                     save_to_history: bool = False) -> None:
    """Fetch Life Long ETF data (52W Low, 3Y Avg, 5Y Avg) in parallel."""
    from src.scrapers.ll_etf_fetcher import LLETFFetcher
    from src.data.ll_etf_models import LLETFData as _LLD

    fetcher = LLETFFetcher()
    slot    = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching Life Long ETF data for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Fetching Life Long ETF data for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)

        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=180)
                except Exception as exc:
                    results_map[sym] = _LLD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching Life Long ETF data for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )

        slot.empty()
        results = [results_map.get(s, _LLD(symbol=s, error="Not fetched")) for s in symbols]

    # ── Step 2: NSE quote-equity enrichment — identical to Daily Dukaan ─────────
    nse_slot      = st.empty()
    market_open   = _is_market_open()
    today_str     = str(date.today())
    is_today      = (ref_date is not None and str(ref_date) == today_str)
    is_weekday    = date.today().weekday() < 5
    today_session = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_session
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"

                if today_session:
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            nse_date = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                nse_date = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            candidate = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                candidate = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate

                w52l = r.week52_low
                a3y  = r.avg_price_3y
                a5y  = r.avg_price_5y
                enriched.append(r.model_copy(update={
                    "current_price":    cp,
                    "price_on_date":    cp,
                    "ref_date":         nse_date,
                    "price_source":     source,
                    "nse_live_time":    lp["time"],
                    "prev_close":       lp.get("prev_close"),
                    "diff_52w_low":     round(cp - w52l,  2) if w52l  else r.diff_52w_low,
                    "pct_vs_52w_low":   round((cp - w52l)  / w52l  * 100, 2) if w52l  else r.pct_vs_52w_low,
                    "diff_3y":          round(cp - a3y, 2) if a3y else r.diff_3y,
                    "pct_vs_3y":        round((cp - a3y) / a3y * 100, 2) if a3y else r.pct_vs_3y,
                    "diff_5y":          round(cp - a5y, 2) if a5y else r.diff_5y,
                    "pct_vs_5y":        round((cp - a5y) / a5y * 100, 2) if a5y else r.pct_vs_5y,
                }))
            else:
                enriched.append(r)
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.ll_etf_data              = results
    st.session_state.ll_etf_last_fetched_at   = _now_ist()
    st.session_state.ll_etf_last_scan_symbols = symbols
    st.session_state.ll_etf_active_scan_name  = scan_name

    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="ll_etf")


def _load_eff_session(s: dict) -> None:
    from src.data.eff_models import EFFData as _EFFD
    raw = json.loads(s["results_json"])
    results = []
    for rd in raw:
        try:
            results.append(_EFFD(**rd))
        except Exception:
            pass
    st.session_state.eff_data              = results
    st.session_state.eff_active_scan_name  = s["scan_name"]
    st.session_state.eff_last_fetched_at   = None
    st.session_state.eff_last_scan_symbols = [r.symbol for r in results]


def _load_tt_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    st.session_state.tt_data              = raw
    st.session_state.tt_active_scan_name  = s["scan_name"]
    st.session_state.tt_last_fetched_at   = None
    st.session_state.tt_last_scan_symbols = [r.get("symbol", "") for r in raw]


def _fetch_tt_single(symbol: str, ref_date=None) -> dict:
    """Fetch 55D High, 20D Low, company name for one symbol via yfinance."""
    result = {
        "symbol":           symbol,
        "company_name":     symbol,
        "current_price":    None,
        "prev_close":       None,
        "week52_low":       None,
        "week52_low_date":  None,
        "week52_high":      None,
        "week52_high_date": None,
        "day55_high":       None,
        "day55_high_date":  None,
        "day20_low":        None,
        "day20_low_date":   None,
        "diff_pct":         None,
        "gtt_trigger":      None,
        "zone":             None,
        "error":            None,
    }
    try:
        import yfinance as _yf
        t = _yf.Ticker(f"{symbol}.NS")
        # 1 year of data: covers 55D/20D windows + 52W High/Low for Zone
        hist = t.history(period="1y", interval="1d", auto_adjust=False)
        if hist.empty:
            result["error"] = "No data from Yahoo Finance"
            return result
        # Company name + prev_close from fast_info
        try:
            fi = t.fast_info
            for _attr in ("long_name", "longName", "short_name", "shortName"):
                _val = getattr(fi, _attr, None)
                if _val:
                    result["company_name"] = str(_val)
                    break
            _pc_raw = getattr(fi, "previous_close", None)
            if _pc_raw:
                result["prev_close"] = round(float(_pc_raw), 2)
        except Exception:
            pass
        # Yahoo can lag a session or end with an all-NaN placeholder row: add NSE's official latest close
        from datetime import date as _date
        from src.data import last_session as _ls
        _rd = (ref_date if isinstance(ref_date, _date) else _date.fromisoformat(str(ref_date))) if ref_date else _today_ist()
        hist = _ls.patch_history(symbol, hist, _rd)
        hist = hist[hist["Close"].notna()]
        # Clip to ref_date if provided
        if ref_date:
            hist = hist[hist.index.date <= _rd]
        if hist.empty:
            result["error"] = "No data for selected date"
            return result
        # Current price = most recent close
        result["current_price"] = round(float(hist["Close"].iloc[-1]), 2)
        # 55-day High (use daily High bars, last 55 rows)
        h55 = hist.tail(55)
        if not h55.empty:
            result["day55_high"] = round(float(h55["High"].max()), 2)
            try:
                result["day55_high_date"] = str(h55["High"].idxmax().date())
            except Exception:
                pass
        # 20-day Low (use daily Low bars, last 20 rows)
        h20 = hist.tail(20)
        if not h20.empty:
            result["day20_low"] = round(float(h20["Low"].min()), 2)
            try:
                result["day20_low_date"] = str(h20["Low"].idxmin().date())
            except Exception:
                pass
        # % diff = how far current price is BELOW the 55D high (positive = below, negative = above/breakout)
        cp  = result["current_price"]
        h55 = result["day55_high"]
        if cp and h55:
            result["diff_pct"] = round((h55 - cp) / cp * 100, 2)
            if result["diff_pct"] > 10:
                result["gtt_trigger"] = h55   # BUY GTT at the 55D high breakout level
        # 52W High/Low from full 1y history (yfinance fallback; overridden by NSE below)
        try:
            w52_high = round(float(hist["High"].max()), 2)
            w52_low  = round(float(hist["Low"].min()),  2)
            result["week52_high"] = w52_high
            result["week52_low"]  = w52_low
            try:
                result["week52_high_date"] = str(hist["High"].idxmax().date())
                result["week52_low_date"]  = str(hist["Low"].idxmin().date())
            except Exception:
                pass
            if cp and w52_high and w52_low and w52_high > w52_low:
                _hd = result.get("week52_high_date") or ""
                _ld = result.get("week52_low_date")  or ""
                if _hd and _ld:
                    result["zone"] = "Green" if _ld > _hd else "Red"
        except Exception:
            pass
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _do_tt_fetch(symbols: list, scan_name: str, ref_date=None,
                 save_to_history: bool = False) -> None:
    """Fetch Turtle Trading metrics for all symbols, then enrich with NSE live price."""
    slot = st.empty()
    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching Turtle Trading data for <b>{symbols[0]}</b>…"),
                      unsafe_allow_html=True)
        results = [_fetch_tt_single(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(
            _spinner_html(f"⏳ Fetching Turtle Trading data for {len(symbols)} symbols…  0 / {len(symbols)}"),
            unsafe_allow_html=True,
        )
        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(_fetch_tt_single, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = {"symbol": sym, "error": str(exc)}
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching Turtle Trading data…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )
        slot.empty()
        results = [results_map.get(s, {"symbol": s, "error": "Not fetched"}) for s in symbols]

    # NSE live price enrichment
    nse_slot = st.empty()
    market_open = _is_market_open()
    nse_slot.markdown(
        _spinner_html("📡 Fetching live NSE prices…" if market_open else "📡 Fetching latest NSE prices…"),
        unsafe_allow_html=True,
    )
    try:
        valid_syms = [r["symbol"] for r in results if not r.get("error")]
        live_px = _fetch_nse_live_prices_bulk(valid_syms)
        for r in results:
            lp = live_px.get(r["symbol"])
            if lp and not r.get("error"):
                r["current_price"] = round(lp["price"], 2)
                if lp.get("prev_close"):
                    r["prev_close"] = lp["prev_close"]
                # Recalculate diff and GTT with fresh live price
                h55 = r.get("day55_high")
                cp  = r["current_price"]
                if h55 and cp:
                    r["diff_pct"]    = round((h55 - cp) / cp * 100, 2)
                    r["gtt_trigger"] = h55 if r["diff_pct"] > 10 else None
    except Exception:
        pass
    nse_slot.empty()

    # NSE 52W High/Low enrichment (overrides yfinance fallback with official NSE values)
    w52_slot = st.empty()
    w52_slot.markdown(_spinner_html("📡 Fetching 52W High/Low from NSE…"), unsafe_allow_html=True)
    try:
        import threading as _thr
        _w52_lock = _thr.Lock()
        _w52_map: dict = {}

        from nsepython.rahu import _get_nse_session, headers as _nse_hdr  # noqa: F401 (headers unused; kept for compat)
        _sess52 = _nse_in_session()

        def _fmt_nse_dt(d):
            try:
                from datetime import datetime as _dt2
                return _dt2.strptime(str(d), "%d-%b-%Y").strftime("%Y-%m-%d")
            except Exception:
                return str(d) if d else "—"

        def _fetch52(sym: str) -> None:
            for _url in (
                f"https://www.nseindia.in/api/quote-equity?symbol={sym}&series=EQ",
                f"https://www.nseindia.in/api/quote-equity?symbol={sym}",
            ):
                try:
                    _resp = _sess52.get(_url, headers=_NSE_IN_HEADERS, timeout=8)
                    if _resp.status_code == 200:
                        _whl = (_resp.json().get("priceInfo") or {}).get("weekHighLow") or {}
                        _h, _l = _whl.get("max"), _whl.get("min")
                        if _h and _l:
                            with _w52_lock:
                                _w52_map[sym] = {
                                    "week52_high":      round(float(str(_h).replace(",", "")), 2),
                                    "week52_low":       round(float(str(_l).replace(",", "")), 2),
                                    "week52_high_date": _fmt_nse_dt(_whl.get("maxDate")),
                                    "week52_low_date":  _fmt_nse_dt(_whl.get("minDate")),
                                }
                            return
                except Exception:
                    pass

        _valid_syms = [r["symbol"] for r in results if not r.get("error")]
        with ThreadPoolExecutor(max_workers=20) as _ex52:
            list(_ex52.map(_fetch52, _valid_syms))

        for r in results:
            sym = r.get("symbol", "")
            w52 = _w52_map.get(sym)
            if w52:
                r.update(w52)
                # Recompute Zone with NSE values: Green if 52W Low date is more
                # recent than 52W High date (stock is near its lows → buy zone)
                _hd = w52.get("week52_high_date") or ""
                _ld = w52.get("week52_low_date")  or ""
                if _hd and _ld:
                    r["zone"] = "Green" if _ld > _hd else "Red"
    except Exception:
        pass
    w52_slot.empty()

    # Sort: GTT signals first (diff_pct > 10, ascending), then rest
    _INF = float("inf")
    results.sort(key=lambda d: (
        0 if (d.get("diff_pct") is not None and d["diff_pct"] > 10) else 1,
        d.get("diff_pct") if d.get("diff_pct") is not None else _INF,
    ))

    st.session_state.tt_data              = results
    st.session_state.tt_last_fetched_at   = _now_ist()
    st.session_state.tt_last_scan_symbols = symbols
    st.session_state.tt_active_scan_name  = scan_name

    if save_to_history and st.session_state.get("user"):
        _save_scan(st.session_state.user["phone_number"], scan_name, results, scan_type="turtle_trading")


def _load_bps_stock_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    st.session_state.bps_stock_data              = raw
    st.session_state.bps_stock_active_scan_name  = s["scan_name"]
    st.session_state.bps_stock_last_fetched_at   = None


def _load_bps_etf_session(s: dict) -> None:
    raw = json.loads(s["results_json"])
    st.session_state.bps_etf_data              = raw
    st.session_state.bps_etf_active_scan_name  = s["scan_name"]
    st.session_state.bps_etf_last_fetched_at   = None


def _do_eff_fetch(symbols: list, scan_name: str, ref_date=None,
                  save_to_history: bool = False) -> None:
    """Fetch Eshwarana Fruit Forest data (52W Low, 3Y Avg, 5Y Avg) in parallel."""
    from src.scrapers.eff_fetcher import EFFFetcher
    from src.data.eff_models import EFFData as _EFFD

    fetcher = EFFFetcher()
    slot    = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Fetching Eshwarana Fruit Forest data for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Fetching Eshwarana Fruit Forest data for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)

        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=180)
                except Exception as exc:
                    results_map[sym] = _EFFD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Fetching Eshwarana Fruit Forest data for {len(symbols)} symbols…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )

        slot.empty()
        results = [results_map.get(s, _EFFD(symbol=s, error="Not fetched")) for s in symbols]

    # ── Step 2: NSE quote-equity enrichment — identical to Daily Dukaan ─────────
    nse_slot      = st.empty()
    market_open   = _is_market_open()
    today_str     = str(date.today())
    is_today      = (ref_date is not None and str(ref_date) == today_str)
    is_weekday    = date.today().weekday() < 5
    today_session = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_session
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"

                if today_session:
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            nse_date = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                nse_date = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                pass
                else:
                    nse_date = r.ref_date
                    if lp.get("time"):
                        try:
                            parsed = datetime.strptime(lp["time"], "%d-%b-%Y %H:%M:%S")
                            candidate = parsed.strftime("%Y-%m-%d")
                        except Exception:
                            try:
                                parsed = datetime.strptime(lp["time"][:11], "%d-%b-%Y")
                                candidate = parsed.strftime("%Y-%m-%d")
                            except Exception:
                                candidate = None
                        if candidate and candidate > (nse_date or ""):
                            nse_date = candidate

                w52l = r.week52_low
                a3y  = r.avg_price_3y
                a5y  = r.avg_price_5y
                enriched.append(r.model_copy(update={
                    "current_price":    cp,
                    "price_on_date":    cp,
                    "ref_date":         nse_date,
                    "price_source":     source,
                    "nse_live_time":    lp["time"],
                    "prev_close":       lp.get("prev_close"),
                    "diff_52w_low":     round(cp - w52l,  2) if w52l  else r.diff_52w_low,
                    "pct_vs_52w_low":   round((cp - w52l)  / w52l  * 100, 2) if w52l  else r.pct_vs_52w_low,
                    "diff_3y":          round(cp - a3y, 2) if a3y else r.diff_3y,
                    "pct_vs_3y":        round((cp - a3y) / a3y * 100, 2) if a3y else r.pct_vs_3y,
                    "diff_5y":          round(cp - a5y, 2) if a5y else r.diff_5y,
                    "pct_vs_5y":        round((cp - a5y) / a5y * 100, 2) if a5y else r.pct_vs_5y,
                }))
            else:
                enriched.append(r)
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state.eff_data              = results
    st.session_state.eff_last_fetched_at   = _now_ist()
    st.session_state.eff_last_scan_symbols = symbols
    st.session_state.eff_active_scan_name  = scan_name

    if save_to_history and st.session_state.user and results:
        user_phone = st.session_state.user["phone_number"]
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type="eff")


def _do_etf_live_fetch() -> None:
    """Fetch the full NSE ETF live market data list and store in session state."""
    from src.scrapers.etf_fetcher import ETFFetcher
    slot = st.empty()
    slot.markdown(_spinner_html("⏳ Fetching NSE ETF live data…"), unsafe_allow_html=True)
    # Clear before fetch so stale values never cause AttributeError if this fetch fails
    st.session_state.etf_live_summary = None
    try:
        etf_list, summary = ETFFetcher().fetch_live_list()
        st.session_state.etf_live_data       = etf_list
        st.session_state.etf_live_fetched_at = _now_ist()
        st.session_state.etf_live_summary    = summary
        slot.empty()
    except Exception as exc:
        slot.empty()
        st.error(f"❌ Failed to fetch NSE ETF data: {exc}")


def _do_etf_ema_fetch(symbols: list, scan_name: str, ref_date=None,
                      scheme_map: Optional[dict] = None) -> None:
    """Calculate EMA(1-200) for a list of ETF symbols and store in session state."""
    from src.scrapers.etf_fetcher import ETFFetcher
    from src.data.ema_models import EMAData as _EMAD

    fetcher    = ETFFetcher()
    scheme_map = scheme_map or {}
    slot       = st.empty()

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Calculating EMA for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch_ema(symbols[0], ref_date, scheme_map.get(symbols[0], ""))]
        slot.empty()
    else:
        results_map: dict = {}
        done_count = [0]
        slot.markdown(_spinner_html(f"⏳ Calculating EMA for {len(symbols)} ETF(s)…  0 / {len(symbols)}"), unsafe_allow_html=True)
        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {
                ex.submit(fetcher.fetch_ema, sym, ref_date,
                          scheme_map.get(sym, "")): sym
                for sym in symbols
            }
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _EMAD(symbol=sym, error=str(exc))
                done_count[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Calculating EMA for {len(symbols)} ETF(s)…  {done_count[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )
        slot.empty()
        results = [results_map.get(s, _EMAD(symbol=s, error="Not fetched")) for s in symbols]

    st.session_state.etf_ema_data              = results
    st.session_state.etf_ema_last_fetched_at   = _now_ist()
    st.session_state.etf_ema_last_scan_symbols = symbols
    st.session_state.etf_ema_active_scan_name  = scan_name


# ── Login ─────────────────────────────────────────────────────────────────────



def _check_scheduled_refresh() -> bool:
    """
    Returns True the first time this is called after 10 PM IST on any given day.
    Writes today's date to the DB immediately so only one session per day triggers
    the nightly refresh. Safe to call on every page load — fast no-op after the
    first trigger.
    """
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    try:
        if db.get_system_setting("last_scheduled_refresh_date") == today_str:
            return False
        db.set_system_setting("last_scheduled_refresh_date", today_str)
        return True
    except Exception:
        return False


def _save_scan(user_phone: str, scan_name: str, dicts: list,
               scan_type: str = "fundamentals") -> None:
    """Save scan for the user. If the user is admin, also upsert a shared default
    so every other user sees the same data on first load (and after any crash/redeploy)."""
    db.save_scan_session(user_phone, scan_name, dicts, scan_type=scan_type)
    if st.session_state.get("user", {}).get("is_admin"):
        db.save_scan_session(_SHARED_PHONE, _SHARED_SCAN_NAME, dicts, scan_type=scan_type)


def _created_ist(session: dict):
    """A saved scan's last-write time as an IST-aware datetime (DB stores naive UTC)."""
    try:
        from datetime import datetime as _dt, timezone as _tzu
        return _dt.strptime(session["created_at"][:16], "%Y-%m-%d %H:%M").replace(tzinfo=_tzu.utc).astimezone(IST)
    except Exception:
        return None


def _scan_ts(session: dict) -> str:
    """'MM-DD HH:MM' in IST for sidebar saved-scan tooltips."""
    d = _created_ist(session)
    return d.strftime("%m-%d %H:%M") if d else str(session.get("created_at", ""))[5:16]


def _created_day_ist(session: dict):
    """IST calendar date a saved scan was last written."""
    d = _created_ist(session)
    return d.date() if d else None


def _pick_scan_to_restore(user_latest: dict | None, shared_latest: dict | None, today):
    """Which saved scan to show by default.

    The user's own scan wins only if it was written today; otherwise today's
    shared default (refreshed nightly) wins; otherwise the newest of the two.
    """
    if user_latest and _created_day_ist(user_latest) == today:
        return user_latest
    if shared_latest and _created_day_ist(shared_latest) == today:
        return shared_latest
    cands = [x for x in (user_latest, shared_latest) if x]
    return max(cands, key=lambda x: x["created_at"]) if cands else None


def _auto_restore_scan(data_key: str, load_fn, scan_type: str) -> None:
    """
    If `data_key` in session state is empty (e.g. after a page refresh),
    silently load the freshest saved scan of `scan_type` from the database
    (see _pick_scan_to_restore). Results that were auto-restored on an earlier
    day and not replaced by the user are reloaded on the next day's first render,
    so a tab left open overnight picks up the nightly refresh.
    """
    _skip_key  = f"_skip_restore_{data_key}"
    _stamp_key = f"_restored_on_{data_key}"
    _name_key  = ("active_scan_name" if data_key == "stock_data"
                  else data_key[:-len("_data")] + "_active_scan_name")
    today = _today_ist()

    if st.session_state.get(data_key):
        _stamp = st.session_state.get(_stamp_key)
        _stale = bool(_stamp) and _stamp[0] != today.isoformat() \
                 and st.session_state.get(_name_key) == _stamp[1]
        if not _stale:
            st.session_state.pop(_skip_key, None)
            return
        st.session_state[data_key] = []          # untouched since an earlier day -> reload below
        st.session_state.pop(_stamp_key, None)
    if st.session_state.get(_skip_key):
        return   # user just deleted/cleared the scan being shown — keep the results area empty
    if st.session_state.get("user"):
        user_phone = st.session_state.user["phone_number"]
        mine   = db.get_scan_sessions(user_phone, limit=1, scan_type=scan_type)
        shared = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type=scan_type)
        pick   = _pick_scan_to_restore(mine[0] if mine else None, shared[0] if shared else None, today)
        if pick:
            load_fn(pick)
            st.session_state[_stamp_key] = (today.isoformat(), pick["scan_name"])


def _ref_date_default(ref_key: str, picker_key: str, today):
    """Date a Reference Date picker should open with.

    The first time a picker renders on a given calendar day (new day, new
    session, tab left open overnight) it resets to today. After that the user's
    own choice is kept until the next day.
    """
    day_key = f"_refday_{ref_key}"
    if st.session_state.get(day_key) != today:
        st.session_state[day_key] = today
        st.session_state[ref_key] = today
        st.session_state.pop(picker_key, None)
        return today
    return st.session_state.get(ref_key) or today


def _clear_results(data_key: str) -> None:
    """Empty a tab's results and stop _auto_restore_scan from reloading a saved scan."""
    st.session_state[data_key] = []
    st.session_state[f"_skip_restore_{data_key}"] = True


def _delete_saved_scan(s: dict, user_phone: str, prefix: str | None = None) -> None:
    """Delete a saved scan and, if it is the one currently shown, clear its results.

    `prefix` is the session-state prefix of the tab (e.g. "dma" -> dma_data);
    None means the Fundamentals tab (stock_data).
    """
    db.delete_scan_session(s["id"], user_phone)
    p = f"{prefix}_" if prefix else ""
    data_k  = f"{p}data" if prefix else "stock_data"
    name_k  = f"{p}active_scan_name"
    if st.session_state.get(name_k) != s["scan_name"]:
        return
    st.session_state[data_k] = []
    st.session_state[name_k] = None
    st.session_state[f"{p}last_scan_symbols"] = []
    for _k in (f"{p}last_fetched_at", f"{p}fetched_at"):
        if _k in st.session_state:
            st.session_state[_k] = None
    if prefix == "smc":
        st.session_state["smc_alert_stocks"] = []
    st.session_state[f"_skip_restore_{data_k}"] = True


def render_login():
    st.markdown(get_theme_css(st.session_state.dark_mode), unsafe_allow_html=True)
    _, col, _ = st.columns([1, 2, 1])
    with col:
        st.markdown("<br>", unsafe_allow_html=True)
        st.markdown(
            f"<h1 style='text-align:center'>📊</h1>"
            f"<h2 style='text-align:center;margin-top:0'>{config.APP_NAME}</h2>"
            f"<p style='text-align:center;color:gray'>Fundamental Scanner — NSE / BSE</p>",
            unsafe_allow_html=True,
        )

        with st.form("login_form"):
            phone = st.text_input(
                "Mobile Number",
                value=st.session_state.phone_input,
                placeholder="+91 9876543210  or  9876543210",
            )

            if not st.session_state.otp_sent:
                if st.form_submit_button("📱 Send OTP", use_container_width=True, type="primary"):
                    if not phone.strip():
                        st.error("Please enter your mobile number.")
                    else:
                        with st.spinner("Sending OTP…"):
                            ok, msg, dev_otp = auth_manager.request_otp(phone.strip())
                        if ok:
                            st.session_state.otp_sent = True
                            st.session_state.phone_input = phone.strip()
                            st.session_state.dev_otp = dev_otp
                            st.rerun()
                        else:
                            st.error(f"❌ {msg}")
            else:
                st.success(f"✅ Code generated for **{st.session_state.phone_input}**")
                if st.session_state.dev_otp:
                    st.info(
                        f"🔑 **Your Login Code: `{st.session_state.dev_otp}`**  \n"
                        f"Enter this code below to log in."
                    )
                otp_val = st.text_input("Enter Login Code", max_chars=6, placeholder="6-digit code")
                c1, c2 = st.columns(2)
                with c1:
                    verify = st.form_submit_button("✅ Login", use_container_width=True, type="primary")
                with c2:
                    resend = st.form_submit_button("🔄 Resend", use_container_width=True)

                if verify:
                    if not otp_val.strip():
                        st.error("Please enter the OTP.")
                    else:
                        ok, msg, user = auth_manager.verify_login(
                            st.session_state.phone_input, otp_val.strip()
                        )
                        if ok:
                            _tok = _create_session_token(user)
                            st.session_state.update(
                                authenticated=True, user=user,
                                otp_sent=False, dev_otp=None,
                            )
                            st.session_state.pop("_skip_cookie_restore", None)  # allow fresh cookie on next logout
                            st.query_params["_s"] = _tok
                            _set_auth_cookie(_tok)   # persist across hard reloads
                            # Clean up any duplicate scan history entries on login
                            db.deduplicate_scan_sessions(user["phone_number"])
                            st.rerun()
                        else:
                            st.error(f"❌ {msg}")
                if resend:
                    st.session_state.otp_sent = False
                    st.session_state.dev_otp = None
                    st.rerun()

        dark = st.toggle("🌙 Dark Mode", value=st.session_state.dark_mode)
        if dark != st.session_state.dark_mode:
            st.session_state.dark_mode = dark
            st.rerun()


# ── Sidebar ───────────────────────────────────────────────────────────────────

def render_sidebar():
    with st.sidebar:
        # Compact sidebar CSS — reduce default Streamlit spacing
        st.markdown("""
<style>
section[data-testid="stSidebar"] > div:first-child { padding-top: 0.75rem !important; }
section[data-testid="stSidebar"] .stMarkdown p { margin-bottom: 0.1rem; }
section[data-testid="stSidebar"] > div > [data-testid="stVerticalBlock"] { gap: 0.55rem !important; }
section[data-testid="stSidebar"] [data-testid="stExpander"] [data-testid="stVerticalBlock"] { gap: 2px !important; }
section[data-testid="stSidebar"] hr { margin: 0.35rem 0 !important; }
section[data-testid="stSidebar"] .stToggle { margin-bottom: 0.2rem; }
/* Force left-align on all sidebar buttons */
section[data-testid="stSidebar"] .stButton > button {
    display: flex !important; align-items: center !important;
    justify-content: flex-start !important; text-align: left !important;
    padding: 0.38rem 0.75rem !important; min-height: unset !important;
    width: 100% !important; box-shadow: none !important; transform: none !important;
    border-radius: 0 6px 6px 0 !important;
}
section[data-testid="stSidebar"] .stButton > button > div,
section[data-testid="stSidebar"] .stButton > button [data-testid="stMarkdownContainer"] {
    display: flex !important; justify-content: flex-start !important;
    align-items: center !important; width: 100% !important; text-align: left !important;
}
section[data-testid="stSidebar"] .stButton > button p {
    text-align: left !important; margin: 0 !important; width: 100% !important;
}
</style>""", unsafe_allow_html=True)

        # Keep URL query param in sync so browser refresh restores the active section
        _cur_section = st.session_state.get("section", "nicolas_darvas")
        if st.query_params.get("_p", "") != _cur_section:
            st.query_params["_p"] = _cur_section

        st.markdown(f"""
<div class="guru-sidebar-brand">
    <div class="brand-icon">📊</div>
    <div class="brand-text">
        <p class="brand-title">{config.APP_NAME}</p>
        <p class="brand-version">v{config.VERSION}</p>
    </div>
</div>
""", unsafe_allow_html=True)
        user = st.session_state.user
        st.markdown(f"**👤 {user['phone_number']}**")
        if user.get("is_admin"):
            st.markdown("🔑 *Admin*")
        st.markdown("---")

        dark = st.toggle("🌙 Dark Mode", value=st.session_state.dark_mode)
        if dark != st.session_state.dark_mode:
            st.session_state.dark_mode = dark
            st.rerun()
        st.markdown("---")

        # ── Database status indicator ────────────────────────────────────────
        _is_neon = config.DATABASE_URL.startswith("postgresql")
        if _is_neon:
            st.markdown(
                '<div style="background:#16a34a;color:#ffffff;border-radius:0.5rem;'
                'padding:0.45rem 0.75rem;font-weight:600;font-size:0.82rem;'
                'text-align:left;letter-spacing:0.01em;">'
                '✅ &nbsp;Neon PostgreSQL</div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div style="background:#b45309;color:#ffffff;border-radius:0.5rem;'
                'padding:0.45rem 0.75rem;font-weight:600;font-size:0.82rem;'
                'text-align:left;letter-spacing:0.01em;">'
                '⚠️ &nbsp;SQLite — data not saved to cloud</div>',
                unsafe_allow_html=True,
            )
        st.markdown("---")

        # ── Main section navigation ──────────────────────────────────────────
        active = st.session_state.section

        fund_type     = "primary" if active == "fundamentals"          else "secondary"
        ltha_type     = "primary" if active == "ltha"                   else "secondary"
        valuation_type = "primary" if active == "valuation_stocks"      else "secondary"
        tech_type     = "primary" if active == "technicals"             else "secondary"
        gsb_type      = "primary" if active == "guru_smart_business"    else "secondary"
        bps_type      = "primary" if active == "base_price_screener"    else "secondary"
        rsi_type      = "primary" if active == "rsi_screener"           else "secondary"
        tt_type       = "primary" if active == "turtle_trading"         else "secondary"
        etf_strat_type = "primary" if active == "etf_strategy"          else "secondary"
        nd_type        = "primary" if active == "nicolas_darvas"         else "secondary"
        kh_type        = "primary" if active == "khazana"                else "secondary"
        rdb_type       = "primary" if active == "reverse_db"             else "secondary"
        bc_type        = "primary" if active == "bullish_candle"         else "secondary"
        ha_type        = "primary" if active == "heikin_ashi"            else "secondary"
        es_type        = "primary" if active == "etf_shop"               else "secondary"
        holdings_type  = "primary" if active == "my_holdings"           else "secondary"
        gss_type       = "primary" if active == "general_strategy"      else "secondary"
        firstok_type   = "primary" if active == "firstok_holdings"      else "secondary"
        definedge_type = "primary" if active == "definedge_holdings"    else "secondary"
        dhan_type      = "primary" if active == "dhan_holdings"         else "secondary"
        zerodha_type   = "primary" if active == "zerodha_holdings"      else "secondary"

        _portfolio_sections = {
            "my_holdings", "firstok_holdings", "definedge_holdings",
            "dhan_holdings", "zerodha_holdings", "paiso_ka_jungle",
        }
        _nav_expanded  = active not in _portfolio_sections
        _port_expanded = active in _portfolio_sections

        # Current Strategies — collapsed by default; the GURU Magic BOX page is the post-login landing page
        with st.expander("⭐ Current Strategies", expanded=False):
            if st.button("📦 GURU Magic BOX Strategy", use_container_width=True, type=nd_type,       key="nav_nd"):
                st.session_state.section = "nicolas_darvas"
                st.rerun()
            if st.button("📦 GURU Peace Of Mind Strategy", use_container_width=True, type=kh_type,        key="nav_kh"):
                st.session_state.section = "khazana"
                st.rerun()
            if st.button("📊 GURU ETF Strategy",          use_container_width=True, type=etf_strat_type, key="nav_etf_strat"):
                st.session_state.section = "etf_strategy"
                st.rerun()
            if st.button("🔁 GURU Reverse BOX Strategy",       use_container_width=True, type=rdb_type,       key="nav_rdb"):
                st.session_state.section = "reverse_db"
                st.rerun()
            if st.button("🕯️ GURU Bullish Candle Scanner",    use_container_width=True, type=bc_type,        key="nav_bc"):
                st.session_state.section = "bullish_candle"
                st.rerun()
            if st.button("📈 GURU Heikein Ashi Candle Scanner", use_container_width=True, type=ha_type,      key="nav_ha"):
                st.session_state.section = "heikin_ashi"
                st.rerun()
            if st.button("🛍️ GURU ETF SHOP",              use_container_width=True, type=es_type,        key="nav_es"):
                st.session_state.section = "etf_shop"
                st.rerun()

        # Navigation buttons — sorted alphabetically, inside collapsible section (collapsed by default)
        with st.expander("📂 Strategies", expanded=False):
            if st.button("📊 Fundamentals",              use_container_width=True, type=fund_type,      key="nav_fund"):
                st.session_state.section = "fundamentals"
                st.session_state.page = "dashboard"
                st.rerun()
            if st.button("🧭 General Strategy Screener", use_container_width=True, type=gss_type,       key="nav_gss"):
                st.session_state.section = "general_strategy"
                st.rerun()
            if st.button("🏪 GURU SMART BUSINESS",       use_container_width=True, type=gsb_type,       key="nav_gsb"):
                st.session_state.section = "guru_smart_business"
                st.rerun()
            if st.button("📈 Long Term Holding Stocks Analysis", use_container_width=True, type=ltha_type, key="nav_ltha"):
                st.session_state.section = "ltha"
                st.rerun()
            if st.button("📊 Valuation Stocks Analysis",        use_container_width=True, type=valuation_type, key="nav_valuation"):
                st.session_state.section = "valuation_stocks"
                st.rerun()
            if st.button("📐 Post RD Screener",          use_container_width=True, type=bps_type,       key="nav_bps"):
                st.session_state.section = "base_price_screener"
                st.rerun()
            if st.button("📉 RSI Screener",              use_container_width=True, type=rsi_type,       key="nav_rsi"):
                st.session_state.section = "rsi_screener"
                st.rerun()
            if st.button("📈 Technicals",                use_container_width=True, type=tech_type,      key="nav_tech"):
                st.session_state.section = "technicals"
                st.rerun()
            if st.button("🐢 Turtle Trading",            use_container_width=True, type=tt_type,        key="nav_tt"):
                st.session_state.section = "turtle_trading"
                st.rerun()

        st.markdown("---")

        # ── Portfolio section ─────────────────────────────────────────────────
        with st.expander("💼 Portfolio", expanded=_port_expanded):
            if st.button("💼 My Holdings",         use_container_width=True, type=holdings_type,  key="nav_holdings"):
                st.session_state.section = "my_holdings"
                st.rerun()
            if st.button("🟢 Firstok Holdings",    use_container_width=True, type=firstok_type,   key="nav_firstok"):
                st.session_state.section = "firstok_holdings"
                st.rerun()
            if st.button("📊 Definedge Holdings",  use_container_width=True, type=definedge_type, key="nav_definedge"):
                st.session_state.section = "definedge_holdings"
                st.rerun()
            if st.button("💫 Dhan Holdings",       use_container_width=True, type=dhan_type,      key="nav_dhan"):
                st.session_state.section = "dhan_holdings"
                st.rerun()
            if st.button("🟡 Zerodha Holdings",    use_container_width=True, type=zerodha_type,   key="nav_zerodha"):
                st.session_state.section = "zerodha_holdings"
                st.rerun()
            pkj_type = "primary" if active == "paiso_ka_jungle" else "secondary"
            if st.button("🌳 Firstock Paiso Ka Jungle", use_container_width=True, type=pkj_type, key="nav_pkj"):
                st.session_state.section = "paiso_ka_jungle"
                st.rerun()

        st.markdown("---")

        # ── Scan history ─────────────────────────────────────────────────────
        if st.session_state.section == "fundamentals":
            with st.expander("📂 My Scans", expanded=True):
                user_phone = user["phone_number"]
                sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="fundamentals")
                if sessions:
                    for s in sessions:
                        icon = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(label, key=f"load_{s['id']}",
                                         help=f"{s['scan_name']} — {ts}",
                                         use_container_width=True):
                                _load_scan_session(s)
                                st.session_state.section = "fundamentals"
                                st.session_state.page = "dashboard"
                                st.rerun()
                        with c_del:
                            if st.button("🗑", key=f"del_{s['id']}", help="Delete"):
                                _delete_saved_scan(s, user_phone)
                                st.rerun()
                else:
                    _shared = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="fundamentals")
                    if _shared:
                        st.caption("📌 Admin default data loaded automatically.")
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="fundamentals")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No saved scans yet.")
            st.markdown("---")

        elif st.session_state.section == "ltha":
            user_phone = user["phone_number"]
            with st.expander("📂 My LTHA Scans", expanded=True):
                ltha_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="ltha")
                if ltha_sessions:
                    for s in ltha_sessions:
                        icon = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(label, key=f"ltha_load_{s['id']}",
                                         help=f"{s['scan_name']} — {ts}",
                                         use_container_width=True):
                                _load_ltha_session(s)
                                st.session_state.section = "ltha"
                                st.rerun()
                        with c_del:
                            if st.button("🗑", key=f"ltha_del_{s['id']}", help="Delete"):
                                _delete_saved_scan(s, user_phone, "ltha")
                                st.rerun()
                else:
                    st.caption("No LTHA scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "valuation_stocks":
            user_phone = user["phone_number"]
            with st.expander("📂 My Valuation Scans", expanded=True):
                _val_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="valuation")
                if _val_sessions:
                    for s in _val_sessions:
                        icon = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(label, key=f"val_load_{s['id']}",
                                         help=f"{s['scan_name']} — {ts}",
                                         use_container_width=True):
                                _load_valuation_session(s)
                                st.session_state.section = "valuation_stocks"
                                st.rerun()
                        with c_del:
                            if st.button("🗑", key=f"val_del_{s['id']}", help="Delete"):
                                _delete_saved_scan(s, user_phone, "valuation")
                                st.rerun()
                else:
                    st.caption("No Valuation scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "technicals":
            user_phone = user["phone_number"]
            with st.expander("📂 My Saved Scans", expanded=True):
                with st.expander("📊 DMA Scans", expanded=False):
                    dma_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="dma")
                    if dma_sessions:
                        for s in dma_sessions:
                            icon = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"dma_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_dma_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"dma_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "dma")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="dma")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No DMA scans saved yet.")

                with st.expander("📈 EMA Scans", expanded=False):
                    ema_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="ema")
                    if ema_sessions:
                        for s in ema_sessions:
                            icon = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"ema_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_ema_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"ema_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "ema")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="ema")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No EMA scans saved yet.")

                with st.expander("🟢 GURU BUY Scans", expanded=False):
                    guru_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="guru_buy")
                    if guru_sessions:
                        for s in guru_sessions:
                            icon = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"gb_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_guru_buy_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"gb_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "guru")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="guru_buy")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No GURU BUY scans saved yet.")

                with st.expander("💹 SMC Zone Scans", expanded=False):
                    alert_syms = st.session_state.get("smc_alert_stocks", [])
                    if alert_syms:
                        dark = st.session_state.get("dark_mode", False)
                        badge_bg = "#052e16" if dark else "#dcfce7"
                        badge_c  = "#16a34a"
                        names = ", ".join(d.symbol for d in alert_syms)
                        st.markdown(
                            f"<div style='background:{badge_bg};border:1px solid {badge_c};"
                            f"border-radius:8px;padding:0.5rem 0.8rem;margin-bottom:0.5rem;"
                            f"font-size:0.82rem;color:{badge_c};font-weight:700;'>"
                            f"🚨 MUST BUY ({len(alert_syms)}): {names}</div>",
                            unsafe_allow_html=True,
                        )
                    smc_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="smc")
                    if smc_sessions:
                        for s in smc_sessions:
                            icon = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"smc_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_smc_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"smc_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "smc")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="smc")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No SMC Zone scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "guru_smart_business":
            user_phone = user["phone_number"]
            with st.expander("📂 My Saved Scans", expanded=True):
                with st.expander("🏪 Daily Dukaan Scans", expanded=False):
                    dd_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="daily_dukaan")
                    if dd_sessions:
                        for s in dd_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"dd_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_dd_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"dd_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "dd")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="daily_dukaan")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No Daily Dukaan scans saved yet.")

                with st.expander("🌱 Life Long ETF Scans", expanded=False):
                    ll_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="ll_etf")
                    if ll_sessions:
                        for s in ll_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"ll_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_ll_etf_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"ll_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "ll_etf")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="ll_etf")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No Life Long ETF scans saved yet.")

                with st.expander("🌳 Eshwarana Fruit Forest Scans", expanded=False):
                    eff_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="eff")
                    if eff_sessions:
                        for s in eff_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"eff_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_eff_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"eff_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "eff")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="eff")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No Eshwarana Fruit Forest scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "etf_strategy":
            user_phone = user["phone_number"]
            with st.expander("📂 My ETF magic SIP scans", expanded=False):
                etf_magic_sip_sessions = db.get_scan_sessions(
                    user_phone, limit=15, scan_type="etf_magic_sip"
                )
                if etf_magic_sip_sessions:
                    for s in etf_magic_sip_sessions:
                        icon = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(
                                label,
                                key=f"etf_magic_sip_load_{s['id']}",
                                help=f"{s['scan_name']} — {ts}",
                                use_container_width=True,
                            ):
                                _load_etf_magic_sip_session(s)
                                st.rerun()
                        with c_del:
                            if st.button(
                                "🗑",
                                key=f"etf_magic_sip_del_{s['id']}",
                                help="Delete",
                            ):
                                _delete_saved_scan(s, user_phone, "etf_magic_sip")
                                st.rerun()
                else:
                    shared_sessions = db.get_scan_sessions(
                        _SHARED_PHONE, limit=1, scan_type="etf_magic_sip"
                    )
                    st.caption(
                        "📌 Admin default data loaded automatically."
                        if shared_sessions
                        else "No ETF Magic SIP scans saved yet."
                    )
            st.markdown("---")
            with st.expander("📂 My 20DMA ETF Scans", expanded=True):
                etf_dma_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="etf_dma")
                if etf_dma_sessions:
                    for s in etf_dma_sessions:
                        icon  = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts    = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(label, key=f"etf_dma_load_{s['id']}",
                                         help=f"{s['scan_name']} — {ts}",
                                         use_container_width=True):
                                _load_etf_dma_session(s)
                                st.rerun()
                        with c_del:
                            if st.button("🗑", key=f"etf_dma_del_{s['id']}", help="Delete"):
                                _delete_saved_scan(s, user_phone, "etf_dma")
                                st.rerun()
                else:
                    _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="etf_dma")
                    if _sh:
                        st.caption("📌 Admin default data loaded automatically.")
                    else:
                        st.caption("No 20DMA ETF scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "reverse_db":
            user_phone = user["phone_number"]
            with st.expander("📂 My GURU Reverse BOX Scans", expanded=True):
                rdb_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="reverse_db")
                if rdb_sessions:
                    for s in rdb_sessions:
                        icon  = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts    = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(label, key=f"reverse_db_load_{s['id']}",
                                         help=f"{s['scan_name']} — {ts}",
                                         use_container_width=True):
                                _load_etf_dma_session(s, "reverse_db")
                                st.rerun()
                        with c_del:
                            if st.button("🗑", key=f"reverse_db_del_{s['id']}", help="Delete"):
                                _delete_saved_scan(s, user_phone, "reverse_db")
                                st.rerun()
                else:
                    st.caption("No GURU Reverse BOX scans saved yet.")
            st.markdown("---")

        elif st.session_state.section in ("bullish_candle", "heikin_ashi", "etf_shop"):
            user_phone = user["phone_number"]
            _cs_type = st.session_state.section
            _cs_cfg = _CANDLE_PAGES.get(_cs_type) or {"label": "GURU ETF SHOP"}
            with st.expander(f"📂 My {_cs_cfg['label'].replace(' Scanner', '')} Scans", expanded=True):
                bc_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type=_cs_type)
                if bc_sessions:
                    for s in bc_sessions:
                        icon  = "📁" if "." in s["scan_name"] else "📝"
                        label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                        ts    = _scan_ts(s)
                        c_load, c_del = st.columns([5, 1])
                        with c_load:
                            if st.button(label, key=f"{_cs_type}_load_{s['id']}",
                                         help=f"{s['scan_name']} — {ts}", use_container_width=True):
                                _load_darvas_session(s, _cs_type)
                                st.rerun()
                        with c_del:
                            if st.button("🗑", key=f"{_cs_type}_del_{s['id']}", help="Delete"):
                                _delete_saved_scan(s, user_phone, _cs_type)
                                st.rerun()
                else:
                    st.caption(f"No {_cs_cfg['label'].replace(' Scanner', '')} scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "rsi_screener":
            user_phone = user["phone_number"]
            with st.expander("📂 My Saved Scans", expanded=True):
                with st.expander("📉 Stock RSI Scans", expanded=False):
                    rsi_s_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="rsi_stock")
                    if rsi_s_sessions:
                        for s in rsi_s_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"rsi_s_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_rsi_session(s, "rsi_stock")
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"rsi_s_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "rsi_stock")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="rsi_stock")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No Stock RSI scans saved yet.")

                with st.expander("📉 ETF RSI Scans", expanded=False):
                    rsi_e_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="rsi_etf")
                    if rsi_e_sessions:
                        for s in rsi_e_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"rsi_e_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_rsi_session(s, "rsi_etf")
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"rsi_e_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "rsi_etf")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="rsi_etf")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No ETF RSI scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "nicolas_darvas":
            user_phone = user["phone_number"]
            with st.expander("📂 My Saved Scans", expanded=True):
                with st.expander("📦 NIFTY50 GURU Magic BOX Scans", expanded=False):
                    darvas_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="darvas")
                    if darvas_sessions:
                        for s in darvas_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"darvas_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_darvas_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"darvas_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "darvas")
                                    st.rerun()
                    else:
                        _sh = db.get_scan_sessions(_SHARED_PHONE, limit=1, scan_type="darvas")
                        if _sh:
                            st.caption("📌 Admin default data loaded automatically.")
                        else:
                            st.caption("No GURU Magic BOX scans saved yet.")

                with st.expander("📦 NIFTYNEXT50 GURU Magic BOX Scans", expanded=False):
                    nn50_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="darvas_nn50")
                    if nn50_sessions:
                        for s in nn50_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"darvas_nn50_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_darvas_session(s, "darvas_nn50")
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"darvas_nn50_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "darvas_nn50")
                                    st.rerun()
                    else:
                        st.caption("No NIFTYNEXT50 GURU Magic BOX scans saved yet.")

                with st.expander("🏢 REIT & InvIT Scans", expanded=False):
                    reit_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="reit")
                    if reit_sessions:
                        for s in reit_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"reit_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_reit_session(s)
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"reit_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "reit")
                                    st.rerun()
                    else:
                        st.caption("No REIT & InvIT scans saved yet.")
            st.markdown("---")

        elif st.session_state.section == "khazana":
            user_phone = user["phone_number"]
            with st.expander("📂 My Saved Scans", expanded=True):
                with st.expander("📦 GURU POM NIFTY50 Scans", expanded=False):
                    kh_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="khazana")
                    if kh_sessions:
                        for s in kh_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"khazana_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_darvas_session(s, "khazana")
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"khazana_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "khazana")
                                    st.rerun()
                    else:
                        st.caption("No GURU POM NIFTY50 scans saved yet.")

                with st.expander("📦 GURU POM BANKNIFTY Scans", expanded=False):
                    bn_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="pom_banknifty")
                    if bn_sessions:
                        for s in bn_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"pom_banknifty_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_darvas_session(s, "pom_banknifty")
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"pom_banknifty_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "pom_banknifty")
                                    st.rerun()
                    else:
                        st.caption("No GURU POM BANKNIFTY scans saved yet.")

                with st.expander("📦 Gold and Silver Scans", expanded=False):
                    gs_sessions = db.get_scan_sessions(user_phone, limit=15, scan_type="gold_silver")
                    if gs_sessions:
                        for s in gs_sessions:
                            icon  = "📁" if "." in s["scan_name"] else "📝"
                            label = f"{icon} {s['scan_name'][:22]} ({s['symbol_count']})"
                            ts    = _scan_ts(s)
                            c_load, c_del = st.columns([5, 1])
                            with c_load:
                                if st.button(label, key=f"gold_silver_load_{s['id']}",
                                             help=f"{s['scan_name']} — {ts}",
                                             use_container_width=True):
                                    _load_darvas_session(s, "gold_silver")
                                    st.rerun()
                            with c_del:
                                if st.button("🗑", key=f"gold_silver_del_{s['id']}", help="Delete"):
                                    _delete_saved_scan(s, user_phone, "gold_silver")
                                    st.rerun()
                    else:
                        st.caption("No Gold and Silver scans saved yet.")
            st.markdown("---")

        if user.get("is_admin"):
            if st.button("⚙️ Admin Panel", use_container_width=True, type="primary", key="nav_admin"):
                st.session_state.section = "admin"
                st.rerun()
            from src.ui import stable_tabs as _stabs
            if not _stabs.SUPPORTED:
                st.warning(f"Streamlit {st.__version__} is older than {_stabs.MIN_STREAMLIT}: a tab jumps back to the first one "
                           "after some actions. Reboot the app so it installs the version in requirements.txt.")

        if st.button("🚪 Logout", use_container_width=True):
            _tok = st.query_params.get("_s", "")
            if _tok:
                _revoke_session_token(_tok)
            _clear_auth_cookie()   # remove browser cookie so reload shows login
            for k in list(st.session_state.keys()):
                del st.session_state[k]
            st.query_params.clear()
            st.rerun()

        st.markdown("---")
        # ── Auto-refresh timestamp + manual refresh button ───────────────────
        import os as _rfs_os
        from datetime import datetime as _rfs_dt
        _rfs_root   = _rfs_os.path.dirname(_rfs_os.path.abspath(__file__))
        _auto_ts    = ""
        _manual_ts  = ""
        try:
            _p = _rfs_os.path.join(_rfs_root, ".last_midnight_refresh")
            if _rfs_os.path.exists(_p):
                _auto_ts = _rfs_dt.fromisoformat(open(_p).read().strip()).strftime(
                    "%d %b %Y, %I:%M %p IST"
                )
        except Exception:
            pass
        try:
            _p = _rfs_os.path.join(_rfs_root, ".last_manual_refresh")
            if _rfs_os.path.exists(_p):
                _manual_ts = _rfs_dt.fromisoformat(open(_p).read().strip()).strftime(
                    "%d %b %Y, %I:%M %p IST"
                )
        except Exception:
            pass
        if not _auto_ts:   # local stamp file is lost on redeploy — fall back to the DB marker
            try:
                _m = db.get_system_setting("last_data_refresh_at")
                if _m:
                    _auto_ts = _rfs_dt.fromisoformat(_m).strftime("%d %b %Y, %I:%M %p IST")
            except Exception:
                pass
        st.caption(f"🕛 Auto-refresh: {_auto_ts or 'not yet run'}")
        if _manual_ts:
            st.caption(f"🔄 Manual: {_manual_ts}")
        if st.button("🔄 Refresh All Data Now", use_container_width=True,
                     key="sidebar_manual_refresh"):
            with st.spinner("Refreshing all sections… (may take 4-6 min)"):
                try:
                    from scripts.midnight_refresh import run_manual_refresh as _run_mr
                    _run_mr()
                    st.success("Refresh complete!")
                except Exception as _re:
                    st.error(f"Refresh failed: {_re}")
            for _k in (
                "ltha_data", "ltha_52w_data", "ltha_top20_fetched",
                "rsi_stock_data", "rsi_etf_data",
                "eff_data", "ll_etf_data", "dd_data", "etf_dma_data",
                "etf_magic_sip_data",
                "dma_data", "ema_data", "guru_data", "smc_data",
                "stock_data", "valuation_data",
                "tt_data", "darvas_data", "darvas_nn50_data", "khazana_data", "pom_banknifty_data", "gold_silver_data", "reverse_db_data", "reit_data",
                "bullish_candle_data", "heikin_ashi_data", "etf_shop_data",
            ):
                st.session_state.pop(_k, None)
            st.rerun()

        st.markdown("---")
        import os as _os
        _pledging_configured = bool(
            _os.environ.get("SCREENER_USERNAME") or _os.environ.get("SCREENER_EMAIL")
        )
        if not _pledging_configured:
            try:
                _cfg = st.secrets.get("screener", {})
                _pledging_configured = bool(_cfg.get("username") or _cfg.get("email"))
                # Also check top-level keys (user may enter without [screener] section)
                if not _pledging_configured:
                    _pledging_configured = bool(
                        st.secrets.get("username") or st.secrets.get("email") or st.secrets.get("SCREENER_USERNAME")
                    )
            except Exception:
                pass
        if _pledging_configured:
            st.caption("🔐 screener.in login active — full data + Pledged % enabled")
        else:
            st.warning(
                "⚠️ **screener.in not logged in.**  \n"
                "Add credentials as environment variables (`SCREENER_USERNAME`, `SCREENER_PASSWORD`), "
                "or in Streamlit Cloud Secrets:  \n"
                "```\n[screener]\nusername = \"your@email.com\"\n"
                "password = \"yourpassword\"\n```  \n"
                "Without login, screener.in may block the server and show None values.",
                icon=None,
            )


# ── Dashboard ─────────────────────────────────────────────────────────────────

def render_dashboard():
    st.markdown("## 📈 Fundamental Stock Scanner")

    # Auto-load the most recent saved scan when user returns
    _auto_restore_scan("stock_data", _load_scan_session, "fundamentals")

    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key="scan_m")
        with c2:
            st.caption("Use NSE symbols. Single stock → detailed card view. Multiple → table.")
        if scan_btn and txt.strip():
            st.session_state["_pending_scan_name"] = f"Manual — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader("Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
                               label_visibility="collapsed")
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key="scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # Fetch new symbols
    if symbols:
        scan_name = st.session_state.pop("_pending_scan_name", "Manual Scan")
        st.markdown(
            f"**Scanning {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        # Only save file uploads to history; single/manual scans are not stored
        _do_fetch(symbols, scan_name, save_to_history=True)

    # Handle refresh request (triggered from results view)
    if st.session_state._do_refresh:
        st.session_state._do_refresh = False
        syms = st.session_state.last_scan_symbols
        if not syms and st.session_state.stock_data:
            syms = [s.symbol for s in st.session_state.stock_data]
        if syms:
            scan_name = st.session_state.get("active_scan_name") or "Refresh"
            st.markdown(f"**Refreshing {len(syms)} symbol(s)…**")
            # Refresh bypasses cache and saves the fresh data back to the database
            _do_fetch(syms, scan_name, save_to_history=True, force_refresh=True)

    # Render results
    data = st.session_state.stock_data
    if not data:
        return

    # Warn if loaded from saved scan (PEG/EV/EBITDA missing) — prompt a Refresh
    if len(data) > 1:
        missing_peg = sum(1 for s in data if s.peg_ratio is None and not s.error)
        if missing_peg > len(data) // 2:
            st.info(
                "ℹ️ This scan was saved before PEG & EV/EBITDA data was available. "
                "Click **🔄 Refresh** below to reload fresh data with these columns."
            )

    if len(data) == 1:
        _render_single_card(data[0])
    else:
        _render_table(data)


# ── Single-stock card view ────────────────────────────────────────────────────

def _render_single_card(s: StockData):
    if s.error:
        st.error(f"❌ Could not fetch data for **{s.symbol}**: {s.error}")
        return

    dark = st.session_state.dark_mode
    card_bg = "#161b22" if dark else "#ffffff"
    border_c = "#30363d" if dark else "#dde3ec"
    label_c = "#8b949e" if dark else "#6b7280"
    val_c = "#c9d1d9" if dark else "#111827"
    name_c = "#58a6ff" if dark else "#1f4e79"

    pct = s.price_change_pct
    pct_color = _chg_color(pct)
    pct_arrow = _chg_arrow(pct)
    pct_str = f"{pct_arrow} {abs(pct):.2f}%" if pct is not None else "—"

    # Build company abbreviation for the logo placeholder
    abbr = "".join(w[0] for w in (s.nse_code or s.symbol).split()[:3]).upper()[:3]

    # Header links
    links_html = ""
    if s.bse_code:
        links_html += f'<span style="margin-right:16px;color:#2563eb;font-size:0.85rem">🔗 BSE: {s.bse_code}</span>'
    nse_code = s.nse_code or s.symbol
    links_html += f'<span style="margin-right:16px;color:#2563eb;font-size:0.85rem">🔗 NSE: {nse_code}</span>'

    # Header card
    st.markdown(f"""
    <div style="background:{card_bg};border:1px solid {border_c};border-radius:16px;
                padding:1.5rem 2rem;margin-bottom:1rem;">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:1rem;">
        <div style="display:flex;align-items:center;gap:1rem;">
          <div style="width:56px;height:56px;border-radius:12px;background:#1f4e79;
                      display:flex;align-items:center;justify-content:center;
                      color:white;font-weight:700;font-size:1rem;flex-shrink:0;">
            {abbr}
          </div>
          <div>
            <div style="font-size:1.6rem;font-weight:700;color:{name_c};line-height:1.2;">
              {s.company_name}
            </div>
            <div style="margin-top:4px">{links_html}</div>
          </div>
        </div>
        <div style="text-align:right;">
          <div style="font-size:1.8rem;font-weight:700;color:{val_c};">
            ₹ {s.current_price:,.0f}
          </div>
          <div style="font-size:1rem;font-weight:600;color:{pct_color};">{pct_str}</div>
          <div style="font-size:0.8rem;color:{label_c};margin-top:2px;">
            {s.data_as_of or "—"}
          </div>
        </div>
      </div>
    </div>
    """, unsafe_allow_html=True)

    # Metric grid helper
    def metric_cell(label, value, unit=""):
        v_str = f"{value}{unit}" if value is not None else "—"
        return f"""
        <div style="background:{card_bg};border:1px solid {border_c};border-radius:10px;
                    padding:0.85rem 1rem;">
          <div style="font-size:0.78rem;color:{label_c};margin-bottom:4px;">{label}</div>
          <div style="font-size:1.05rem;font-weight:600;color:{val_c};">{v_str}</div>
        </div>"""

    def row_html(*cells):
        inner = "".join(cells)
        return f'<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:0.6rem;margin-bottom:0.6rem;">{inner}</div>'

    high_low = (
        f"₹ {s.high_52w:,.0f} / {s.low_52w:,.0f}"
        if s.high_52w and s.low_52w else "—"
    )
    pe_str = f"{s.stock_pe:.1f}" if s.stock_pe else "—"
    bv_str = f"₹ {s.book_value:.0f}" if s.book_value else "—"
    dy_str = f"{s.dividend_yield:.2f} %" if s.dividend_yield else "—"
    roce_str = f"{s.roce:.1f} %" if s.roce else "—"
    roe_str = f"{s.roe:.1f} %" if s.roe else "—"
    fv_str = f"₹ {s.face_value:.2f}" if s.face_value else "—"
    nsps_str = f"₹ {s.nsps:.0f}" if s.nsps else "—"
    pnsps_str = f"{s.pnsps:.2f}" if s.pnsps else "—"
    pts_str = f"{s.price_to_sales:.2f}" if s.price_to_sales else "—"
    ptb_str = f"{s.pb_ratio:.2f}" if s.pb_ratio else "—"
    ronw_str = f"{s.ronw:.1f} %" if s.ronw else "—"
    pronw_str = f"{s.pronw:.1f}" if s.pronw else "—"
    ev_str = f"{s.ev_ebitda:.1f}" if s.ev_ebitda else "—"
    mpe_str = f"{s.median_pe_5y:.1f}" if s.median_pe_5y else "—"
    peg_str = f"{s.peg_ratio:.2f}" if s.peg_ratio else "—"
    debt_str = f"₹ {s.debt:,.0f} Cr" if s.debt else "—"

    grid = ""
    grid += row_html(
        metric_cell("Market Cap", s.market_cap or "—"),
        metric_cell("Current Price", f"₹ {s.current_price:,.0f}" if s.current_price else "—"),
        metric_cell("High / Low", high_low),
    )
    grid += row_html(
        metric_cell("Stock P/E", pe_str),
        metric_cell("Book Value", bv_str),
        metric_cell("Dividend Yield", dy_str),
    )
    grid += row_html(
        metric_cell("ROCE", roce_str),
        metric_cell("ROE", roe_str),
        metric_cell("Face Value", fv_str),
    )
    grid += row_html(
        metric_cell("NSPS", nsps_str),
        metric_cell("PNSPS", pnsps_str),
        metric_cell("Price to Sales", pts_str),
    )
    grid += row_html(
        metric_cell("Price to Earning", pe_str),
        metric_cell("Price to Book Value", ptb_str),
        metric_cell("Return on Equity", roe_str),
    )
    grid += row_html(
        metric_cell("EV / EBITDA", ev_str),
        metric_cell("RONW", ronw_str),
        metric_cell("PRONW", pronw_str),
    )
    grid += row_html(
        metric_cell("Median P/E (5Y)", mpe_str),
        metric_cell("PEG Ratio", peg_str),
        metric_cell("Total Debt", debt_str),
    )

    st.markdown(grid, unsafe_allow_html=True)

    # Source & timestamp footer
    ts_str = _fmt_fetched_at()
    fetched_label = f"App fetched: {ts_str}" if ts_str else "App fetched: —"
    st.markdown(
        f"<p style='color:{label_c};font-size:0.78rem;margin-top:0.5rem;'>"
        f"Data source: {s.data_source} &nbsp;·&nbsp; "
        f"screener.in updated: {s.data_as_of or '—'} &nbsp;·&nbsp; "
        f"🕐 {fetched_label}"
        f"</p>",
        unsafe_allow_html=True,
    )

    st.markdown("---")

    # ── Refresh + Navigation buttons ──────────────────────────────────────────
    nse_sym   = s.nse_code or s.symbol
    nse_url   = f"https://www.nseindia.in/get-quotes/equity?symbol={nse_sym}"
    tv_url    = f"https://in.tradingview.com/chart/?symbol=NSE%3A{nse_sym}&interval=D"
    sc_url    = f"https://www.screener.in/company/{s.symbol}/"

    st.markdown("**🔗 Open in:**")
    nc1, nc2, nc3, nc4, nc5 = st.columns([2, 2, 2, 2, 2])
    with nc1:
        st.link_button("📈 NSE Chart", nse_url, use_container_width=True, type="primary")
    with nc2:
        st.link_button("📊 TradingView", tv_url, use_container_width=True)
    with nc3:
        st.link_button("🔍 Screener.in", sc_url, use_container_width=True)
    with nc4:
        if st.button("📋 Table View", use_container_width=True):
            _render_table(st.session_state.stock_data)
    with nc5:
        if st.button("🔄 Refresh", use_container_width=True, type="primary",
                     help="Clear cache and re-fetch latest data from screener.in"):
            cache_manager.invalidate(s.symbol)
            st.session_state._do_refresh = True
            st.rerun()


# ── Filter + Sort toolbar (reusable across all tables) ───────────────────────

def _df_filter_sort(df: pd.DataFrame, key: str) -> pd.DataFrame:
    """Renders a collapsible filter+sort toolbar above a table, returns the filtered/sorted df."""
    with st.expander("🔍 Filter & Sort", expanded=False):
        c1, c2, c3 = st.columns([3, 2, 1])
        with c1:
            search = st.text_input(
                "Search (Symbol / Company)",
                placeholder="e.g. HDFC or Bank...",
                key=f"_flt_search_{key}",
                label_visibility="collapsed",
            )
        with c2:
            numeric_cols = [c for c in df.columns
                            if pd.api.types.is_numeric_dtype(df[c]) and df[c].notna().any()]
            sort_by = st.multiselect(
                "Sort columns",
                options=numeric_cols,
                key=f"_flt_sort_{key}",
                placeholder="Pick column(s) to sort by…",
                label_visibility="collapsed",
            )
        with c3:
            sort_asc = st.checkbox("Asc ↑", value=False, key=f"_flt_asc_{key}")

        # Numeric range filters — up to 8 populated numeric columns
        range_candidates = [c for c in numeric_cols if df[c].notna().sum() > 1][:8]
        active_ranges: list = []
        if range_candidates:
            st.markdown("**Range filters** (leave at extremes to include all):")
            rcols = st.columns(min(4, len(range_candidates)))
            for i, col in enumerate(range_candidates):
                col_data = df[col].dropna()
                if col_data.empty:
                    continue
                mn, mx = float(col_data.min()), float(col_data.max())
                if mn >= mx:
                    continue
                with rcols[i % 4]:
                    rng = st.slider(
                        col, mn, mx, (mn, mx),
                        key=f"_flt_rng_{key}_{col}",
                        format="%.1f",
                    )
                    if rng != (mn, mx):
                        active_ranges.append((col, rng[0], rng[1]))

        # Apply text search
        if search:
            mask = pd.Series(False, index=df.index)
            for col in ("Symbol", "Company", "symbol", "company", "Company Name"):
                if col in df.columns:
                    mask |= df[col].astype(str).str.contains(search, case=False, na=False)
            df = df[mask]

        # Apply range filters
        for col, lo, hi in active_ranges:
            df = df[(df[col].isna()) | ((df[col] >= lo) & (df[col] <= hi))]

        # Apply sort
        if sort_by:
            valid = [c for c in sort_by if c in df.columns]
            if valid:
                df = df.sort_values(valid, ascending=sort_asc)

    return df.reset_index(drop=True)


# ── Multi-stock table view ────────────────────────────────────────────────────

def _render_table(stock_list: list):
    rows = []
    for s in stock_list:
        chg = f"{_chg_arrow(s.price_change_pct)} {abs(s.price_change_pct):.2f}%" if s.price_change_pct is not None else "—"
        rows.append({
            "Symbol":               s.symbol,
            "Company":              s.company_name,
            "Current Price (₹)":    s.current_price,
            "Change %":             chg,
            "As of":                s.data_as_of or "—",
            "Market Cap":           s.market_cap or "—",
            "Book Value (₹)":       s.book_value,
            "ROCE %":               s.roce,
            "ROE %":                s.roe,
            "RONW %":               s.ronw,
            "Stock P/E":            s.stock_pe,
            "P/B":                  s.pb_ratio,
            "NSPS (₹)":             s.nsps,
            "PNSPS":                s.pnsps,
            "P/S":                  s.price_to_sales,
            "EV/EBITDA":            s.ev_ebitda,
            "PEG":                  s.peg_ratio,
            "PRONW":                s.pronw,
            "Div Yield %":      s.dividend_yield,
            "Face Value (₹)":   s.face_value,
            # ── 8 New columns ──
            "Pledged %":            getattr(s, "promoter_pledging", None),
            "EPS (₹)":              s.eps,
            "Enterprise Value (Cr)": getattr(s, "enterprise_value", None),
            "P/E":                  s.stock_pe,
            "P/ROE":                getattr(s, "p_roe", None),
            "LTVI":                 getattr(s, "ltvi", None),
            "Debt/Equity":          getattr(s, "debt_equity", None),
            "Oper. Profit (Cr)":    getattr(s, "operating_profit", None),
            # ── 4 Additional columns ──
            "Sales (Cr)":           getattr(s, "sales_cr", None),
            "Shares (Cr)":          getattr(s, "num_shares_cr", None),
            "Marking":              getattr(s, "marking", None),
            "Qtr Profit Var %":     getattr(s, "qtr_profit_var", None),
        })
        if s.error:
            rows[-1]["Error"] = s.error

    df = pd.DataFrame(rows)
    df = _df_filter_sort(df, "fundamentals")

    st.markdown("---")

    # Results header: title + fetched timestamp + save + refresh button
    h1, h2, h3, h4 = st.columns([3, 2, 1, 1])
    with h1:
        st.markdown(f"### 📊 Results — {len(df)} stock(s)")
    with h2:
        ts_str = _fmt_fetched_at()
        if ts_str:
            st.markdown(
                f"<p style='margin-top:0.6rem;color:gray;font-size:0.85rem;'>🕐 Fetched: {ts_str}</p>",
                unsafe_allow_html=True,
            )
    with h3:
        if st.button("💾 Save", key="save_fund_table", use_container_width=True,
                     help="Save current results to your account"):
            if st.session_state.get("stock_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.stock_data]
                _save_scan(_u, _n, _d, scan_type="fundamentals")
                st.toast("✅ Saved!", icon="💾")
    with h4:
        if st.button("🔄 Refresh", key="refresh_table", use_container_width=True, type="primary",
                     help="Clear cache and re-fetch latest data from screener.in"):
            for s in stock_list:
                cache_manager.invalidate(s.symbol)
            st.session_state._do_refresh = True
            st.rerun()

    # Summary row
    pe_ok   = df["Stock P/E"].dropna()
    roce_ok = df["ROCE %"].dropna()
    retrieved = df["Current Price (₹)"].notna().sum()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Stocks Scanned", len(df))
    c2.metric("Data Retrieved", int(retrieved))
    c3.metric("Avg P/E", f"{pe_ok.mean():.1f}" if not pe_ok.empty else "—")
    c4.metric("Avg ROCE %", f"{roce_ok.mean():.1f}" if not roce_ok.empty else "—")

    st.markdown("---")

    # Export buttons
    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"guru_scan_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"guru_scan_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx")
        except Exception:
            pass

    evt = st.dataframe(
        df, width='stretch', hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        column_config={
            "Symbol":               st.column_config.TextColumn("Symbol", width="small"),
            "Company":              st.column_config.TextColumn("Company", width="medium"),
            "Current Price (₹)":    st.column_config.NumberColumn("Current Price (₹)", format="₹%.2f"),
            "Change %":             st.column_config.TextColumn("Change %", width="small"),
            "As of":                st.column_config.TextColumn("As of", width="small"),
            "Market Cap":           st.column_config.TextColumn("Market Cap"),
            "Book Value (₹)":       st.column_config.NumberColumn("Book Value", format="₹%.2f"),
            "ROCE %":               st.column_config.NumberColumn("ROCE %", format="%.2f"),
            "ROE %":                st.column_config.NumberColumn("ROE %", format="%.2f"),
            "RONW %":               st.column_config.NumberColumn("RONW %", format="%.2f"),
            "Stock P/E":            st.column_config.NumberColumn("Stock P/E", format="%.2f"),
            "P/B":                  st.column_config.NumberColumn("P/B", format="%.2f"),
            "NSPS (₹)":             st.column_config.NumberColumn("NSPS (₹)", format="₹%.2f"),
            "PNSPS":                st.column_config.NumberColumn("PNSPS", format="%.2f"),
            "P/S":                  st.column_config.NumberColumn("P/S", format="%.2f"),
            "PEG":                  st.column_config.NumberColumn("PEG", format="%.2f"),
            "EV/EBITDA":            st.column_config.NumberColumn("EV/EBITDA", format="%.2f"),
            "PRONW":                st.column_config.NumberColumn("PRONW", format="%.2f"),
            "Div Yield %":          st.column_config.NumberColumn("Div Yield %", format="%.2f"),
            "Face Value (₹)":       st.column_config.NumberColumn("Face Value (₹)", format="₹%.2f"),
            # ── 8 New columns ──
            "Pledged %":            st.column_config.NumberColumn("Pledged %", format="%.2f",
                                        help="% of promoter shares pledged (data not publicly available from screener.in without login — shows N/A)"),
            "EPS (₹)":              st.column_config.NumberColumn("EPS (₹)", format="₹%.2f"),
            "Enterprise Value (Cr)": st.column_config.NumberColumn("Enterprise Value (Cr)", format="%.0f"),
            "P/E":                  st.column_config.NumberColumn("P/E", format="%.2f"),
            "P/ROE":                st.column_config.NumberColumn("P/ROE",  format="%.2f",
                                        help="Current Price ÷ ROE% — lower = better value"),
            "LTVI":                 st.column_config.NumberColumn("LTVI",   format="%.2f",
                                        help="Long-Term Value Index = P/B + P/EPS + P/ROE + P/NSPS; lower = cheaper"),
            "Debt/Equity":          st.column_config.NumberColumn("Debt/Equity", format="%.2f"),
            "Oper. Profit (Cr)":    st.column_config.NumberColumn("Oper. Profit (Cr)", format="%.0f"),
            # ── 4 Additional columns ──
            "Sales (Cr)":           st.column_config.NumberColumn("Sales (Cr)", format="%.0f",
                                        help="Annual/TTM Revenue in Crores"),
            "Shares (Cr)":          st.column_config.NumberColumn("Shares (Cr)", format="%.2f",
                                        help="Number of equity shares outstanding in Crores"),
            "Marking":              st.column_config.NumberColumn("Marking", format="%.2f",
                                        help="P/E + P/B + Price/Sales + EV/EBITDA — composite overvaluation indicator; lower = cheaper"),
            "Qtr Profit Var %":     st.column_config.NumberColumn("Qtr Profit Var %", format="%.2f",
                                        help="Latest quarter Net Profit YoY growth % (same quarter vs 1 year ago)"),
        },
    )
    st.caption("💡 Drag column headers to reorder. Click headers to sort. Use 🔍 Filter & Sort above for multi-column filtering.")

    # Row selection → navigation buttons
    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    selected_sym = None
    if selected_rows:
        idx = selected_rows[0]
        selected_sym = df.iloc[idx]["Symbol"]
        st.info(f"Selected: **{df.iloc[idx]['Company']}** ({selected_sym})")

    col_btn1, col_btn2, col_btn3, col_clr = st.columns([2, 2, 2, 2])
    with col_clr:
        if st.button("🗑️ Clear Results", key="clr_results"):
            _clear_results("stock_data")
            st.rerun()
    if selected_sym:
        nse_code_sel = selected_sym
        for _s in stock_list:
            if _s.symbol == selected_sym:
                nse_code_sel = _s.nse_code or _s.symbol
                break
        with col_btn1:
            st.link_button(
                "📈 NSE Chart",
                f"https://www.nseindia.in/get-quotes/equity?symbol={nse_code_sel}",
                width='stretch', type="primary",
            )
        with col_btn2:
            st.link_button(
                "📊 TradingView",
                f"https://in.tradingview.com/chart/?symbol=NSE%3A{nse_code_sel}&interval=D",
                width='stretch',
            )
        with col_btn3:
            st.link_button(
                "🔍 Screener.in",
                f"https://www.screener.in/company/{selected_sym}/",
                width='stretch',
            )
    else:
        with col_btn1:
            st.button("📈 NSE Chart", disabled=True, width='stretch', key="nse_dis")
        with col_btn2:
            st.button("📊 TradingView", disabled=True, width='stretch', key="tv_dis")
        with col_btn3:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key="scr_dis")
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")


# ── ETF Analysis ──────────────────────────────────────────────────────────────

def _render_etf_live_table(etf_list: list) -> list:
    """
    Render the NSE live ETF market data table.
    Columns match the NSE ETF page: Symbol, Underlying Asset, Open, High, Low,
    Prev Close, LTP, Indicative Close, Change (₹), % Change, NAV, 52W High, 52W Low,
    Volume, Value (Cr), 30D %, 1Y %.
    Returns list of symbols currently selected (for 'Run EMA on these' feature).
    """
    rows = []
    for d in etf_list:
        rows.append({
            "Symbol":           d.symbol,
            "Underlying Asset": d.assets or "—",
            "Series":           d.series or "EQ",
            "Open (₹)":         d.open,
            "High (₹)":         d.high,
            "Low (₹)":          d.low,
            "Prev Close (₹)":   d.prev_close,
            "LTP (₹)":          d.ltp,
            "Ind. Close (₹)":   d.indicative_close if d.indicative_close and d.indicative_close != 0 else None,
            # Two separate signed columns — positive shows +, negative shows −
            "Change (₹)":       d.change,
            "% Change":         d.pct_change,
            "NAV (₹)":          d.nav,
            "52W High (₹)":     d.week52_high,
            "52W Low (₹)":      d.week52_low,
            "Volume":           d.volume,
            "Value (Cr)":       d.traded_value_cr,
            "30D %":            d.pct_change_30d,
            "1Y %":             d.pct_change_365d,
        })

    df = pd.DataFrame(rows)
    df = _df_filter_sort(df, "etf_live")
    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    evt = st.dataframe(
        df, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="multi-row",
        key="etf_live_df",
        column_config={
            "Symbol":           txt_col("Symbol",           width="small"),
            "Underlying Asset": txt_col("Underlying Asset", width="large"),
            "Series":           txt_col("Series",           width="small"),
            "Open (₹)":         num_col("Open (₹)",         format="₹%.2f"),
            "High (₹)":         num_col("High (₹)",         format="₹%.2f"),
            "Low (₹)":          num_col("Low (₹)",          format="₹%.2f"),
            "Prev Close (₹)":   num_col("Prev Close (₹)",   format="₹%.2f"),
            "LTP (₹)":          num_col("LTP (₹)",          format="₹%.2f"),
            "Ind. Close (₹)":   num_col("Ind. Close (₹)",   format="₹%.2f"),
            "Change (₹)":       num_col("Change (₹)",       format="%+.2f",  width="small"),
            "% Change":         num_col("% Change",         format="%+.2f%%", width="small"),
            "NAV (₹)":          num_col("NAV (₹)",          format="₹%.4f"),
            "52W High (₹)":     num_col("52W High (₹)",     format="₹%.2f"),
            "52W Low (₹)":      num_col("52W Low (₹)",      format="₹%.2f"),
            "Volume":           num_col("Volume",           format="%d"),
            "Value (Cr)":       num_col("Value (Cr)",       format="₹%.2f Cr"),
            "30D %":            num_col("30D %",            format="%+.2f%%"),
            "1Y %":             num_col("1Y %",             format="%+.2f%%"),
        },
    )
    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    return [df.iloc[i]["Symbol"] for i in selected_rows]


def _render_etf_ema_table(ema_list: list) -> None:
    """Render EMA analysis table for ETFs (same layout as the EMA tab)."""
    rows = []
    for d in ema_list:
        total = sum(1 for x in [d.ema1, d.ema2, d.ema3, d.ema4, d.ema5, d.ema6, d.ema7,
                                  d.ema10, d.ema20, d.ema22, d.ema50, d.ema100, d.ema200]
                    if x is not None)
        cnt    = d.above_ema_count or 0
        arrow  = "↑" if cnt > total / 2 else "↓"
        signal = f"{arrow} {cnt}/{total}" if total > 0 else "—"
        row = {
            "Symbol":     d.symbol,
            "Scheme Name": d.company_name or d.symbol,
            "Ref Date":   d.ref_date or "—",
            "Price (₹)":  d.current_price,
            "EMA 1":      d.ema1,  "EMA 2":   d.ema2,  "EMA 3":   d.ema3,
            "EMA 4":      d.ema4,  "EMA 5":   d.ema5,  "EMA 6":   d.ema6,
            "EMA 7":      d.ema7,  "EMA 10":  d.ema10, "EMA 20":  d.ema20,
            "EMA 22":     d.ema22, "EMA 50":  d.ema50, "EMA 100": d.ema100,
            "EMA 200":    d.ema200,
            "Above EMAs": signal,
        }
        if d.error:
            row["Error"] = d.error
        rows.append(row)

    df = pd.DataFrame(rows)
    st.markdown("---")
    h1, h2, h3, h4 = st.columns([3, 2, 1, 1])
    with h1:
        st.markdown(f"### 📈 ETF EMA Results — {len(df)} ETF(s)")
    with h2:
        ts = st.session_state.get("etf_ema_last_fetched_at")
        if ts:
            hour = ts.hour % 12 or 12
            ampm = "a.m." if ts.hour < 12 else "p.m."
            st.markdown(
                f"<p style='margin-top:0.6rem;color:gray;font-size:0.85rem;'>"
                f"🕐 Fetched: {ts.day} {ts.strftime('%b %Y')}, "
                f"{hour}:{ts.strftime('%M')} {ampm}</p>",
                unsafe_allow_html=True,
            )
    with h3:
        if st.button("🔄 Refresh", key="etf_ema_refresh", width='stretch', type="primary"):
            st.session_state.etf_ema_do_refresh = True
            st.rerun()
    with h4:
        _live_btn("etf_ema", "etf_ema_do_refresh", "etf_ema_live_table")

    retrieved  = df["Price (₹)"].notna().sum()
    _all_ref_dates = [d.ref_date for d in ema_list if d.ref_date and not d.error]
    latest_ref = max(_all_ref_dates) if _all_ref_dates else "—"
    c1, c2, c3 = st.columns(3)
    c1.metric("ETFs Scanned",    len(df))
    c2.metric("Data Retrieved",  int(retrieved))
    c3.metric("Trading Day",     latest_ref, help=f"Trading day used for analysis: {latest_ref}")
    st.markdown("---")
    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"etf_ema_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key="etf_ema_csv_dl",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"etf_ema_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key="etf_ema_xls_dl")
        except Exception:
            pass

    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    df = _df_filter_sort(df, "etf_ema")
    evt = st.dataframe(
        df, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="single-row",
        key="etf_ema_df",
        column_config={
            "Symbol":      txt_col("Symbol",      width="small"),
            "Scheme Name": txt_col("Scheme Name", width="large"),
            "Ref Date":    txt_col("Ref Date",    width="small"),
            "Price (₹)":   num_col("Price (₹)",   format="₹%.2f"),
            "EMA 1":       num_col("EMA 1",   format="₹%.2f"),
            "EMA 2":       num_col("EMA 2",   format="₹%.2f"),
            "EMA 3":       num_col("EMA 3",   format="₹%.2f"),
            "EMA 4":       num_col("EMA 4",   format="₹%.2f"),
            "EMA 5":       num_col("EMA 5",   format="₹%.2f"),
            "EMA 6":       num_col("EMA 6",   format="₹%.2f"),
            "EMA 7":       num_col("EMA 7",   format="₹%.2f"),
            "EMA 10":      num_col("EMA 10",  format="₹%.2f"),
            "EMA 20":      num_col("EMA 20",  format="₹%.2f"),
            "EMA 22":      num_col("EMA 22",  format="₹%.2f"),
            "EMA 50":      num_col("EMA 50",  format="₹%.2f"),
            "EMA 100":     num_col("EMA 100", format="₹%.2f"),
            "EMA 200":     num_col("EMA 200", format="₹%.2f"),
            "Above EMAs":  txt_col("Above EMAs", width="small"),
        },
    )
    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    if selected_rows:
        idx = selected_rows[0]
        st.info(f"Selected: **{df.iloc[idx]['Scheme Name']}** ({df.iloc[idx]['Symbol']})")

    col1, col2, col3, col4 = st.columns([2, 2, 2, 2])
    with col4:
        if st.button("🗑️ Clear EMA Results", key="etf_ema_clr"):
            st.session_state.etf_ema_data = []
            st.rerun()
    sym = df.iloc[selected_rows[0]]["Symbol"] if selected_rows else None
    if sym:
        with col1:
            st.link_button("📈 NSE Chart",
                           f"https://www.nseindia.in/get-quotes/equity?symbol={sym}",
                           width='stretch', type="primary")
        with col2:
            st.link_button("📊 TradingView",
                           f"https://in.tradingview.com/chart/?symbol=NSE%3A{sym}&interval=D",
                           width='stretch')
        with col3:
            st.link_button("🔍 Screener.in",
                           f"https://www.screener.in/company/{sym}/",
                           width='stretch')
    else:
        with col1:
            st.button("📈 NSE Chart",    disabled=True, width='stretch', key="etf_nse_dis")
        with col2:
            st.button("📊 TradingView", disabled=True, width='stretch', key="etf_tv_dis")
        with col3:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key="etf_sc_dis")
        st.caption("⬆️ Click a row in the EMA table above to enable navigation buttons")


def _render_etf_analysis():
    from datetime import date as _date

    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Live ETF data from NSE India · EMA analysis via Yahoo Finance (NSE)</p>",
        unsafe_allow_html=True,
    )

    # ── Section 1 : NSE ETF Live Market Data ─────────────────────────────────
    with st.expander("📡 NSE ETF Live Market Data", expanded=True):
        live_data = st.session_state.get("etf_live_data", [])
        c_btn, c_info = st.columns([2, 5])
        with c_btn:
            if st.button("🔄 Fetch / Refresh NSE ETF Data", type="primary",
                         width='stretch', key="etf_live_fetch_btn"):
                _do_etf_live_fetch()
                st.rerun()
        with c_info:
            ts  = st.session_state.get("etf_live_fetched_at")
            _smr_raw = st.session_state.get("etf_live_summary")
            # Guard against stale session state that may hold a plain string
            smr = _smr_raw if hasattr(_smr_raw, "nse_timestamp") else None
            if ts:
                hour = ts.hour % 12 or 12
                ampm = "a.m." if ts.hour < 12 else "p.m."
                info_str = (
                    f"🕐 Fetched at {ts.day} {ts.strftime('%b %Y')}, "
                    f"{hour}:{ts.strftime('%M')} {ampm}"
                )
                if smr and smr.nse_timestamp:
                    info_str += f"  ·  NSE market time: {smr.nse_timestamp}"
                st.markdown(
                    f"<p style='color:gray;font-size:0.82rem;margin-top:0.5rem;'>{info_str}</p>",
                    unsafe_allow_html=True,
                )

        if live_data:
            valid = [d for d in live_data if not d.error]
            _smr_raw2 = st.session_state.get("etf_live_summary")
            smr = _smr_raw2 if hasattr(_smr_raw2, "nse_timestamp") else None
            # Advances / Declines / Unchanged summary bar
            if smr:
                mc1, mc2, mc3, mc4, mc5 = st.columns(5)
                mc1.metric("Total ETFs",    len(valid))
                mc2.metric("▲ Advances",    smr.advances)
                mc3.metric("▼ Declines",    smr.declines)
                mc4.metric("— Unchanged",   smr.unchanged)
                if smr.total_traded_value_cr:
                    mc5.metric("Total Value", f"₹{smr.total_traded_value_cr:,.0f} Cr")
            else:
                st.markdown(f"**{len(valid)} ETF(s)** listed on NSE")
            selected_syms = _render_etf_live_table(live_data)

            # Shortcut: run EMA on selection from the live table
            if selected_syms:
                sc1, sc2 = st.columns([2, 5])
                with sc1:
                    if st.button(
                        f"📈 Run EMA on {len(selected_syms)} selected ETF(s)",
                        type="primary", width='stretch', key="etf_run_sel_ema",
                    ):
                        scheme_map = {d.symbol: d.assets for d in live_data}
                        today = _date.today()
                        ref = st.session_state.get("etf_ema_date_picker") or today
                        _do_etf_ema_fetch(
                            selected_syms,
                            f"ETF EMA — {_now_ist().strftime('%d %b %H:%M')}",
                            ref_date=ref, scheme_map=scheme_map,
                        )
                        st.rerun()
                with sc2:
                    st.caption(f"Selected: {', '.join(selected_syms[:10])}{'…' if len(selected_syms) > 10 else ''}")

            if st.button("📈 Run EMA on ALL NSE ETFs", key="etf_run_all_ema",
                         use_container_width=False):
                scheme_map = {d.symbol: d.assets for d in live_data if not d.error}
                today = _date.today()
                ref = st.session_state.get("etf_ema_date_picker") or today
                _do_etf_ema_fetch(
                    [d.symbol for d in live_data if not d.error],
                    f"ETF EMA All — {_now_ist().strftime('%d %b %H:%M')}",
                    ref_date=ref, scheme_map=scheme_map,
                )
                st.rerun()
        else:
            st.info("Click **Fetch / Refresh NSE ETF Data** to load the live ETF list from NSE India.")

    st.markdown("---")

    # ── Section 2 : ETF EMA Analysis ─────────────────────────────────────────
    st.markdown("### 📈 ETF EMA Analysis")

    today = _today_ist()
    if st.session_state.pop("_live_pending_etf_ema", False):
        st.session_state["etf_ema_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        _saved_date = _ref_date_default("etf_ema_ref_date", "etf_ema_date_picker", today)
        # Reset stale weekend dates to today so the date picker doesn't start on a Saturday/Sunday
        if _saved_date.weekday() >= 5:
            _saved_date = today
        ref_date_val = st.date_input(
            "Reference Date",
            value=_saved_date,
            max_value=today,
            help="EMA values are calculated as of this date. Weekends / market holidays auto-roll back to the previous trading day.",
            key="etf_ema_date_picker",
        )
        st.session_state.etf_ema_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    # Input tabs: manual entry | file upload | from live data
    live_syms = [d.symbol for d in st.session_state.get("etf_live_data", []) if not d.error]
    tab_labels = ["📝 Enter Symbols", "📁 Upload File"]
    if live_syms:
        tab_labels.append("📡 From Live Data")

    input_tabs = st.tabs(tab_labels)
    symbols: list = []

    with input_tabs[0]:
        txt = st.text_area(
            "ETF symbols",
            placeholder="Single ETF:  NIFTYBEES\nMultiple:  NIFTYBEES, BANKBEES, GOLDBEES\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="etf_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="etf_scan_m")
        with c2:
            st.caption("Use NSE ETF symbols. Data fetched from Yahoo Finance (NSE: prefix applied internally).")
        if scan_btn and txt.strip():
            st.session_state["_etf_pending_scan_name"] = f"ETF EMA — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with input_tabs[1]:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="etf_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="etf_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["NIFTYBEES", "BANKBEES", "GOLDBEES", "JUNIORBEES", "ITBEES"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_etfs.csv", "text/csv", key="etf_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_etf_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    if len(tab_labels) > 2:
        with input_tabs[2]:
            st.caption(f"{len(live_syms)} ETF(s) loaded from NSE. Select which to analyse:")
            chosen = st.multiselect(
                "Select ETFs",
                options=live_syms,
                default=[],
                label_visibility="collapsed",
                key="etf_live_multisel",
                placeholder="Type to search…",
            )
            c1, c2 = st.columns([1, 5])
            with c1:
                run_live = st.button("🔍 Run EMA", type="primary",
                                     width='stretch', key="etf_scan_live")
            with c2:
                if st.button("Select All", key="etf_sel_all"):
                    st.session_state["_etf_sel_all"] = True
            if st.session_state.pop("_etf_sel_all", False):
                # mark all ETFs for scanning
                symbols = live_syms
                st.session_state["_etf_pending_scan_name"] = f"ETF EMA All — {_now_ist().strftime('%d %b %H:%M')}"
            elif run_live and chosen:
                symbols = chosen
                st.session_state["_etf_pending_scan_name"] = f"ETF EMA — {_now_ist().strftime('%d %b %H:%M')}"

    # ── Trigger scan ──────────────────────────────────────────────────────────
    if symbols:
        scan_name  = st.session_state.pop("_etf_pending_scan_name", "ETF EMA Scan")
        scheme_map = {d.symbol: d.assets for d in st.session_state.get("etf_live_data", [])}
        st.markdown(
            f"**Calculating EMA for {len(symbols)} ETF(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_etf_ema_fetch(symbols, scan_name, ref_date=ref_date_val, scheme_map=scheme_map)
        # Snap date picker to actual trading day (use max across all results)
        _snap_dates = [r.ref_date for r in st.session_state.get("etf_ema_data", [])
                       if r.ref_date and not r.error]
        if _snap_dates:
            try:
                from datetime import date as _dp
                _actual = _dp.fromisoformat(max(_snap_dates))
                if _actual != ref_date_val:
                    st.session_state["etf_ema_date_picker"] = _actual
                    st.session_state["etf_ema_ref_date"] = _actual
                    st.rerun()
            except Exception:
                pass

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get("etf_ema_do_refresh"):
        st.session_state.etf_ema_do_refresh = False
        syms = st.session_state.get("etf_ema_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("etf_ema_data", [])]
        if syms:
            scheme_map = {d.symbol: d.assets for d in st.session_state.get("etf_live_data", [])}
            scan_name  = st.session_state.get("etf_ema_active_scan_name") or "ETF EMA Refresh"
            st.markdown(f"**Refreshing EMA for {len(syms)} ETF(s)…**")
            _do_etf_ema_fetch(syms, scan_name, ref_date=ref_date_val, scheme_map=scheme_map)
            # Snap date picker to actual trading day (use max across all results)
            _snap_dates2 = [r.ref_date for r in st.session_state.get("etf_ema_data", [])
                            if r.ref_date and not r.error]
            if _snap_dates2:
                try:
                    from datetime import date as _dp2
                    _actual2 = _dp2.fromisoformat(max(_snap_dates2))
                    if _actual2 != ref_date_val:
                        st.session_state["etf_ema_date_picker"] = _actual2
                        st.session_state["etf_ema_ref_date"] = _actual2
                        st.rerun()
                except Exception:
                    pass

    # ── Render results ────────────────────────────────────────────────────────
    ema_data = st.session_state.get("etf_ema_data", [])
    if ema_data:
        _render_etf_ema_table(ema_data)




def render_technicals():
    st.markdown("## 📈 Technical Analysis")
    tab_dma, tab_ema, tab_guru, tab_smc, tab_etf = st.tabs(
        ["📊 DMA Analysis", "📈 EMA Analysis", "🟢 GURU BUY", "💹 Discounted Price", "📊 ETF Analysis"]
    )
    with tab_dma:
        _render_dma_analysis()
    with tab_ema:
        _render_ema_analysis()
    with tab_guru:
        _render_guru_buy_analysis()
    with tab_smc:
        _render_smc_analysis()
    with tab_etf:
        _render_etf_analysis()


def _render_dma_analysis():
    _auto_restore_scan("dma_data", _load_dma_session, "dma")

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_dma", False):
        st.session_state["dma_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date = _ref_date_default("dma_ref_date", "dma_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="DMA values are calculated as of this date. Weekends / market holidays automatically fall back to the previous trading day.",
            key="dma_date_picker",
        )
        st.session_state.dma_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="dma_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="dma_scan_m")
        with c2:
            st.caption("Use NSE symbols. Data fetched from Yahoo Finance (NSE: prefix applied internally).")
        if scan_btn and txt.strip():
            st.session_state["_dma_pending_scan_name"] = f"DMA — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="dma_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="dma_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv", key="dma_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_dma_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_dma_pending_scan_name", "DMA Scan")
        st.markdown(
            f"**Calculating DMA for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_dma_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)
        # Snap date picker to actual trading day (may differ when ref_date is a holiday)
        for _rd in st.session_state.get("dma_data", []):
            if _rd.ref_date and not _rd.error:
                try:
                    from datetime import date as _dp
                    _actual = _dp.fromisoformat(_rd.ref_date)
                    if _actual != ref_date_val:
                        st.session_state["dma_date_picker"] = _actual
                        st.rerun()
                except Exception:
                    pass
                break

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get("dma_do_refresh"):
        st.session_state.dma_do_refresh = False
        syms = st.session_state.get("dma_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("dma_data", [])]
        if syms:
            scan_name = st.session_state.get("dma_active_scan_name") or "DMA Refresh"
            st.markdown(f"**Refreshing DMA for {len(syms)} symbol(s)…**")
            _do_dma_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)
            # Snap date picker to actual trading day
            for _rd in st.session_state.get("dma_data", []):
                if _rd.ref_date and not _rd.error:
                    try:
                        from datetime import date as _dp2
                        _actual2 = _dp2.fromisoformat(_rd.ref_date)
                        if _actual2 != ref_date_val:
                            st.session_state["dma_date_picker"] = _actual2
                            st.rerun()
                    except Exception:
                        pass
                    break

    # ── Render results ────────────────────────────────────────────────────────
    data = st.session_state.get("dma_data", [])
    if not data:
        return

    if len(data) == 1:
        _render_dma_card(data[0])
    else:
        _render_dma_table(data)


# ── DMA single-stock card ─────────────────────────────────────────────────────

def _render_dma_card(d):
    dark = st.session_state.dark_mode
    card_bg  = "#161b22" if dark else "#ffffff"
    border_c = "#30363d" if dark else "#dde3ec"
    label_c  = "#8b949e" if dark else "#6b7280"
    val_c    = "#c9d1d9" if dark else "#111827"
    name_c   = "#58a6ff" if dark else "#1f4e79"

    if d.error:
        st.error(f"❌ Could not fetch DMA for **{d.symbol}**: {d.error}")
    else:
        # Trend strength
        total = sum(1 for x in [d.dma1, d.dma2, d.dma3, d.dma4, d.dma5, d.dma6, d.dma7,
                                  d.dma10, d.dma20, d.dma22, d.dma50, d.dma100, d.dma200]
                    if x is not None)
        cnt = d.above_dma_count or 0
        if total > 0:
            ratio = cnt / total
            if ratio >= 12/13:   trend, trend_icon = "Strong Uptrend",    "✅"
            elif ratio >= 9/13:  trend, trend_icon = "Moderate Uptrend",  "📈"
            elif ratio >= 5/13:  trend, trend_icon = "Mixed / Neutral",   "➡️"
            elif ratio >= 2/13:  trend, trend_icon = "Moderate Downtrend","📉"
            else:                trend, trend_icon = "Strong Downtrend",  "❌"
        else:
            trend, trend_icon = "N/A", "—"

        abbr = "".join(w[0] for w in d.symbol.split()[:3]).upper()[:3]
        price_str = f"₹ {d.current_price:,.2f}" if d.current_price else "—"

        st.markdown(f"""
        <div style="background:{card_bg};border:1px solid {border_c};border-radius:16px;
                    padding:1.5rem 2rem;margin-bottom:1rem;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:1rem;">
            <div style="display:flex;align-items:center;gap:1rem;">
              <div style="width:56px;height:56px;border-radius:12px;background:#1f4e79;
                          display:flex;align-items:center;justify-content:center;
                          color:white;font-weight:700;font-size:1rem;flex-shrink:0;">{abbr}</div>
              <div>
                <div style="font-size:1.6rem;font-weight:700;color:{name_c};line-height:1.2;">
                  {d.company_name or d.symbol}
                </div>
                <div style="color:{label_c};font-size:0.85rem;margin-top:4px;">
                  NSE: {d.symbol} &nbsp;·&nbsp; Ref Date: {d.ref_date or '—'}
                </div>
              </div>
            </div>
            <div style="text-align:right;">
              <div style="font-size:1.8rem;font-weight:700;color:{val_c};">{price_str}</div>
              <div style="font-size:1rem;font-weight:600;color:{label_c};">
                {trend_icon} {trend} &nbsp;·&nbsp; ↑ {cnt}/{total} DMAs
              </div>
            </div>
          </div>
        </div>
        """, unsafe_allow_html=True)

        # DMA grid helper
        def dma_cell(label, dma_val):
            if dma_val is None:
                bg = "#374151" if dark else "#f3f4f6"
                indicator = "—"
                iv_c = label_c
                dv_c = label_c
            elif d.current_price and d.current_price > dma_val:
                bg = "#052e16" if dark else "#f0fdf4"
                indicator = "▲"
                iv_c = "#16a34a"
                dv_c = val_c
            else:
                bg = "#450a0a" if dark else "#fff1f2"
                indicator = "▼"
                iv_c = "#dc2626"
                dv_c = val_c

            val_text = f"₹{dma_val:,.2f}" if dma_val is not None else "—"
            return f"""
            <div style="background:{bg};border:1px solid {border_c};border-radius:10px;
                        padding:0.75rem 1rem;">
              <div style="font-size:0.76rem;color:{label_c};margin-bottom:3px;">{label}</div>
              <div style="font-size:1rem;font-weight:600;color:{dv_c};">
                <span style="color:{iv_c};margin-right:4px;">{indicator}</span>{val_text}
              </div>
            </div>"""

        def row3(*cells):
            return '<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:0.5rem;margin-bottom:0.5rem;">' \
                   + "".join(cells) + "</div>"

        def section_header(title):
            return f'<p style="color:{label_c};font-size:0.8rem;font-weight:600;margin:0.8rem 0 0.4rem;">{title}</p>'

        grid = section_header("Short-term (DMA 1–7)")
        grid += row3(dma_cell("DMA 1",  d.dma1),  dma_cell("DMA 2",  d.dma2),  dma_cell("DMA 3",  d.dma3))
        grid += row3(dma_cell("DMA 4",  d.dma4),  dma_cell("DMA 5",  d.dma5),  dma_cell("DMA 6",  d.dma6))
        grid += row3(dma_cell("DMA 7",  d.dma7),  dma_cell("", None), dma_cell("", None))
        grid += section_header("Medium-term (DMA 10–22)")
        grid += row3(dma_cell("DMA 10", d.dma10), dma_cell("DMA 20", d.dma20), dma_cell("DMA 22", d.dma22))
        grid += section_header("Long-term (DMA 50–200)")
        grid += row3(dma_cell("DMA 50",  d.dma50), dma_cell("DMA 100", d.dma100), dma_cell("DMA 200", d.dma200))

        st.markdown(grid, unsafe_allow_html=True)

    st.markdown("---")

    # Buttons
    nse_sym = d.symbol
    nse_url = f"https://www.nseindia.in/get-quotes/equity?symbol={nse_sym}"
    tv_url  = f"https://in.tradingview.com/chart/?symbol=NSE%3A{nse_sym}&interval=D"
    sc_url  = f"https://www.screener.in/company/{nse_sym}/"

    st.markdown("**🔗 Open in:**")
    bc1, bc2, bc3, bc4, bc5 = st.columns(5)
    with bc1:
        st.link_button("📈 NSE Chart", nse_url, width='stretch', type="primary")
    with bc2:
        st.link_button("📊 TradingView", tv_url, width='stretch')
    with bc3:
        st.link_button("🔍 Screener.in", sc_url, width='stretch')
    with bc4:
        if st.button("🔄 Refresh DMA", width='stretch', type="primary",
                     help="Re-fetch latest data from NSE",
                     key="dma_refresh_card"):
            st.session_state.dma_do_refresh = True
            st.rerun()
    with bc5:
        _live_btn("dma", "dma_do_refresh", "dma_live_card")


# ── DMA multi-stock table ─────────────────────────────────────────────────────

def _render_dma_table(dma_list: list):
    rows = []
    for d in dma_list:
        total = sum(1 for x in [d.dma1, d.dma2, d.dma3, d.dma4, d.dma5, d.dma6, d.dma7,
                                  d.dma10, d.dma20, d.dma22, d.dma50, d.dma100, d.dma200]
                    if x is not None)
        cnt = d.above_dma_count or 0
        if total > 0:
            arrow = "↑" if cnt > total / 2 else "↓"
            signal = f"{arrow} {cnt}/{total}"
        else:
            signal = "—"

        row = {
            "Symbol":       d.symbol,
            "Company":      d.company_name or d.symbol,
            "Ref Date":     d.ref_date or "—",
            "Price (₹)":    d.current_price,
            "DMA 1":        d.dma1,
            "DMA 2":        d.dma2,
            "DMA 3":        d.dma3,
            "DMA 4":        d.dma4,
            "DMA 5":        d.dma5,
            "DMA 6":        d.dma6,
            "DMA 7":        d.dma7,
            "DMA 10":       d.dma10,
            "DMA 20":       d.dma20,
            "DMA 22":       d.dma22,
            "DMA 50":       d.dma50,
            "DMA 100":      d.dma100,
            "DMA 200":      d.dma200,
            "Above DMAs":   signal,
        }
        if d.error:
            row["Error"] = d.error
        rows.append(row)

    df = pd.DataFrame(rows)
    st.markdown("---")

    # Results header
    h1, h2, h3, h4, h5 = st.columns([2, 2, 1, 1, 1])
    with h1:
        st.markdown(f"### 📊 DMA Results — {len(df)} stock(s)")
    with h2:
        ts = st.session_state.get("dma_last_fetched_at")
        if ts:
            hour = ts.hour % 12 or 12
            ampm = "a.m." if ts.hour < 12 else "p.m."
            ts_str = f"{ts.day} {ts.strftime('%b %Y')}, {hour}:{ts.strftime('%M')} {ampm}"
            st.markdown(
                f"<p style='margin-top:0.6rem;color:gray;font-size:0.85rem;'>🕐 Fetched: {ts_str}</p>",
                unsafe_allow_html=True,
            )
    with h3:
        if st.button("💾 Save", key="save_dma_table", width='stretch',
                     help="Save current results to your account"):
            if st.session_state.get("dma_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("dma_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.dma_data]
                _save_scan(_u, _n, _d, scan_type="dma")
                st.toast("✅ Saved!", icon="💾")
    with h4:
        if st.button("🔄 Refresh", key="dma_refresh_table", width='stretch', type="primary",
                     help="Re-fetch latest data from NSE"):
            st.session_state.dma_do_refresh = True
            st.rerun()
    with h5:
        _live_btn("dma", "dma_do_refresh", "dma_live_table")

    # Summary row
    retrieved = df["Price (₹)"].notna().sum()
    ref_dates = df["Ref Date"].dropna()
    latest_ref = ref_dates.iloc[0] if not ref_dates.empty else "—"
    c1, c2, c3 = st.columns(3)
    c1.metric("Stocks Scanned",  len(df))
    c2.metric("Data Retrieved",  int(retrieved))
    c3.metric("Trading Day Used", latest_ref, help=f"Trading day used for analysis: {latest_ref}")

    st.markdown("---")

    # Export
    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"dma_scan_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key="dma_csv_dl",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"dma_scan_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key="dma_xls_dl")
        except Exception:
            pass

    num_col = st.column_config.NumberColumn
    df = _df_filter_sort(df, "dma")
    evt = st.dataframe(
        df, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="single-row",
        column_config={
            "Symbol":       st.column_config.TextColumn("Symbol",   width="small"),
            "Company":      st.column_config.TextColumn("Company",  width="medium"),
            "Ref Date":     st.column_config.TextColumn("Ref Date", width="small"),
            "Price (₹)":    num_col("Price (₹)",  format="₹%.2f"),
            "DMA 1":        num_col("DMA 1",   format="₹%.2f"),
            "DMA 2":        num_col("DMA 2",   format="₹%.2f"),
            "DMA 3":        num_col("DMA 3",   format="₹%.2f"),
            "DMA 4":        num_col("DMA 4",   format="₹%.2f"),
            "DMA 5":        num_col("DMA 5",   format="₹%.2f"),
            "DMA 6":        num_col("DMA 6",   format="₹%.2f"),
            "DMA 7":        num_col("DMA 7",   format="₹%.2f"),
            "DMA 10":       num_col("DMA 10",  format="₹%.2f"),
            "DMA 20":       num_col("DMA 20",  format="₹%.2f"),
            "DMA 22":       num_col("DMA 22",  format="₹%.2f"),
            "DMA 50":       num_col("DMA 50",  format="₹%.2f"),
            "DMA 100":      num_col("DMA 100", format="₹%.2f"),
            "DMA 200":      num_col("DMA 200", format="₹%.2f"),
            "Above DMAs":   st.column_config.TextColumn("Above DMAs", width="small"),
        },
    )

    # Row selection → navigation
    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    selected_sym = None
    if selected_rows:
        idx = selected_rows[0]
        selected_sym = df.iloc[idx]["Symbol"]
        st.info(f"Selected: **{df.iloc[idx]['Company']}** ({selected_sym})")

    col1, col2, col3, col4 = st.columns([2, 2, 2, 2])
    with col4:
        if st.button("🗑️ Clear Results", key="dma_clr"):
            _clear_results("dma_data")
            st.rerun()
    if selected_sym:
        with col1:
            st.link_button(
                "📈 NSE Chart",
                f"https://www.nseindia.in/get-quotes/equity?symbol={selected_sym}",
                width='stretch', type="primary",
            )
        with col2:
            st.link_button(
                "📊 TradingView",
                f"https://in.tradingview.com/chart/?symbol=NSE%3A{selected_sym}&interval=D",
                width='stretch',
            )
        with col3:
            st.link_button(
                "🔍 Screener.in",
                f"https://www.screener.in/company/{selected_sym}/",
                width='stretch',
            )
    else:
        with col1:
            st.button("📈 NSE Chart",    disabled=True, width='stretch', key="dma_nse_dis")
        with col2:
            st.button("📊 TradingView", disabled=True, width='stretch', key="dma_tv_dis")
        with col3:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key="dma_sc_dis")
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")


# ── EMA Analysis ──────────────────────────────────────────────────────────────

def _render_ema_analysis():
    _auto_restore_scan("ema_data", _load_ema_session, "ema")

    today = _today_ist()
    if st.session_state.pop("_live_pending_ema", False):
        st.session_state["ema_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date = _ref_date_default("ema_ref_date", "ema_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="EMA values are calculated as of this date. Weekends / market holidays automatically fall back to the previous trading day.",
            key="ema_date_picker",
        )
        st.session_state.ema_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="ema_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="ema_scan_m")
        with c2:
            st.caption("Use NSE symbols. EMA data fetched from Yahoo Finance.")
        if scan_btn and txt.strip():
            st.session_state["_ema_pending_scan_name"] = f"EMA — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="ema_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="ema_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv", key="ema_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_ema_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    if symbols:
        scan_name = st.session_state.pop("_ema_pending_scan_name", "EMA Scan")
        st.markdown(
            f"**Calculating EMA for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_ema_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)
        # Snap date picker to actual trading day (may differ when ref_date is a holiday)
        for _rd in st.session_state.get("ema_data", []):
            if _rd.ref_date and not _rd.error:
                try:
                    from datetime import date as _dp
                    _actual = _dp.fromisoformat(_rd.ref_date)
                    if _actual != ref_date_val:
                        st.session_state["ema_date_picker"] = _actual
                        st.rerun()
                except Exception:
                    pass
                break

    if st.session_state.get("ema_do_refresh"):
        st.session_state.ema_do_refresh = False
        syms = st.session_state.get("ema_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("ema_data", [])]
        if syms:
            scan_name = st.session_state.get("ema_active_scan_name") or "EMA Refresh"
            st.markdown(f"**Refreshing EMA for {len(syms)} symbol(s)…**")
            _do_ema_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)
            # Snap date picker to actual trading day
            for _rd in st.session_state.get("ema_data", []):
                if _rd.ref_date and not _rd.error:
                    try:
                        from datetime import date as _dp2
                        _actual2 = _dp2.fromisoformat(_rd.ref_date)
                        if _actual2 != ref_date_val:
                            st.session_state["ema_date_picker"] = _actual2
                            st.rerun()
                    except Exception:
                        pass
                    break

    data = st.session_state.get("ema_data", [])
    if not data:
        return

    if len(data) == 1:
        _render_ema_card(data[0])
    else:
        _render_ema_table(data)


def _render_ema_card(d):
    dark = st.session_state.dark_mode
    card_bg  = "#161b22" if dark else "#ffffff"
    border_c = "#30363d" if dark else "#dde3ec"
    label_c  = "#8b949e" if dark else "#6b7280"
    val_c    = "#c9d1d9" if dark else "#111827"
    name_c   = "#58a6ff" if dark else "#1f4e79"

    if d.error:
        st.error(f"❌ Could not fetch EMA for **{d.symbol}**: {d.error}")
    else:
        total = sum(1 for x in [d.ema1, d.ema2, d.ema3, d.ema4, d.ema5, d.ema6, d.ema7,
                                  d.ema10, d.ema20, d.ema22, d.ema50, d.ema100, d.ema200]
                    if x is not None)
        cnt = d.above_ema_count or 0
        if total > 0:
            ratio = cnt / total
            if ratio >= 12/13:   trend, trend_icon = "Strong Uptrend",    "✅"
            elif ratio >= 9/13:  trend, trend_icon = "Moderate Uptrend",  "📈"
            elif ratio >= 5/13:  trend, trend_icon = "Mixed / Neutral",   "➡️"
            elif ratio >= 2/13:  trend, trend_icon = "Moderate Downtrend","📉"
            else:                trend, trend_icon = "Strong Downtrend",  "❌"
        else:
            trend, trend_icon = "N/A", "—"

        abbr = "".join(w[0] for w in d.symbol.split()[:3]).upper()[:3]
        price_str = f"₹ {d.current_price:,.2f}" if d.current_price else "—"

        st.markdown(f"""
        <div style="background:{card_bg};border:1px solid {border_c};border-radius:16px;
                    padding:1.5rem 2rem;margin-bottom:1rem;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:1rem;">
            <div style="display:flex;align-items:center;gap:1rem;">
              <div style="width:56px;height:56px;border-radius:12px;background:#1f4e79;
                          display:flex;align-items:center;justify-content:center;
                          color:white;font-weight:700;font-size:1rem;flex-shrink:0;">{abbr}</div>
              <div>
                <div style="font-size:1.6rem;font-weight:700;color:{name_c};line-height:1.2;">
                  {d.company_name or d.symbol}
                </div>
                <div style="color:{label_c};font-size:0.85rem;margin-top:4px;">
                  NSE: {d.symbol} &nbsp;·&nbsp; Ref Date: {d.ref_date or '—'}
                </div>
              </div>
            </div>
            <div style="text-align:right;">
              <div style="font-size:1.8rem;font-weight:700;color:{val_c};">{price_str}</div>
              <div style="font-size:1rem;font-weight:600;color:{label_c};">
                {trend_icon} {trend} &nbsp;·&nbsp; ↑ {cnt}/{total} EMAs
              </div>
            </div>
          </div>
        </div>
        """, unsafe_allow_html=True)

        def ema_cell(label, ema_val):
            if ema_val is None:
                bg = "#374151" if dark else "#f3f4f6"
                indicator, iv_c, dv_c = "—", label_c, label_c
            elif d.current_price and d.current_price > ema_val:
                bg = "#052e16" if dark else "#f0fdf4"
                indicator, iv_c, dv_c = "▲", "#16a34a", val_c
            else:
                bg = "#450a0a" if dark else "#fff1f2"
                indicator, iv_c, dv_c = "▼", "#dc2626", val_c
            val_text = f"₹{ema_val:,.2f}" if ema_val is not None else "—"
            return f"""
            <div style="background:{bg};border:1px solid {border_c};border-radius:10px;
                        padding:0.75rem 1rem;">
              <div style="font-size:0.76rem;color:{label_c};margin-bottom:3px;">{label}</div>
              <div style="font-size:1rem;font-weight:600;color:{dv_c};">
                <span style="color:{iv_c};margin-right:4px;">{indicator}</span>{val_text}
              </div>
            </div>"""

        def row3(*cells):
            return (
                '<div style="display:grid;grid-template-columns:repeat(3,1fr);'
                'gap:0.5rem;margin-bottom:0.5rem;">' + "".join(cells) + "</div>"
            )

        def section_hdr(title):
            return f'<p style="color:{label_c};font-size:0.8rem;font-weight:600;margin:0.8rem 0 0.4rem;">{title}</p>'

        grid = section_hdr("Short-term (EMA 1–7)")
        grid += row3(ema_cell("EMA 1", d.ema1), ema_cell("EMA 2", d.ema2), ema_cell("EMA 3", d.ema3))
        grid += row3(ema_cell("EMA 4", d.ema4), ema_cell("EMA 5", d.ema5), ema_cell("EMA 6", d.ema6))
        grid += row3(ema_cell("EMA 7", d.ema7), ema_cell("", None), ema_cell("", None))
        grid += section_hdr("Medium-term (EMA 10–22)")
        grid += row3(ema_cell("EMA 10", d.ema10), ema_cell("EMA 20", d.ema20), ema_cell("EMA 22", d.ema22))
        grid += section_hdr("Long-term (EMA 50–200)")
        grid += row3(ema_cell("EMA 50", d.ema50), ema_cell("EMA 100", d.ema100), ema_cell("EMA 200", d.ema200))
        st.markdown(grid, unsafe_allow_html=True)

    st.markdown("---")
    nse_sym = d.symbol
    st.markdown("**🔗 Open in:**")
    bc1, bc2, bc3, bc4, bc5 = st.columns(5)
    with bc1:
        st.link_button("📈 NSE Chart",
                       f"https://www.nseindia.in/get-quotes/equity?symbol={nse_sym}",
                       width='stretch', type="primary")
    with bc2:
        st.link_button("📊 TradingView",
                       f"https://in.tradingview.com/chart/?symbol=NSE%3A{nse_sym}&interval=D",
                       width='stretch')
    with bc3:
        st.link_button("🔍 Screener.in",
                       f"https://www.screener.in/company/{nse_sym}/",
                       width='stretch')
    with bc4:
        if st.button("🔄 Refresh EMA", width='stretch', type="primary",
                     key="ema_refresh_card"):
            st.session_state.ema_do_refresh = True
            st.rerun()
    with bc5:
        _live_btn("ema", "ema_do_refresh", "ema_live_card")


def _render_ema_table(ema_list: list):
    rows = []
    for d in ema_list:
        total = sum(1 for x in [d.ema1, d.ema2, d.ema3, d.ema4, d.ema5, d.ema6, d.ema7,
                                  d.ema10, d.ema20, d.ema22, d.ema50, d.ema100, d.ema200]
                    if x is not None)
        cnt = d.above_ema_count or 0
        arrow = "↑" if cnt > total / 2 else "↓"
        signal = f"{arrow} {cnt}/{total}" if total > 0 else "—"

        row = {
            "Symbol":       d.symbol,
            "Company":      d.company_name or d.symbol,
            "Ref Date":     d.ref_date or "—",
            "Price (₹)":    d.current_price,
            "EMA 1":        d.ema1,
            "EMA 2":        d.ema2,
            "EMA 3":        d.ema3,
            "EMA 4":        d.ema4,
            "EMA 5":        d.ema5,
            "EMA 6":        d.ema6,
            "EMA 7":        d.ema7,
            "EMA 10":       d.ema10,
            "EMA 20":       d.ema20,
            "EMA 22":       d.ema22,
            "EMA 50":       d.ema50,
            "EMA 100":      d.ema100,
            "EMA 200":      d.ema200,
            "Above EMAs":   signal,
        }
        if d.error:
            row["Error"] = d.error
        rows.append(row)

    df = pd.DataFrame(rows)
    st.markdown("---")

    h1, h2, h3, h4, h5 = st.columns([2, 2, 1, 1, 1])
    with h1:
        st.markdown(f"### 📈 EMA Results — {len(df)} stock(s)")
    with h2:
        ts = st.session_state.get("ema_last_fetched_at")
        if ts:
            hour = ts.hour % 12 or 12
            ampm = "a.m." if ts.hour < 12 else "p.m."
            ts_str = f"{ts.day} {ts.strftime('%b %Y')}, {hour}:{ts.strftime('%M')} {ampm}"
            st.markdown(
                f"<p style='margin-top:0.6rem;color:gray;font-size:0.85rem;'>🕐 Fetched: {ts_str}</p>",
                unsafe_allow_html=True,
            )
    with h3:
        if st.button("💾 Save", key="save_ema_table", width='stretch',
                     help="Save current results to your account"):
            if st.session_state.get("ema_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("ema_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.ema_data]
                _save_scan(_u, _n, _d, scan_type="ema")
                st.toast("✅ Saved!", icon="💾")
    with h4:
        if st.button("🔄 Refresh", key="ema_refresh_table", width='stretch', type="primary"):
            st.session_state.ema_do_refresh = True
            st.rerun()
    with h5:
        _live_btn("ema", "ema_do_refresh", "ema_live_table")

    retrieved = df["Price (₹)"].notna().sum()
    ref_dates = df["Ref Date"].dropna()
    latest_ref = ref_dates.iloc[0] if not ref_dates.empty else "—"
    c1, c2, c3 = st.columns(3)
    c1.metric("Stocks Scanned",   len(df))
    c2.metric("Data Retrieved",   int(retrieved))
    c3.metric("Trading Day Used", latest_ref, help=f"Trading day used for analysis: {latest_ref}")

    st.markdown("---")

    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"ema_scan_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key="ema_csv_dl",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"ema_scan_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key="ema_xls_dl")
        except Exception:
            pass

    num_col = st.column_config.NumberColumn
    df = _df_filter_sort(df, "ema")
    evt = st.dataframe(
        df, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="single-row",
        column_config={
            "Symbol":       st.column_config.TextColumn("Symbol",   width="small"),
            "Company":      st.column_config.TextColumn("Company",  width="medium"),
            "Ref Date":     st.column_config.TextColumn("Ref Date", width="small"),
            "Price (₹)":    num_col("Price (₹)",  format="₹%.2f"),
            "EMA 1":        num_col("EMA 1",   format="₹%.2f"),
            "EMA 2":        num_col("EMA 2",   format="₹%.2f"),
            "EMA 3":        num_col("EMA 3",   format="₹%.2f"),
            "EMA 4":        num_col("EMA 4",   format="₹%.2f"),
            "EMA 5":        num_col("EMA 5",   format="₹%.2f"),
            "EMA 6":        num_col("EMA 6",   format="₹%.2f"),
            "EMA 7":        num_col("EMA 7",   format="₹%.2f"),
            "EMA 10":       num_col("EMA 10",  format="₹%.2f"),
            "EMA 20":       num_col("EMA 20",  format="₹%.2f"),
            "EMA 22":       num_col("EMA 22",  format="₹%.2f"),
            "EMA 50":       num_col("EMA 50",  format="₹%.2f"),
            "EMA 100":      num_col("EMA 100", format="₹%.2f"),
            "EMA 200":      num_col("EMA 200", format="₹%.2f"),
            "Above EMAs":   st.column_config.TextColumn("Above EMAs", width="small"),
        },
    )

    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    selected_sym = None
    if selected_rows:
        idx = selected_rows[0]
        selected_sym = df.iloc[idx]["Symbol"]
        st.info(f"Selected: **{df.iloc[idx]['Company']}** ({selected_sym})")

    col1, col2, col3, col4 = st.columns([2, 2, 2, 2])
    with col4:
        if st.button("🗑️ Clear Results", key="ema_clr"):
            _clear_results("ema_data")
            st.rerun()
    if selected_sym:
        with col1:
            st.link_button(
                "📈 NSE Chart",
                f"https://www.nseindia.in/get-quotes/equity?symbol={selected_sym}",
                width='stretch', type="primary",
            )
        with col2:
            st.link_button(
                "📊 TradingView",
                f"https://in.tradingview.com/chart/?symbol=NSE%3A{selected_sym}&interval=D",
                width='stretch',
            )
        with col3:
            st.link_button(
                "🔍 Screener.in",
                f"https://www.screener.in/company/{selected_sym}/",
                width='stretch',
            )
    else:
        with col1:
            st.button("📈 NSE Chart",    disabled=True, width='stretch', key="ema_nse_dis")
        with col2:
            st.button("📊 TradingView", disabled=True, width='stretch', key="ema_tv_dis")
        with col3:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key="ema_sc_dis")
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")


# ── GURU BUY (Rainbow indicator) ─────────────────────────────────────────────

def _sig_label(val: bool) -> str:
    return "✅ BUY" if val else "❌ SELL"


def _guru_badge(signal: str) -> str:
    if signal == "STRONG BUY":  return "🟢 STRONG BUY"
    if signal == "BUY":         return "🟢 BUY"
    if signal == "NEUTRAL":     return "🟡 NEUTRAL"
    if signal == "SELL":        return "🔴 SELL"
    return "🔴 STRONG SELL"


def _render_guru_buy_analysis():
    _auto_restore_scan("guru_data", _load_guru_buy_session, "guru_buy")

    today = _today_ist()
    if st.session_state.pop("_live_pending_guru", False):
        st.session_state["guru_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date = _ref_date_default("guru_ref_date", "guru_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date, max_value=today,
            help="Rainbow EMA values calculated as of this date.",
            key="guru_date_picker",
        )
        st.session_state.guru_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "Weekends / NSE holidays auto-roll back to the previous trading day.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS",
            height=100, label_visibility="collapsed", key="guru_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="guru_scan_m")
        with c2:
            st.caption("Rainbow EMA(2)×7 indicator — based on Pine Script logic.")
        if scan_btn and txt.strip():
            st.session_state["_guru_pending"] = f"GURU BUY — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader("Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
                               label_visibility="collapsed", key="guru_file_uploader")
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="guru_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv", key="guru_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_guru_pending"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    if symbols:
        scan_name = st.session_state.pop("_guru_pending", "GURU BUY Scan")
        st.markdown(
            f"**Calculating GURU BUY for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_guru_buy_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)
        # Snap date picker to actual trading day (may differ when ref_date is a holiday)
        for _rd in st.session_state.get("guru_data", []):
            if _rd.ref_date and not _rd.error:
                try:
                    from datetime import date as _dp
                    _actual = _dp.fromisoformat(_rd.ref_date)
                    if _actual != ref_date_val:
                        st.session_state["guru_date_picker"] = _actual
                        st.rerun()
                except Exception:
                    pass
                break

    if st.session_state.get("guru_do_refresh"):
        st.session_state.guru_do_refresh = False
        syms = st.session_state.get("guru_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("guru_data", [])]
        if syms:
            _do_guru_buy_fetch(syms, st.session_state.get("guru_active_scan_name") or "GURU BUY",
                               ref_date=ref_date_val, save_to_history=True)
            # Snap date picker to actual trading day
            for _rd in st.session_state.get("guru_data", []):
                if _rd.ref_date and not _rd.error:
                    try:
                        from datetime import date as _dp2
                        _actual2 = _dp2.fromisoformat(_rd.ref_date)
                        if _actual2 != ref_date_val:
                            st.session_state["guru_date_picker"] = _actual2
                            st.rerun()
                    except Exception:
                        pass
                    break

    data = st.session_state.get("guru_data", [])
    if not data:
        return
    if len(data) == 1:
        _render_guru_buy_card(data[0])
    else:
        _render_guru_buy_table(data)


def _render_guru_buy_card(d):
    dark = st.session_state.dark_mode
    card_bg  = "#161b22" if dark else "#ffffff"
    border_c = "#30363d" if dark else "#dde3ec"
    label_c  = "#8b949e" if dark else "#6b7280"
    val_c    = "#c9d1d9" if dark else "#111827"
    name_c   = "#58a6ff" if dark else "#1f4e79"

    if d.error:
        st.error(f"❌ Could not fetch GURU BUY for **{d.symbol}**: {d.error}")
    else:
        abbr = "".join(w[0] for w in d.symbol.split()[:3]).upper()[:3]
        price_str = f"₹ {d.current_price:,.2f}" if d.current_price else "—"
        cnt = d.buy_count or 0
        badge = _guru_badge(d.guru_signal)

        st.markdown(f"""
        <div style="background:{card_bg};border:1px solid {border_c};border-radius:16px;
                    padding:1.5rem 2rem;margin-bottom:1rem;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:1rem;">
            <div style="display:flex;align-items:center;gap:1rem;">
              <div style="width:56px;height:56px;border-radius:12px;background:#1f4e79;
                          display:flex;align-items:center;justify-content:center;
                          color:white;font-weight:700;font-size:1rem;">{abbr}</div>
              <div>
                <div style="font-size:1.6rem;font-weight:700;color:{name_c};">{d.company_name or d.symbol}</div>
                <div style="color:{label_c};font-size:0.85rem;margin-top:4px;">
                  NSE: {d.symbol} &nbsp;·&nbsp; Ref Date: {d.ref_date or '—'}
                </div>
              </div>
            </div>
            <div style="text-align:right;">
              <div style="font-size:1.8rem;font-weight:700;color:{val_c};">{price_str}</div>
              <div style="font-size:1.1rem;font-weight:700;margin-top:4px;">{badge} &nbsp;({cnt}/7)</div>
            </div>
          </div>
        </div>
        """, unsafe_allow_html=True)

        def rainbow_cell(label, val, is_buy):
            if val is None:
                bg, ind, ic = ("#374151" if dark else "#f3f4f6"), "—", label_c
            elif is_buy:
                bg, ind, ic = ("#052e16" if dark else "#f0fdf4"), "✅ BUY", "#16a34a"
            else:
                bg, ind, ic = ("#450a0a" if dark else "#fff1f2"), "❌ SELL", "#dc2626"
            vt = f"₹{val:,.2f}" if val is not None else "—"
            return f"""
            <div style="background:{bg};border:1px solid {border_c};border-radius:10px;
                        padding:0.75rem 1rem;">
              <div style="font-size:0.76rem;color:{label_c};margin-bottom:3px;">{label}</div>
              <div style="font-size:1rem;font-weight:600;color:{val_c};">
                {vt}
              </div>
              <div style="font-size:0.82rem;font-weight:700;color:{ic};margin-top:2px;">{ind}</div>
            </div>"""

        def row3(*cells):
            return ('<div style="display:grid;grid-template-columns:repeat(3,1fr);'
                    'gap:0.5rem;margin-bottom:0.5rem;">' + "".join(cells) + "</div>")

        def hdr(t):
            return f'<p style="color:{label_c};font-size:0.8rem;font-weight:600;margin:0.8rem 0 0.4rem;">{t}</p>'

        # Signal descriptions for each line
        grid  = hdr("Rainbow EMA Lines — value &amp; buy/sell signal")
        grid += row3(
            rainbow_cell("EMA   (line 1 — fastest)\nGreen if EMA ≥ EMAD1",    d.ema,   d.sig_ema),
            rainbow_cell("EMAD1 (line 2)\nGreen if EMAD1 ≥ EMAD2",           d.emad1, d.sig_d1),
            rainbow_cell("EMAD2 (line 3)\nGreen if EMAD2 ≥ EMAD3",           d.emad2, d.sig_d2),
        )
        grid += row3(
            rainbow_cell("EMAD3 (line 4)\nGreen if EMAD3 ≥ EMAD4",           d.emad3, d.sig_d3),
            rainbow_cell("EMAD4 (line 5)\nGreen if EMAD4 ≥ EMAD5",           d.emad4, d.sig_d4),
            rainbow_cell("EMAD5 (line 6)\nGreen if EMAD5 ≥ EMAD6",           d.emad5, d.sig_d5),
        )
        grid += row3(
            rainbow_cell("EMAD6 (line 7 — slowest)\nGreen if EMA ≥ EMAD6",   d.emad6, d.sig_d6),
            "", "",
        )
        st.markdown(grid, unsafe_allow_html=True)

    st.markdown("---")
    nse_sym = d.symbol
    st.markdown("**🔗 Open in:**")
    bc1, bc2, bc3, bc4, bc5 = st.columns(5)
    with bc1:
        st.link_button("📈 NSE Chart",
                       f"https://www.nseindia.in/get-quotes/equity?symbol={nse_sym}",
                       width='stretch', type="primary")
    with bc2:
        st.link_button("📊 TradingView",
                       f"https://in.tradingview.com/chart/?symbol=NSE%3A{nse_sym}&interval=D",
                       width='stretch')
    with bc3:
        st.link_button("🔍 Screener.in",
                       f"https://www.screener.in/company/{nse_sym}/",
                       width='stretch')
    with bc4:
        if st.button("🔄 Refresh", width='stretch', type="primary", key="guru_refresh_card"):
            st.session_state.guru_do_refresh = True
            st.rerun()
    with bc5:
        _live_btn("guru", "guru_do_refresh", "guru_live_card")


def _render_guru_zone_table(items: list, zone_key: str):
    """Renders a filtered zone sub-table with its own export, navigation, and Refresh."""
    rows = []
    for d in items:
        rows.append({
            "Symbol":    d.symbol,
            "Company":   d.company_name or d.symbol,
            "Ref Date":  d.ref_date or "—",
            "Price (₹)": d.current_price,
            "EMA":       d.ema,
            "EMAD1":     d.emad1,
            "EMAD2":     d.emad2,
            "EMAD3":     d.emad3,
            "EMAD4":     d.emad4,
            "EMAD5":     d.emad5,
            "EMAD6":     d.emad6,
            "EMA Sig":   _sig_label(d.sig_ema)  if d.sig_ema  is not None else "—",
            "D1 Sig":    _sig_label(d.sig_d1)   if d.sig_d1   is not None else "—",
            "D2 Sig":    _sig_label(d.sig_d2)   if d.sig_d2   is not None else "—",
            "D3 Sig":    _sig_label(d.sig_d3)   if d.sig_d3   is not None else "—",
            "D4 Sig":    _sig_label(d.sig_d4)   if d.sig_d4   is not None else "—",
            "D5 Sig":    _sig_label(d.sig_d5)   if d.sig_d5   is not None else "—",
            "D6 Sig":    _sig_label(d.sig_d6)   if d.sig_d6   is not None else "—",
            "GURU BUY":  f"{_guru_badge(d.guru_signal)} ({d.buy_count}/7)" if d.buy_count is not None else "—",
        })

    zdf = pd.DataFrame(rows)

    # Export
    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", zdf.to_csv(index=False).encode(),
            f"guru_{zone_key}_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key=f"{zone_key}_csv_dl",
        )
    with ec2:
        try:
            import io as _io
            _buf = _io.BytesIO()
            zdf.to_excel(_buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", _buf.getvalue(),
                               f"guru_{zone_key}_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key=f"{zone_key}_xls_dl")
        except Exception:
            pass

    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    zdf = _df_filter_sort(zdf, f"guru_zone_{zone_key}")
    zevt = st.dataframe(
        zdf, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="single-row",
        key=f"{zone_key}_df",
        column_config={
            "Symbol":    txt_col("Symbol",   width="small"),
            "Company":   txt_col("Company",  width="medium"),
            "Ref Date":  txt_col("Ref Date", width="small"),
            "Price (₹)": num_col("Price (₹)", format="₹%.2f"),
            "EMA":       num_col("EMA",   format="₹%.2f"),
            "EMAD1":     num_col("EMAD1", format="₹%.2f"),
            "EMAD2":     num_col("EMAD2", format="₹%.2f"),
            "EMAD3":     num_col("EMAD3", format="₹%.2f"),
            "EMAD4":     num_col("EMAD4", format="₹%.2f"),
            "EMAD5":     num_col("EMAD5", format="₹%.2f"),
            "EMAD6":     num_col("EMAD6", format="₹%.2f"),
            "EMA Sig":   txt_col("EMA Sig",  width="small"),
            "D1 Sig":    txt_col("D1 Sig",   width="small"),
            "D2 Sig":    txt_col("D2 Sig",   width="small"),
            "D3 Sig":    txt_col("D3 Sig",   width="small"),
            "D4 Sig":    txt_col("D4 Sig",   width="small"),
            "D5 Sig":    txt_col("D5 Sig",   width="small"),
            "D6 Sig":    txt_col("D6 Sig",   width="small"),
            "GURU BUY":  txt_col("GURU BUY", width="medium"),
        },
    )

    # Row selection → navigation
    sel_rows = zevt.selection.rows if hasattr(zevt, "selection") else []
    sel_sym  = None
    if sel_rows:
        idx = sel_rows[0]
        sel_sym = zdf.iloc[idx]["Symbol"]
        st.info(f"Selected: **{zdf.iloc[idx]['Company']}** ({sel_sym})"
                f"  —  {zdf.iloc[idx]['GURU BUY']}")

    col1, col2, col3, col4 = st.columns([2, 2, 2, 2])
    with col4:
        if st.button("🔄 Refresh", key=f"{zone_key}_refresh", width='stretch', type="primary"):
            st.session_state.guru_do_refresh = True
            st.rerun()
    if sel_sym:
        with col1:
            st.link_button("📈 NSE Chart",
                           f"https://www.nseindia.in/get-quotes/equity?symbol={sel_sym}",
                           width='stretch', type="primary")
        with col2:
            st.link_button("📊 TradingView",
                           f"https://in.tradingview.com/chart/?symbol=NSE%3A{sel_sym}&interval=D",
                           width='stretch')
        with col3:
            st.link_button("🔍 Screener.in",
                           f"https://www.screener.in/company/{sel_sym}/",
                           width='stretch')
    else:
        with col1:
            st.button("📈 NSE Chart",    disabled=True, width='stretch', key=f"{zone_key}_nse_dis")
        with col2:
            st.button("📊 TradingView", disabled=True, width='stretch', key=f"{zone_key}_tv_dis")
        with col3:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key=f"{zone_key}_sc_dis")
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")


def _render_guru_buy_table(guru_list: list):
    rows = []
    for d in guru_list:
        rows.append({
            "Symbol":       d.symbol,
            "Company":      d.company_name or d.symbol,
            "Ref Date":     d.ref_date or "—",
            "Price (₹)":    d.current_price,
            # EMA values
            "EMA":          d.ema,
            "EMAD1":        d.emad1,
            "EMAD2":        d.emad2,
            "EMAD3":        d.emad3,
            "EMAD4":        d.emad4,
            "EMAD5":        d.emad5,
            "EMAD6":        d.emad6,
            # Signal per line
            "EMA Sig":      _sig_label(d.sig_ema)  if d.sig_ema  is not None else "—",
            "D1 Sig":       _sig_label(d.sig_d1)   if d.sig_d1   is not None else "—",
            "D2 Sig":       _sig_label(d.sig_d2)   if d.sig_d2   is not None else "—",
            "D3 Sig":       _sig_label(d.sig_d3)   if d.sig_d3   is not None else "—",
            "D4 Sig":       _sig_label(d.sig_d4)   if d.sig_d4   is not None else "—",
            "D5 Sig":       _sig_label(d.sig_d5)   if d.sig_d5   is not None else "—",
            "D6 Sig":       _sig_label(d.sig_d6)   if d.sig_d6   is not None else "—",
            # Overall
            "GURU BUY":     f"{_guru_badge(d.guru_signal)} ({d.buy_count}/7)" if d.buy_count is not None else "—",
        })
        if d.error:
            rows[-1]["Error"] = d.error

    df = pd.DataFrame(rows)
    st.markdown("---")

    h1, h2, h3, h4, h5 = st.columns([2, 2, 1, 1, 1])
    with h1:
        st.markdown(f"### 🟢 GURU BUY Results — {len(df)} stock(s)")
    with h2:
        ts = st.session_state.get("guru_last_fetched_at")
        if ts:
            hour = ts.hour % 12 or 12
            ampm = "a.m." if ts.hour < 12 else "p.m."
            ts_str = f"{ts.day} {ts.strftime('%b %Y')}, {hour}:{ts.strftime('%M')} {ampm}"
            st.markdown(
                f"<p style='margin-top:0.6rem;color:gray;font-size:0.85rem;'>🕐 Fetched: {ts_str}</p>",
                unsafe_allow_html=True,
            )
    with h3:
        if st.button("💾 Save", key="save_guru_table", width='stretch',
                     help="Save current results to your account"):
            if st.session_state.get("guru_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("guru_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.guru_data]
                _save_scan(_u, _n, _d, scan_type="guru_buy")
                st.toast("✅ Saved!", icon="💾")
    with h4:
        if st.button("🔄 Refresh", key="guru_refresh_tbl", width='stretch', type="primary"):
            st.session_state.guru_do_refresh = True
            st.rerun()
    with h5:
        _live_btn("guru", "guru_do_refresh", "guru_live_table")

    # Summary
    retrieved = df["Price (₹)"].notna().sum()
    buy_total  = df["GURU BUY"].str.contains("BUY", na=False).sum()
    ref_dates  = df["Ref Date"].dropna()
    latest_ref = ref_dates.iloc[0] if not ref_dates.empty else "—"
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Stocks Scanned",   len(df))
    c2.metric("Data Retrieved",   int(retrieved))
    c3.metric("🟢 BUY signals",   int(buy_total))
    c4.metric("Trading Day",      latest_ref, help=f"Trading day used for analysis: {latest_ref}")

    st.markdown("---")

    # Export
    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"guru_buy_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key="guru_csv_dl",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"guru_buy_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key="guru_xls_dl")
        except Exception:
            pass

    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    df = _df_filter_sort(df, "guru_buy")
    evt = st.dataframe(
        df, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="single-row",
        column_config={
            "Symbol":    txt_col("Symbol",   width="small"),
            "Company":   txt_col("Company",  width="medium"),
            "Ref Date":  txt_col("Ref Date", width="small"),
            "Price (₹)": num_col("Price (₹)", format="₹%.2f"),
            "EMA":       num_col("EMA",   format="₹%.2f"),
            "EMAD1":     num_col("EMAD1", format="₹%.2f"),
            "EMAD2":     num_col("EMAD2", format="₹%.2f"),
            "EMAD3":     num_col("EMAD3", format="₹%.2f"),
            "EMAD4":     num_col("EMAD4", format="₹%.2f"),
            "EMAD5":     num_col("EMAD5", format="₹%.2f"),
            "EMAD6":     num_col("EMAD6", format="₹%.2f"),
            "EMA Sig":   txt_col("EMA Sig",  width="small"),
            "D1 Sig":    txt_col("D1 Sig",   width="small"),
            "D2 Sig":    txt_col("D2 Sig",   width="small"),
            "D3 Sig":    txt_col("D3 Sig",   width="small"),
            "D4 Sig":    txt_col("D4 Sig",   width="small"),
            "D5 Sig":    txt_col("D5 Sig",   width="small"),
            "D6 Sig":    txt_col("D6 Sig",   width="small"),
            "GURU BUY":  txt_col("GURU BUY", width="medium"),
        },
    )

    # Row selection → navigation
    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    selected_sym = None
    if selected_rows:
        idx = selected_rows[0]
        selected_sym = df.iloc[idx]["Symbol"]
        st.info(f"Selected: **{df.iloc[idx]['Company']}** ({selected_sym})"
                f"  —  {df.iloc[idx]['GURU BUY']}")

    col1, col2, col3, col4 = st.columns([2, 2, 2, 2])
    with col4:
        if st.button("🗑️ Clear Results", key="guru_clr"):
            _clear_results("guru_data")
            st.rerun()
    if selected_sym:
        with col1:
            st.link_button("📈 NSE Chart",
                           f"https://www.nseindia.in/get-quotes/equity?symbol={selected_sym}",
                           width='stretch', type="primary")
        with col2:
            st.link_button("📊 TradingView",
                           f"https://in.tradingview.com/chart/?symbol=NSE%3A{selected_sym}&interval=D",
                           width='stretch')
        with col3:
            st.link_button("🔍 Screener.in",
                           f"https://www.screener.in/company/{selected_sym}/",
                           width='stretch')
    else:
        with col1:
            st.button("📈 NSE Chart",    disabled=True, width='stretch', key="guru_nse_dis")
        with col2:
            st.button("📊 TradingView", disabled=True, width='stretch', key="guru_tv_dis")
        with col3:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key="guru_sc_dis")
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")

    # ── Buying Zone ───────────────────────────────────────────────────────────
    buying_zone = [d for d in guru_list if d.sig_ema is True and d.sig_d1 is True]
    with st.expander(
        f"🟢 Buying Zone Stocks — {len(buying_zone)} stock(s)  (EMA Sig ✅ AND D1 Sig ✅)",
        expanded=True,
    ):
        if buying_zone:
            _render_guru_zone_table(buying_zone, zone_key="bz")
        else:
            st.info("No stocks currently in the Buying Zone (need EMA Sig ✅ AND D1 Sig ✅).")

    # ── Selling Zone ──────────────────────────────────────────────────────────
    selling_zone = [d for d in guru_list if d.sig_d5 is False and d.sig_d6 is False]
    with st.expander(
        f"🔴 Selling Zone Stocks — {len(selling_zone)} stock(s)  (D5 Sig ❌ AND D6 Sig ❌)",
        expanded=True,
    ):
        if selling_zone:
            _render_guru_zone_table(selling_zone, zone_key="sz")
        else:
            st.info("No stocks currently in the Selling Zone (need D5 Sig ❌ AND D6 Sig ❌).")


# ── SMC Premium / Discount Zones ─────────────────────────────────────────────

_ZONE_EMOJI = {
    "Premium":      "🔴",
    "Near Premium": "🟠",
    "Equilibrium":  "🟡",
    "Near Discount":"🟢",
    "Discount":     "💚",
}

_ZONE_DESC = {
    "Premium":      "Price is in the top 5 % of the swing range — expensive territory.",
    "Near Premium": "Price is in the upper half of the swing range — above equilibrium.",
    "Equilibrium":  "Price is near the midpoint of the swing range — fair value.",
    "Near Discount":"Price is in the lower half of the swing range — below equilibrium.",
    "Discount":     "Price is in the bottom 5 % of the swing range — discounted territory.",
}


def _zone_badge(zone: str) -> str:
    return f"{_ZONE_EMOJI.get(zone, '—')} {zone}" if zone else "—"


def _reach_label(val) -> str:
    if val is True:  return "✅ Yes"
    if val is False: return "❌ No"
    return "—"


def _fvg_label(val) -> str:
    if val == "Bullish": return "✅ Bullish"
    if val == "Bearish": return "⚠️ Bearish"
    return "❌ None"


def _render_smc_analysis():
    _auto_restore_scan("smc_data", _load_smc_session, "smc")

    today = _today_ist()
    if st.session_state.pop("_live_pending_smc", False):
        st.session_state["smc_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date = _ref_date_default("smc_ref_date", "smc_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Zones are calculated as of this date. Weekends / market holidays auto-roll back to the previous trading day.",
            key="smc_date_picker",
        )
        st.session_state.smc_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "Implements the LuxAlgo <b>Smart Money Concepts</b> Premium &amp; Discount Zones logic. "
            "Swing size = 50 bars (default). Weekends / holidays auto-roll back.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="smc_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="smc_scan_m")
        with c2:
            st.caption("Use NSE symbols. Data fetched from Yahoo Finance — same source as the LuxAlgo SMC indicator.")
        if scan_btn and txt.strip():
            st.session_state["_smc_pending_scan_name"] = f"SMC — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="smc_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="smc_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv", key="smc_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_smc_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    if symbols:
        scan_name = st.session_state.pop("_smc_pending_scan_name", "SMC Scan")
        st.markdown(
            f"**Calculating SMC zones for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_smc_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)
        # Snap date picker to the actual trading day used (may differ when ref_date is a holiday)
        for _rd in st.session_state.get("smc_data", []):
            if _rd.ref_date and not _rd.error:
                try:
                    from datetime import date as _dp
                    _actual = _dp.fromisoformat(_rd.ref_date)
                    if _actual != ref_date_val:
                        st.session_state["smc_date_picker"] = _actual
                        st.rerun()
                except Exception:
                    pass
                break

    if st.session_state.get("smc_do_refresh"):
        st.session_state.smc_do_refresh = False
        syms = st.session_state.get("smc_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("smc_data", [])]
        if syms:
            scan_name = st.session_state.get("smc_active_scan_name") or "SMC Refresh"
            st.markdown(f"**Refreshing SMC zones for {len(syms)} symbol(s)…**")
            _do_smc_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)
            # Snap date picker to the actual trading day used
            for _rd in st.session_state.get("smc_data", []):
                if _rd.ref_date and not _rd.error:
                    try:
                        from datetime import date as _dp2
                        _actual2 = _dp2.fromisoformat(_rd.ref_date)
                        if _actual2 != ref_date_val:
                            st.session_state["smc_date_picker"] = _actual2
                            st.rerun()
                    except Exception:
                        pass
                    break

    data = st.session_state.get("smc_data", [])
    if not data:
        return

    if len(data) == 1:
        _render_smc_card(data[0])
    else:
        _render_smc_table(data)


def _render_smc_card(d):
    dark = st.session_state.dark_mode
    card_bg  = "#161b22" if dark else "#ffffff"
    border_c = "#30363d" if dark else "#dde3ec"
    label_c  = "#8b949e" if dark else "#6b7280"
    val_c    = "#c9d1d9" if dark else "#111827"
    name_c   = "#58a6ff" if dark else "#1f4e79"

    if d.error:
        st.error(f"❌ Could not calculate SMC zones for **{d.symbol}**: {d.error}")
    else:
        abbr = "".join(w[0] for w in d.symbol.split()[:3]).upper()[:3]
        price_str = f"₹ {d.current_price:,.2f}" if d.current_price else "—"
        badge = _zone_badge(d.zone)
        pct_str = f"{d.zone_pct:.1f} %" if d.zone_pct is not None else "—"
        reach_str = _reach_label(d.reached_discount)
        reach_color = "#16a34a" if d.reached_discount else ("#dc2626" if d.reached_discount is False else "#888")

        # Zone colours for the visual bar
        zone_colors = {
            "Premium":       "#F23645",
            "Near Premium":  "#FF7849",
            "Equilibrium":   "#878b94",
            "Near Discount": "#089981",
            "Discount":      "#16a34a",
        }
        zone_color = zone_colors.get(d.zone, "#888")

        st.markdown(f"""
        <div style="background:{card_bg};border:1px solid {border_c};border-radius:16px;
                    padding:1.5rem 2rem;margin-bottom:1rem;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:1rem;">
            <div style="display:flex;align-items:center;gap:1rem;">
              <div style="width:56px;height:56px;border-radius:12px;background:#1f4e79;
                          display:flex;align-items:center;justify-content:center;
                          color:white;font-weight:700;font-size:1rem;flex-shrink:0;">{abbr}</div>
              <div>
                <div style="font-size:1.6rem;font-weight:700;color:{name_c};line-height:1.2;">
                  {d.company_name or d.symbol}
                </div>
                <div style="color:{label_c};font-size:0.85rem;margin-top:4px;">
                  NSE: {d.symbol} &nbsp;·&nbsp; Ref Date: {d.ref_date or '—'}
                </div>
              </div>
            </div>
            <div style="text-align:right;">
              <div style="font-size:1.8rem;font-weight:700;color:{val_c};">{price_str}</div>
              <div style="font-size:1.1rem;font-weight:700;color:{zone_color};margin-top:4px;">
                {badge}
              </div>
              <div style="font-size:0.95rem;font-weight:700;color:{reach_color};margin-top:4px;">
                Reached Discount: {reach_str}
              </div>
              <div style="font-size:0.85rem;color:{label_c};margin-top:2px;">
                Position in range: {pct_str}
              </div>
            </div>
          </div>
        </div>
        """, unsafe_allow_html=True)

        # Zone description
        st.info(f"**{badge}** — {_ZONE_DESC.get(d.zone, '')}")

        # Visual zone bar
        pct = d.zone_pct or 0.0
        bar_pct = max(0.0, min(100.0, pct))
        st.markdown(
            f"<div style='margin:0.5rem 0 1rem;'>"
            f"  <div style='display:flex;justify-content:space-between;font-size:0.75rem;color:{label_c};margin-bottom:4px;'>"
            f"    <span>Discount</span><span>Equilibrium</span><span>Premium</span>"
            f"  </div>"
            f"  <div style='background:#374151;border-radius:8px;height:16px;overflow:hidden;'>"
            f"    <div style='height:100%;width:{bar_pct:.1f}%;background:{zone_color};border-radius:8px;'></div>"
            f"  </div>"
            f"  <div style='display:flex;justify-content:space-between;font-size:0.75rem;color:{label_c};margin-top:3px;'>"
            f"    <span>₹{d.swing_low:,.2f}</span><span>₹{(d.swing_high+d.swing_low)/2:,.2f}</span><span>₹{d.swing_high:,.2f}</span>"
            f"  </div>"
            f"</div>",
            unsafe_allow_html=True,
        )

        # Zone boundary grid
        def zone_cell(label, price, is_current_zone=False):
            bg = zone_colors.get(d.zone, "#888") if is_current_zone else (
                "#374151" if dark else "#f3f4f6"
            )
            txt_color = "#ffffff" if is_current_zone else val_c
            price_txt = f"₹{price:,.2f}" if price is not None else "—"
            return f"""
            <div style="background:{bg};border:1px solid {border_c};border-radius:10px;
                        padding:0.75rem 1rem;">
              <div style="font-size:0.76rem;color:{'#ffffff' if is_current_zone else label_c};margin-bottom:3px;">{label}</div>
              <div style="font-size:1rem;font-weight:600;color:{txt_color};">{price_txt}</div>
            </div>"""

        def row3(*cells):
            return ('<div style="display:grid;grid-template-columns:repeat(3,1fr);'
                    'gap:0.5rem;margin-bottom:0.5rem;">' + "".join(cells) + "</div>")

        def hdr(t):
            return f'<p style="color:{label_c};font-size:0.8rem;font-weight:600;margin:0.8rem 0 0.4rem;">{t}</p>'

        grid  = hdr("Zone Boundaries (LuxAlgo SMC)")
        grid += row3(
            zone_cell("Swing High (top)", d.swing_high, d.zone == "Premium"),
            zone_cell("Premium Bottom   (95%)", d.premium_bottom, d.zone == "Premium"),
            zone_cell("Near Premium Top (52.5%)", d.eq_top, d.zone == "Near Premium"),
        )
        grid += row3(
            zone_cell("Equilibrium Top  (52.5%)", d.eq_top,    d.zone == "Equilibrium"),
            zone_cell("Equilibrium Bottom (47.5%)", d.eq_bottom, d.zone == "Equilibrium"),
            zone_cell("Near Discount Bottom (47.5%)", d.eq_bottom, d.zone == "Near Discount"),
        )
        grid += row3(
            zone_cell("Discount Top     (5%)", d.discount_top, d.zone == "Discount"),
            zone_cell("Swing Low (bottom)", d.swing_low, d.zone == "Discount"),
            zone_cell("Current Price (Close)", d.current_price),
        )
        grid += hdr(f"Reference-Date Candle  ({d.ref_date})")
        # Highlight day_low cell in green if it reached the discount zone
        disc_low = d.reached_discount is True
        grid += row3(
            zone_cell("Day Open",  d.day_open),
            zone_cell("Day High",  d.day_high),
            zone_cell("Day Low  ← Discount check", d.day_low, disc_low),
        )
        st.markdown(grid, unsafe_allow_html=True)

        # Explicit reached-discount callout
        if d.reached_discount is True:
            st.success(
                f"✅ **Reached Discount Zone on {d.ref_date}** — "
                f"Day Low ₹{d.day_low:,.2f} ≤ Discount boundary ₹{d.discount_top:,.2f}"
            )
        elif d.reached_discount is False:
            st.warning(
                f"❌ **Did NOT reach Discount Zone on {d.ref_date}** — "
                f"Day Low ₹{d.day_low:,.2f} > Discount boundary ₹{d.discount_top:,.2f}"
            )

    st.markdown("---")
    nse_sym = d.symbol
    st.markdown("**🔗 Open in:**")
    bc1, bc2, bc3, bc4, bc5 = st.columns(5)
    with bc1:
        st.link_button("📈 NSE Chart",
                       f"https://www.nseindia.in/get-quotes/equity?symbol={nse_sym}",
                       width='stretch', type="primary")
    with bc2:
        st.link_button("📊 TradingView",
                       f"https://in.tradingview.com/chart/?symbol=NSE%3A{nse_sym}&interval=D",
                       width='stretch')
    with bc3:
        st.link_button("🔍 Screener.in",
                       f"https://www.screener.in/company/{nse_sym}/",
                       width='stretch')
    with bc4:
        if st.button("🔄 Refresh SMC", width='stretch', type="primary",
                     key="smc_refresh_card"):
            st.session_state.smc_do_refresh = True
            st.rerun()
    with bc5:
        _live_btn("smc", "smc_do_refresh", "smc_live_card")


def _render_smc_table(smc_list: list):
    rows = []
    for d in smc_list:
        rows.append({
            "Symbol":              d.symbol,
            "Company":             d.company_name or d.symbol,
            "Close (₹)":           d.day_close,
            "Price (₹)":           d.current_price,
            "Zone":                _zone_badge(d.zone) if d.zone else ("❌ " + (d.error or "Error")),
            "Zone %":              d.zone_pct,
            "Reached Discount?":   _reach_label(d.reached_discount),
            "FVG?":                _fvg_label(d.fvg),
            "Day Low":             d.day_low,
            "Discount ↑":          d.discount_top,
            "Swing High":          d.swing_high,
            "SH Date":             getattr(d, "swing_high_date", None) or "",
            "Swing Low":           d.swing_low,
            "SL Date":             getattr(d, "swing_low_date", None) or "",
            "Premium ↓":           d.premium_bottom,
            "Eq Top":              d.eq_top,
            "Eq Bottom":           d.eq_bottom,
        })
        if d.error:
            rows[-1]["Error"] = d.error

    df = pd.DataFrame(rows)

    # ── 🚨 MUST BUY / ACCUMULATE Alert ───────────────────────────────────────
    alert_stocks = [d for d in smc_list if d.buy_signal]
    if alert_stocks:
        dark = st.session_state.get("dark_mode", False)
        alert_bg     = "#052e16" if dark else "#f0fdf4"
        alert_border = "#16a34a"
        alert_text   = "#bbf7d0" if dark else "#14532d"
        symbols_str  = "  |  ".join(
            f"**{d.symbol}** ({d.company_name or d.symbol})" for d in alert_stocks
        )
        st.markdown(
            f"""
<div style="background:{alert_bg};border:2px solid {alert_border};border-radius:12px;
            padding:1rem 1.4rem;margin-bottom:1rem;">
  <div style="font-size:1.3rem;font-weight:800;color:{alert_border};margin-bottom:0.4rem;">
    🚨 MUST BUY / START ACCUMULATE — {len(alert_stocks)} stock(s) flagged
  </div>
  <div style="color:{alert_text};font-size:0.9rem;line-height:1.7;">
    Criteria: <b>Discount / Near Discount Zone</b> (bottom 47.5% of swing range) + <b>Bullish FVG</b> (gap-up imbalance) on the reference date.<br>
    {symbols_str}
  </div>
</div>
""",
            unsafe_allow_html=True,
        )

        # Alert detail table
        num_col_a = st.column_config.NumberColumn
        txt_col_a = st.column_config.TextColumn
        alert_rows = [{
            "Symbol":          d.symbol,
            "Company":         d.company_name or d.symbol,
            "Close (₹)":       d.day_close,
            "Zone":            _zone_badge(d.zone),
            "Zone %":          d.zone_pct,
            "FVG?":            _fvg_label(d.fvg),
            "Reached Disc?":   _reach_label(d.reached_discount),
            "Day Low":         d.day_low,
            "Discount ↑":      d.discount_top,
            "Swing Low":       d.swing_low,
        } for d in alert_stocks]
        st.dataframe(
            pd.DataFrame(alert_rows),
            width="stretch", hide_index=True,
            key="smc_alert_df",
            column_config={
                "Symbol":        txt_col_a("Symbol",      width="small"),
                "Company":       txt_col_a("Company",     width="medium"),
                "Close (₹)":     num_col_a("Close (₹)",   format="₹%.2f"),
                "Zone":          txt_col_a("Zone",         width="medium"),
                "Zone %":        num_col_a("Zone %",       format="%.1f %%"),
                "FVG?":          txt_col_a("FVG?",         width="small"),
                "Reached Disc?": txt_col_a("Reached Disc?", width="small"),
                "Day Low":       num_col_a("Day Low",      format="₹%.2f"),
                "Discount ↑":    num_col_a("Discount ↑",   format="₹%.2f"),
                "Swing Low":     num_col_a("Swing Low",    format="₹%.2f"),
            },
        )

    st.markdown("---")

    h1, h2, h3, h4, h5 = st.columns([2, 2, 1, 1, 1])
    with h1:
        st.markdown(f"### 💹 SMC Zone Results — {len(df)} stock(s)")
    with h2:
        ts = st.session_state.get("smc_last_fetched_at")
        if ts:
            hour = ts.hour % 12 or 12
            ampm = "a.m." if ts.hour < 12 else "p.m."
            ts_str = f"{ts.day} {ts.strftime('%b %Y')}, {hour}:{ts.strftime('%M')} {ampm}"
            st.markdown(
                f"<p style='margin-top:0.6rem;color:gray;font-size:0.85rem;'>🕐 Fetched: {ts_str}</p>",
                unsafe_allow_html=True,
            )
    with h3:
        if st.button("💾 Save", key="save_smc_table", width='stretch',
                     help="Save current results to your account"):
            if st.session_state.get("smc_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("smc_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.smc_data]
                _save_scan(_u, _n, _d, scan_type="smc")
                st.toast("✅ Saved!", icon="💾")
    with h4:
        if st.button("🔄 Refresh", key="smc_refresh_tbl", width='stretch', type="primary"):
            st.session_state.smc_do_refresh = True
            st.rerun()
    with h5:
        _live_btn("smc", "smc_do_refresh", "smc_live_table")

    # Summary metrics
    retrieved    = df["Price (₹)"].notna().sum()
    discount_ct  = df["Zone"].str.contains("Discount", na=False).sum()
    premium_ct   = df["Zone"].str.contains("Premium", na=False).sum()
    reached_ct   = (df["Reached Discount?"] == "✅ Yes").sum()
    fvg_ct       = (df["FVG?"] != "❌ None").sum()
    buy_sig_ct   = sum(1 for d in smc_list if d.buy_signal)
    latest_ref   = next((d.ref_date for d in smc_list if d.ref_date and not d.error), "—")
    c1, c2, c3, c4, c5, c6, c7, c8 = st.columns(8)
    c1.metric("Stocks Scanned",      len(df))
    c2.metric("Data Retrieved",      int(retrieved))
    c3.metric("Trading Day",         latest_ref, help=f"Trading day used for analysis: {latest_ref}")
    c4.metric("💚 Discount Zone",    int(discount_ct))
    c5.metric("🔴 Premium Zone",     int(premium_ct))
    c6.metric("✅ Reached Discount", int(reached_ct))
    c7.metric("📊 FVG",              int(fvg_ct))
    c8.metric("🚨 MUST BUY",         int(buy_sig_ct))

    st.markdown("---")

    # Export
    ec1, ec2, *_ = st.columns([1, 1, 4])
    with ec1:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"smc_zones_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key="smc_csv_dl",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"smc_zones_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key="smc_xls_dl")
        except Exception:
            pass

    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    df = _df_filter_sort(df, "smc")
    evt = st.dataframe(
        df, width="stretch", hide_index=True,
        on_select="rerun", selection_mode="single-row",
        column_config={
            "Symbol":              txt_col("Symbol",   width="small"),
            "Company":             txt_col("Company",  width="medium"),
            "Close (₹)":           num_col("Close (₹)", format="₹%.2f"),
            "Price (₹)":           num_col("Price (₹)", format="₹%.2f"),
            "Zone":                txt_col("Zone",      width="medium"),
            "Zone %":              num_col("Zone %",    format="%.1f %%"),
            "Reached Discount?":   txt_col("Reached Discount?", width="small"),
            "FVG?":                txt_col("FVG?",      width="small"),
            "Day Low":             num_col("Day Low",   format="₹%.2f"),
            "Discount ↑":          num_col("Discount ↑", format="₹%.2f"),
            "Swing High":          num_col("Swing High",  format="₹%.2f"),
            "SH Date":             txt_col("SH Date",     width="small"),
            "Swing Low":           num_col("Swing Low",   format="₹%.2f"),
            "SL Date":             txt_col("SL Date",     width="small"),
            "Premium ↓":           num_col("Premium ↓",   format="₹%.2f"),
            "Eq Top":              num_col("Eq Top",      format="₹%.2f"),
            "Eq Bottom":           num_col("Eq Bottom",   format="₹%.2f"),
        },
    )

    # Row selection → navigation
    selected_rows = evt.selection.rows if hasattr(evt, "selection") else []
    selected_sym = None
    if selected_rows:
        idx = selected_rows[0]
        selected_sym = df.iloc[idx]["Symbol"]
        st.info(f"Selected: **{df.iloc[idx]['Company']}** ({selected_sym})  —  {df.iloc[idx]['Zone']}")

    # Zone filter expanders
    buy_signal_stocks  = [d for d in smc_list if d.buy_signal]
    reached_stocks     = [d for d in smc_list if d.reached_discount is True]
    discount_stocks    = [d for d in smc_list if d.zone == "Discount"]
    near_disc_stocks   = [d for d in smc_list if d.zone == "Near Discount"]
    eq_stocks          = [d for d in smc_list if d.zone == "Equilibrium"]
    near_prem_stocks   = [d for d in smc_list if d.zone == "Near Premium"]
    premium_stocks     = [d for d in smc_list if d.zone == "Premium"]

    def _zone_mini_table(items, key_prefix):
        if not items:
            return
        mini_rows = [{
            "Symbol":              d.symbol,
            "Company":             d.company_name or d.symbol,
            "Close (₹)":           d.day_close,
            "Price (₹)":           d.current_price,
            "Zone":                _zone_badge(d.zone),
            "Zone %":              d.zone_pct,
            "Reached Discount?":   _reach_label(d.reached_discount),
            "FVG?":                _fvg_label(d.fvg),
            "Day Low":             d.day_low,
            "Discount ↑":          d.discount_top,
            "Swing High":          d.swing_high,
            "SH Date":             getattr(d, "swing_high_date", None) or "",
            "Swing Low":           d.swing_low,
            "SL Date":             getattr(d, "swing_low_date", None) or "",
        } for d in items]
        mdf = pd.DataFrame(mini_rows)
        mini_evt = st.dataframe(
            mdf, width="stretch", hide_index=True,
            on_select="rerun", selection_mode="single-row",
            key=f"{key_prefix}_df",
            column_config={
                "Symbol":             txt_col("Symbol",   width="small"),
                "Company":            txt_col("Company",  width="medium"),
                "Close (₹)":          num_col("Close (₹)", format="₹%.2f"),
                "Price (₹)":          num_col("Price (₹)", format="₹%.2f"),
                "Zone":               txt_col("Zone",      width="medium"),
                "Zone %":             num_col("Zone %",    format="%.1f %%"),
                "Reached Discount?":  txt_col("Reached Discount?", width="small"),
                "FVG?":               txt_col("FVG?",      width="small"),
                "Day Low":            num_col("Day Low",   format="₹%.2f"),
                "Discount ↑":         num_col("Discount ↑", format="₹%.2f"),
                "Swing High":         num_col("Swing High", format="₹%.2f"),
                "SH Date":            txt_col("SH Date",    width="small"),
                "Swing Low":          num_col("Swing Low",  format="₹%.2f"),
                "SL Date":            txt_col("SL Date",    width="small"),
            },
        )
        # Row selection navigation
        sel = mini_evt.selection.rows if hasattr(mini_evt, "selection") else []
        sel_sym = mdf.iloc[sel[0]]["Symbol"] if sel else None
        col1, col2, col3, col4 = st.columns([2, 2, 2, 2])
        with col4:
            if st.button("🔄 Refresh", key=f"{key_prefix}_ref", width='stretch', type="primary"):
                st.session_state.smc_do_refresh = True
                st.rerun()
        if sel_sym:
            with col1:
                st.link_button("📈 NSE Chart",
                               f"https://www.nseindia.in/get-quotes/equity?symbol={sel_sym}",
                               width='stretch', type="primary")
            with col2:
                st.link_button("📊 TradingView",
                               f"https://in.tradingview.com/chart/?symbol=NSE%3A{sel_sym}&interval=D",
                               width='stretch')
            with col3:
                st.link_button("🔍 Screener.in",
                               f"https://www.screener.in/company/{sel_sym}/",
                               width='stretch')
        else:
            with col1:
                st.button("📈 NSE Chart",    disabled=True, width='stretch', key=f"{key_prefix}_nse_dis")
            with col2:
                st.button("📊 TradingView", disabled=True, width='stretch', key=f"{key_prefix}_tv_dis")
            with col3:
                st.button("🔍 Screener.in", disabled=True, width='stretch', key=f"{key_prefix}_sc_dis")
            st.caption("⬆️ Click a row above to enable navigation buttons")

    col1_b, col2_b, col3_b, col4_b = st.columns([2, 2, 2, 2])
    with col4_b:
        if st.button("🗑️ Clear Results", key="smc_clr"):
            _clear_results("smc_data")
            st.rerun()
    if selected_sym:
        with col1_b:
            st.link_button(
                "📈 NSE Chart",
                f"https://www.nseindia.in/get-quotes/equity?symbol={selected_sym}",
                width='stretch', type="primary",
            )
        with col2_b:
            st.link_button(
                "📊 TradingView",
                f"https://in.tradingview.com/chart/?symbol=NSE%3A{selected_sym}&interval=D",
                width='stretch',
            )
        with col3_b:
            st.link_button(
                "🔍 Screener.in",
                f"https://www.screener.in/company/{selected_sym}/",
                width='stretch',
            )
    else:
        with col1_b:
            st.button("📈 NSE Chart",    disabled=True, width='stretch', key="smc_nse_dis")
        with col2_b:
            st.button("📊 TradingView", disabled=True, width='stretch', key="smc_tv_dis")
        with col3_b:
            st.button("🔍 Screener.in", disabled=True, width='stretch', key="smc_sc_dis")
        st.caption("⬆️ Click a row in the table above to enable navigation buttons")

    st.markdown("---")

    with st.expander(f"🚨 MUST BUY / ACCUMULATE — {len(buy_signal_stocks)} stock(s)  (Discount / Near Discount + Bullish FVG)", expanded=bool(buy_signal_stocks)):
        if buy_signal_stocks:
            _zone_mini_table(buy_signal_stocks, "buy")
        else:
            st.info("No stocks currently meet the MUST BUY criteria (Discount / Near Discount zone + Bullish FVG).")

    with st.expander(f"✅ Reached Discount Zone — {len(reached_stocks)} stock(s)  (Day Low ≤ Discount boundary on ref date)", expanded=True):
        if reached_stocks:
            _zone_mini_table(reached_stocks, "rch")
        else:
            st.info("No stocks touched the Discount zone on this trading date.")

    with st.expander(f"💚 Discount Zone — {len(discount_stocks)} stock(s)  (closing price in bottom 5% of swing range)", expanded=False):
        if discount_stocks:
            _zone_mini_table(discount_stocks, "dsc")
        else:
            st.info("No stocks currently in the Discount zone.")

    with st.expander(f"🟢 Near Discount — {len(near_disc_stocks)} stock(s)  (5%–47.5%)", expanded=False):
        if near_disc_stocks:
            _zone_mini_table(near_disc_stocks, "ndsc")
        else:
            st.info("No stocks currently in the Near Discount zone.")

    with st.expander(f"🟡 Equilibrium — {len(eq_stocks)} stock(s)  (47.5%–52.5%)", expanded=False):
        if eq_stocks:
            _zone_mini_table(eq_stocks, "eq")
        else:
            st.info("No stocks currently in the Equilibrium zone.")

    with st.expander(f"🟠 Near Premium — {len(near_prem_stocks)} stock(s)  (52.5%–95%)", expanded=False):
        if near_prem_stocks:
            _zone_mini_table(near_prem_stocks, "nprem")
        else:
            st.info("No stocks currently in the Near Premium zone.")

    with st.expander(f"🔴 Premium Zone — {len(premium_stocks)} stock(s)  (top 5% of swing range)", expanded=False):
        if premium_stocks:
            _zone_mini_table(premium_stocks, "prem")
        else:
            st.info("No stocks currently in the Premium zone.")


# ── My Holdings ───────────────────────────────────────────────────────────────

_ASSET_TABS = [
    ("equity",       "📈 Equity"),
    ("gold_silver",  "🥇 Gold & Silver"),
    ("etf",          "🏦 ETFs"),
    ("reits_invits", "🏢 REITs & InvITs"),
]

# Static name map for Indian REITs & InvITs (NSE symbols → company name)
# These instruments are often not found by nsepython or yfinance
_REIT_INVIT_NAMES: dict = {
    # REITs
    "EMBASSY":      "Embassy Office Parks REIT",
    "MINDSPACE":    "Mindspace Business Parks REIT",
    "BROOKFIELD":   "Brookfield India Real Estate Trust",
    "NEXUS":        "Nexus Select Trust",
    # InvITs
    "INDIGRID":     "India Grid Trust InvIT",
    "POWERGRIDINV": "PowerGrid Infrastructure Investment Trust",
    "IRB":          "IRB Infrastructure Trust InvIT",
    "NHAI":         "NHAI InvIT",
    "CAPINVIT":     "Capital InvIT",
    "ATCFINREIT":   "ATC India Tower REIT",
    "BHARAT":       "Bharat Highway InvIT",
    "IRRFIN":       "IRR Financial Trust InvIT",
    "ORIANA":       "Oriana Power InvIT",
    "GPIL":         "GP Infra InvIT",
    "AGIIL":        "AGI InvIT",
}
_THRESHOLD = 3.14   # P&L% above this → Red card; below → Green card


def _holding_pnl(h: dict, live_prices: dict) -> tuple:
    """Return (pnl_amount, pnl_pct, holding_days, is_open, effective_price).

    For SELL rows: realized P&L = sell_price × sell_qty (full gross proceeds; base investment stays locked).
    For open BUY rows: virtual P&L = (live_price − buy_price) × remaining_qty.
    For legacy closed BUY rows (sell_date filled on the buy row): realized P&L.
    """
    from datetime import date as _date
    t_type    = h.get("transaction_type", "BUY")
    buy_price = float(h["buy_price"] or 0)

    if t_type == "SELL":
        sell_qty   = float(h.get("sell_qty") or h.get("buy_qty") or 0)
        sell_price = float(h.get("sell_price") or 0)
        invested   = buy_price * sell_qty
        pnl_amt    = round(sell_price * sell_qty, 2)  # Booked Profit = full sell proceeds (base investment stays unchanged)
        pnl_pct    = round(((sell_price - buy_price) / buy_price * 100) if buy_price else 0, 2)
        try:
            d1   = _date.fromisoformat(h["buy_date"])
            d2   = _date.fromisoformat(h["sell_date"])
            days = (d2 - d1).days
        except Exception:
            days = 0
        return pnl_amt, pnl_pct, days, False, sell_price

    # BUY row — legacy closed (sell_date filled directly on the buy row)
    if h.get("sell_date") and h.get("sell_price") and h.get("sell_qty"):
        s_qty    = float(h["sell_qty"])
        invested = buy_price * s_qty
        sell_val = float(h["sell_price"]) * s_qty
        pnl_amt  = round(sell_val, 2)                                                      # Booked Profit = full sell proceeds
        pnl_pct  = round(((float(h["sell_price"]) - buy_price) / buy_price * 100) if buy_price else 0, 2)
        try:
            d1   = _date.fromisoformat(h["buy_date"])
            d2   = _date.fromisoformat(h["sell_date"])
            days = (d2 - d1).days
        except Exception:
            days = 0
        return pnl_amt, pnl_pct, days, False, float(h["sell_price"])

    # Open BUY row — virtual P&L
    # Rows are independent of sells; use original buy_qty for per-lot P&L
    remaining = float(h.get("buy_qty") or 0)
    sym       = h["symbol"]
    live      = live_prices.get(sym)
    invested  = buy_price * remaining
    try:
        d1   = _date.fromisoformat(h["buy_date"])
        days = (_date.today() - d1).days
    except Exception:
        days = 0
    if live and remaining > 0:
        pnl_amt = round(live * remaining - invested, 2)
        pnl_pct = round((pnl_amt / invested * 100) if invested else 0, 2)
        return pnl_amt, pnl_pct, days, True, live
    return None, None, days, True, None


def _group_open_buys(open_entries: list, live_prices: dict,
                     sold_qty_map: dict = None) -> list:
    """Merge multiple open BUY rows for the same symbol into one aggregated tuple.
    Uses sold_qty_map (sym -> total sold qty from SELL rows) for accurate net qty."""
    from collections import defaultdict as _dd2
    from datetime import date as _date2

    groups: dict = _dd2(list)
    for entry in open_entries:
        groups[entry[0]["symbol"]].append(entry)

    result = []
    for sym, entries in groups.items():
        total_cost     = 0.0
        total_buy_qty  = 0.0
        earliest_date: str = ""
        name = ""

        for h, *_ in entries:
            buy_qty_h = float(h.get("buy_qty") or 0)
            total_cost     += float(h["buy_price"]) * buy_qty_h
            total_buy_qty  += buy_qty_h
            bd = h.get("buy_date", "") or ""
            if bd and (not earliest_date or bd < earliest_date):
                earliest_date = bd
            if not name and h.get("company_name"):
                name = h["company_name"]

        # Net qty = total bought minus total sold (from SELL transaction totals)
        sold_qty = (sold_qty_map or {}).get(sym, 0.0)
        total_remaining = max(0.0, total_buy_qty - sold_qty)

        avg_price = (total_cost / total_buy_qty) if total_buy_qty > 0 else 0.0
        live      = live_prices.get(sym)

        if live and total_remaining > 0:
            pnl_amt = round(live * total_remaining - total_cost, 2)
            pnl_pct = round((pnl_amt / total_cost * 100) if total_cost else 0.0, 2)
            eff_price = live
        else:
            pnl_amt = pnl_pct = eff_price = None

        try:
            days = (_date2.today() - _date2.fromisoformat(earliest_date)).days
        except Exception:
            days = 0

        merged_h = {
            "symbol":           sym,
            "company_name":     name or sym,
            "transaction_type": "BUY",
            "buy_price":        avg_price,
            "buy_qty":          total_remaining,
            "remaining_qty":    total_remaining,
            "buy_date":         earliest_date,
            "notes":            "",
            "_grouped":         len(entries) > 1,
            "_entry_count":     len(entries),
        }
        result.append((merged_h, pnl_amt, pnl_pct, days, True, eff_price))

    return result


def _portfolio_metrics_html(buy_cnt, sell_cnt, total_invested,
                             virt_pnl, virt_priced, total_booked,
                             cur_price, price_ts, net_qty, sold_qty, dark: bool,
                             any_qty_to_sell: bool = False) -> str:
    """Render the metric strip as a flex row of beautiful cards.
    Shows an orange Profit Alert card only when at least one symbol has qty-to-sell > 0."""
    card_bg  = "#1e2130" if dark else "#ffffff"
    card_bdr = "rgba(255,255,255,0.08)" if dark else "#e2e8f0"
    lbl_c    = "#94a3b8" if dark else "#64748b"
    val_c    = "#e2e8f0" if dark else "#0f172a"

    vpnl_c = ("#4ade80" if virt_pnl >= 0 else "#f87171") if dark else \
             ("#15803d" if virt_pnl >= 0 else "#b91c1c")
    vpnl_str = f"₹{virt_pnl:+,.2f}" if virt_priced > 0 else "—"
    bkd_str  = f"₹{total_booked:+,.2f}" if sell_cnt > 0 else "₹0.00"

    def card(label, value, vc=None, sub="", extra=""):
        vc = vc or val_c
        sub_html = (f'<div style="font-size:0.6rem;color:{lbl_c};margin-top:3px;">{sub}</div>'
                    if sub else "")
        return (
            f'<div style="background:{card_bg};border:1px solid {card_bdr};border-radius:12px;'
            f'padding:0.9rem 1rem;text-align:center;flex:1;min-width:110px;{extra}">'
            f'<div style="font-size:0.65rem;font-weight:600;text-transform:uppercase;'
            f'letter-spacing:0.07em;color:{lbl_c};margin-bottom:5px;">{label}</div>'
            f'<div style="font-size:1.5rem;font-weight:800;color:{vc};line-height:1.1;">{value}</div>'
            + sub_html +
            '</div>'
        )

    # Net Qty / Sold Qty card — two-line layout
    qty_card = (
        f'<div style="background:{card_bg};border:1px solid {card_bdr};border-radius:12px;'
        f'padding:0.9rem 1rem;text-align:center;flex:1;min-width:110px;">'
        f'<div style="font-size:0.65rem;font-weight:600;text-transform:uppercase;'
        f'letter-spacing:0.07em;color:{lbl_c};margin-bottom:5px;">Net Qty</div>'
        f'<div style="font-size:1.5rem;font-weight:800;color:{val_c};line-height:1.1;">{net_qty:,.0f} Units</div>'
        f'<div style="font-size:0.65rem;color:{lbl_c};margin-top:3px;font-weight:600;">'
        f'Sold Qty: {sold_qty:,.0f} Units</div>'
        f'</div>'
    )

    show_alert = any_qty_to_sell

    alert_html = ""
    if show_alert:
        alert_html = (
            f'<div style="background:linear-gradient(135deg,#ea580c,#f97316);'
            f'border-radius:12px;padding:0.9rem 1.1rem;text-align:center;flex:1.5;min-width:160px;'
            f'box-shadow:0 4px 20px rgba(234,88,12,0.35);">'
            f'<div style="font-size:0.65rem;font-weight:700;text-transform:uppercase;'
            f'letter-spacing:0.07em;color:rgba(255,255,255,0.75);margin-bottom:4px;">🚀 Profit Alert</div>'
            f'<div style="font-size:1.5rem;font-weight:900;color:#fff;line-height:1.1;">₹{virt_pnl:+,.0f}</div>'
            f'<div style="font-size:0.65rem;color:rgba(255,255,255,0.8);margin-top:3px;">'
            f'Portfolio up ₹1,000+ · Consider booking</div>'
            f'</div>'
        )

    bkd_card = (
        f'<div style="background:linear-gradient(135deg,#1d4ed8,#3b82f6);'
        f'border-radius:12px;padding:0.9rem 1.1rem;text-align:center;flex:1.5;min-width:160px;'
        f'box-shadow:0 4px 20px rgba(29,78,216,0.35);">'
        f'<div style="font-size:0.65rem;font-weight:700;text-transform:uppercase;'
        f'letter-spacing:0.07em;color:rgba(255,255,255,0.75);margin-bottom:4px;">💰 Booked Profit</div>'
        f'<div style="font-size:1.5rem;font-weight:900;color:#fff;line-height:1.1;">{bkd_str}</div>'
        f'</div>'
    )

    base_inv_card = (
        f'<div style="background:linear-gradient(135deg,#FFD700,#FFE033);'
        f'border-radius:12px;padding:0.9rem 1.1rem;text-align:center;flex:1.5;min-width:160px;'
        f'box-shadow:0 4px 20px rgba(255,215,0,0.5);">'
        f'<div style="font-size:0.65rem;font-weight:700;text-transform:uppercase;'
        f'letter-spacing:0.07em;color:rgba(0,0,0,0.6);margin-bottom:4px;">💼 Base Investment</div>'
        f'<div style="font-size:1.5rem;font-weight:900;color:#1a1a1a;line-height:1.1;">₹{total_invested:,.0f}</div>'
        f'</div>'
    )

    return (
        '<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:stretch;margin-bottom:1.2rem;">'
        + card("BUY Rows",        str(buy_cnt))
        + card("SELL Txns",       str(sell_cnt))
        + qty_card
        + base_inv_card
        + card("Virtual P&L",     vpnl_str,  vpnl_c)
        + bkd_card
        + alert_html
        + '</div>'
    )


def _sell_summary_card_html(sell_entries: list, total_booked: float, dark: bool) -> str:
    """One card per symbol showing total realized profit from all SELL transactions."""
    if not sell_entries:
        return ""

    # Group by symbol
    from collections import defaultdict as _dds
    groups: dict = _dds(lambda: {"entries": [], "company": "", "total_pnl": 0.0,
                                   "total_qty": 0.0, "invest": 0.0})
    for h, pa, pp, *_ in sell_entries:
        sym = h["symbol"]
        groups[sym]["entries"].append((h, pa, pp))
        groups[sym]["company"] = groups[sym]["company"] or h.get("company_name") or sym
        groups[sym]["total_pnl"] += pa or 0
        sqty = float(h.get("sell_qty") or h.get("buy_qty") or 0)
        groups[sym]["total_qty"] += sqty
        groups[sym]["invest"]    += float(h.get("buy_price") or 0) * sqty

    pos  = total_booked >= 0
    brd  = "#16a34a" if pos else "#dc2626"
    bg   = ("rgba(20,83,45,0.35)" if dark else "rgba(220,252,231,0.6)") if pos else \
           ("rgba(69,10,10,0.35)"  if dark else "rgba(254,226,226,0.6)")
    txt  = ("#4ade80" if dark else "#15803d") if pos else ("#f87171" if dark else "#b91c1c")
    lbl  = "#94a3b8" if dark else "#64748b"
    row_alt = "rgba(255,255,255,0.04)" if dark else "rgba(0,0,0,0.03)"
    icon = "✅" if pos else "❌"
    label = "Total Realized Profit" if pos else "Total Realized Loss"

    sym_lines = []
    for sym, g in groups.items():
        # actual gain % = (sell_total - buy_cost) / buy_cost × 100
        actual_gain = g["total_pnl"] - g["invest"]
        pct = (actual_gain / g["invest"] * 100) if g["invest"] else 0
        txn_detail = " · ".join(
            (lambda sp, sq, bp: f"₹{sp:,.2f}×{sq:,.0f}=₹{sp*sq:,.2f} (Gain ₹{(sp-bp)*sq:+,.2f})")(
                float(h.get('sell_price') or 0),
                float(h.get('sell_qty') or h.get('buy_qty') or 0),
                float(h.get('buy_price') or 0),
            )
            for h, pa, _pp in g["entries"]
        )
        sym_lines.append(
            f'<div style="margin-bottom:4px;">'
            f'<span style="font-weight:700;color:{brd};">{sym}</span>'
            f' <span style="color:{lbl};font-size:0.78rem;">{g["company"]}</span>'
            f' &nbsp;·&nbsp; <span style="color:{txt};font-weight:600;">₹{g["total_pnl"]:+,.2f} ({pct:+.1f}%)</span>'
            f' &nbsp;·&nbsp; <span style="font-size:0.76rem;color:{lbl};">{txn_detail}</span>'
            f'</div>'
        )

    total_txns    = sum(len(g["entries"]) for g in groups.values())
    _total_buy    = sum(g["invest"] for g in groups.values())
    pct_total     = ((total_booked - _total_buy) / _total_buy * 100) if _total_buy else 0

    # Build detailed transaction rows for the collapsible section
    th_style = (f'style="padding:5px 8px;text-align:left;font-size:0.72rem;font-weight:700;'
                f'color:{lbl};text-transform:uppercase;letter-spacing:0.05em;'
                f'border-bottom:1px solid {brd}40;white-space:nowrap;"')
    detail_rows = []
    for i, (h, pa, pp, *_) in enumerate(sell_entries):
        sym      = h["symbol"]
        sell_dt  = h.get("sell_date") or h.get("buy_date") or "—"
        buy_px   = float(h.get("buy_price") or 0)
        sell_px  = float(h.get("sell_price") or 0)
        sqty     = float(h.get("sell_qty") or h.get("buy_qty") or 0)
        ppu      = sell_px - buy_px
        gain_amt = round(ppu * sqty, 2)                              # actual gain = (sell-buy)×qty
        gain_clr = ("#4ade80" if dark else "#16a34a") if gain_amt >= 0 else ("#f87171" if dark else "#dc2626")
        ppu_clr  = ("#4ade80" if dark else "#16a34a") if ppu >= 0 else ("#f87171" if dark else "#dc2626")
        pct_str  = f"{pp:+.2f}%" if pp is not None else "—"
        row_bg   = row_alt if i % 2 == 0 else "transparent"
        td       = (f'style="padding:5px 8px;font-size:0.76rem;border-bottom:1px solid '
                    f'{brd}20;background:{row_bg};white-space:nowrap;"')
        detail_rows.append(
            f'<tr>'
            f'<td {td}><b>{sym}</b></td>'
            f'<td {td}>{sell_dt}</td>'
            f'<td {td}>₹{buy_px:,.2f}</td>'
            f'<td {td}>₹{sell_px:,.2f}</td>'
            f'<td {td}><span style="color:{ppu_clr};font-weight:600;">₹{ppu:+,.2f}</span></td>'
            f'<td {td}>{sqty:,.0f}</td>'
            f'<td {td}><span style="font-weight:700;">₹{pa:,.2f}</span></td>'
            f'<td {td}><span style="color:{gain_clr};">₹{gain_amt:+,.2f}</span></td>'
            f'<td {td}><span style="color:{gain_clr};">{pct_str}</span></td>'
            f'</tr>'
        )

    details_html = (
        f'<details style="margin-top:0.75rem;padding-top:0.65rem;border-top:1px solid {brd}40;">'
        f'<summary style="cursor:pointer;font-size:0.78rem;font-weight:600;color:{lbl};'
        f'list-style:none;user-select:none;padding:2px 0;">'
        f'📋 View all {total_txns} transaction detail{"s" if total_txns != 1 else ""}'
        f'</summary>'
        f'<div style="margin-top:0.65rem;overflow-x:auto;">'
        f'<table style="width:100%;border-collapse:collapse;min-width:520px;">'
        f'<thead><tr>'
        f'<th {th_style}>Symbol</th>'
        f'<th {th_style}>Sell Date</th>'
        f'<th {th_style}>Buy Price</th>'
        f'<th {th_style}>Sell Price</th>'
        f'<th {th_style}>Profit/Unit</th>'
        f'<th {th_style}>Qty</th>'
        f'<th {th_style}>Booked (₹)</th>'
        f'<th {th_style}>Net Gain (₹)</th>'
        f'<th {th_style}>Gain %</th>'
        f'</tr></thead>'
        f'<tbody>' + "".join(detail_rows) + '</tbody>'
        '</table>'
        '</div>'
        '</details>'
    )

    return (
        f'<div style="background:{bg};border:1.5px solid {brd};border-radius:12px;'
        f'padding:1rem 1.2rem;margin-bottom:0.6rem;">'
        f'<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:1rem;">'
        f'<div>'
        f'<div style="font-size:0.75rem;font-weight:700;color:{lbl};text-transform:uppercase;'
        f'letter-spacing:0.06em;margin-bottom:4px;">{icon} {label}</div>'
        f'<div style="font-size:0.8rem;color:{lbl};">'
        f'{total_txns} SELL transaction{"s" if total_txns != 1 else ""} · {len(groups)} symbol{"s" if len(groups) != 1 else ""}'
        f'</div>'
        f'</div>'
        f'<div style="text-align:right;">'
        f'<div style="font-size:1.6rem;font-weight:900;color:{txt};">₹{total_booked:+,.2f}</div>'
        f'<div style="font-size:0.76rem;color:{lbl};">{pct_total:+.2f}% on cost</div>'
        f'</div>'
        f'</div>'
        f'<div style="margin-top:0.75rem;padding-top:0.65rem;border-top:1px solid {brd}40;'
        f'font-size:0.78rem;line-height:1.6;">'
        + "".join(sym_lines)
        + details_html
        + '</div></div>'
    )


def _holding_card_html(h: dict, pnl_amt, pnl_pct, days: int,
                        is_open: bool, eff_price, dark: bool) -> str:
    t_type  = h.get("transaction_type", "BUY")
    is_sell = (t_type == "SELL")

    positive = (pnl_amt is not None and pnl_amt >= 0)
    above    = (pnl_pct is not None and pnl_pct > _THRESHOLD and not is_sell)

    if is_sell:
        brd = "#16a34a" if positive else "#dc2626"
        bg  = ("rgba(20,83,45,0.35)"  if dark else "rgba(220,252,231,0.6)") if positive else \
              ("rgba(69,10,10,0.35)"  if dark else "rgba(254,226,226,0.6)")
        txt = ("#4ade80" if dark else "#15803d") if positive else ("#f87171" if dark else "#b91c1c")
    elif above:
        brd = "#dc2626"
        bg  = "rgba(69,10,10,0.35)"  if dark else "rgba(254,226,226,0.6)"
        txt = "#f87171"              if dark else "#b91c1c"
    elif pnl_amt is not None and pnl_amt < 0:
        brd = "#dc2626"
        bg  = "rgba(69,10,10,0.35)"  if dark else "rgba(254,226,226,0.6)"
        txt = "#f87171"              if dark else "#b91c1c"
    else:
        brd = "#16a34a"
        bg  = "rgba(20,83,45,0.35)"  if dark else "rgba(220,252,231,0.6)"
        txt = "#4ade80"              if dark else "#15803d"

    lbl = "#94a3b8" if dark else "#64748b"

    if is_sell:
        signal = "✅ Realized Profit" if positive else "❌ Realized Loss"
    else:
        signal = "🔴 Book Profit" if above else ("🟢 Averaging Zone" if pnl_amt is not None else "⏳ Awaiting Price")

    if pnl_amt is not None:
        pnl_str = f"{pnl_amt:+,.2f} ({pnl_pct:+.2f}%)"
    else:
        pnl_str = "Live price needed"

    price_str = f"₹{eff_price:,.2f}" if eff_price else "—"
    sym  = h["symbol"]
    name = h["company_name"] or sym

    if is_sell:
        sell_qty   = float(h.get("sell_qty") or h.get("buy_qty") or 0)
        detail_line = (
            f"Sold: ₹{h['sell_price']:,.2f} × {sell_qty:,.0f}"
            f" &nbsp;·&nbsp; Bought @ ₹{h['buy_price']:,.2f}"
            f" &nbsp;·&nbsp; {h['sell_date']} &nbsp;·&nbsp; {days}d"
        )
        badge = "SELL"
    else:
        remaining = float(h.get("remaining_qty") or h.get("buy_qty") or 0)
        invested  = h["buy_price"] * h["buy_qty"]
        is_grouped = h.get("_grouped", False)
        entry_count = h.get("_entry_count", 1)
        price_label = f"Avg ({entry_count} lots):" if is_grouped else "Bought:"
        date_label  = "Since" if is_grouped else ""
        detail_line = (
            f"{price_label} ₹{h['buy_price']:,.2f} × {h['buy_qty']:,.0f} = ₹{invested:,.2f}"
            f" &nbsp;·&nbsp; {date_label} {h['buy_date']} &nbsp;·&nbsp; {days}d"
            f" &nbsp;·&nbsp; Remaining: {remaining:,.4g}"
        )
        badge = "BUY"

    status = "Realized" if is_sell else ("Open" if is_open else "Closed")

    return f"""
<div style="background:{bg};border:1.5px solid {brd};border-radius:10px;
            padding:0.85rem 1.1rem;margin-bottom:0.6rem;">
  <div style="display:flex;justify-content:space-between;align-items:flex-start;">
    <div>
      <div style="display:flex;align-items:center;gap:0.4rem;">
        <span style="font-size:1.3rem;font-weight:800;color:{brd};">{sym}</span>
        <span style="font-size:0.65rem;font-weight:700;padding:1px 6px;border-radius:4px;
                     background:{brd}22;color:{brd};border:1px solid {brd};">{badge}</span>
      </div>
      <div style="font-size:0.82rem;color:{lbl};">{name}</div>
      <div style="font-size:0.78rem;color:{lbl};margin-top:2px;">{detail_line}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.1rem;font-weight:800;color:{txt};">₹{pnl_str}</div>
      <div style="font-size:0.82rem;color:{lbl};">{signal} &nbsp;·&nbsp; {status} @ {price_str}</div>
    </div>
  </div>
  <div style="display:flex;gap:0.5rem;margin-top:0.7rem;padding-top:0.6rem;border-top:1px solid {brd}40;">
    <a href="https://www.tradingview.com/chart/?symbol=NSE:{sym}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      📈 TradingView
    </a>
    <a href="https://www.nseindia.in/get-quotes/equity?symbol={sym}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      🏛️ NSE
    </a>
  </div>
</div>"""


def render_my_holdings():
    st.markdown("## 💼 My Holdings")
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Track your portfolio across Equity, Gold &amp; Silver, ETF, REITs &amp; InvITs. "
        "Data saved to your account — persists across sessions.</p>",
        unsafe_allow_html=True,
    )
    tabs = st.tabs([label for _, label in _ASSET_TABS])
    for (atype, _), tab in zip(_ASSET_TABS, tabs):
        with tab:
            _render_holdings_tab(atype)


# Broker-specific portfolio definitions: section_key → (title, asset_prefix, emoji)
_BROKER_HOLDINGS_DEFS: dict = {
    "firstok_holdings":   ("Firstok Holdings",   "firstok",   "🟢"),
    "definedge_holdings": ("Definedge Holdings", "definedge", "📊"),
    "dhan_holdings":      ("Dhan Holdings",       "dhan",      "💫"),
    "zerodha_holdings":   ("Zerodha Holdings",    "zerodha",   "🟡"),
}


def render_broker_holdings(section_key: str) -> None:
    """Generic broker-portfolio renderer — same logic as My Holdings but
    each broker uses its own prefixed asset_type namespace in the DB."""
    title, prefix, emoji = _BROKER_HOLDINGS_DEFS[section_key]
    st.markdown(f"## 💼 {emoji} {title}")
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        f"Track your {title} portfolio across Equity, Gold &amp; Silver, "
        "ETF, REITs &amp; InvITs. Data saved to your account — persists across sessions.</p>",
        unsafe_allow_html=True,
    )
    _broker_tabs = [
        (f"{prefix}_equity",       "📈 Equity"),
        (f"{prefix}_gold_silver",  "🥇 Gold & Silver"),
        (f"{prefix}_etf",          "🏦 ETFs"),
        (f"{prefix}_reits_invits", "🏢 REITs & InvITs"),
    ]
    tabs = st.tabs([label for _, label in _broker_tabs])
    for (atype, _), tab in zip(_broker_tabs, tabs):
        with tab:
            _render_holdings_tab(atype)



# Default PEDs seeded on first visit — order matters (shown left to right)
_PKJ_DEFAULTS_LIST = [
    ("pkj_sbi_nifty50",   "SBI NIFTY50 PKP"),
    ("pkj_nippon_itbees", "NIPPON ITBEES PKP"),
]

# Pre-populate symbol / company name for known PKJ tickers
_PKJ_DEFAULTS = {
    "pkj_sbi_nifty50":   ("SBINIFTY50",  "SBI - ETF Nifty 50"),
    "pkj_nippon_itbees": ("ITBEES",      "Nippon India ETF Nifty IT BeES"),
}


def _pkj_get_peds(user_phone: str):
    """Return ordered list of (slug, label) for all saved PEDs."""
    rows = db.get_holdings(user_phone, "pkj_meta")
    # symbol stores label (uppercased by DB), company_name stores slug (lowercase)
    slug_to_label = {r["company_name"]: r["symbol"] for r in rows}
    result = []
    # Defaults first — always use the hardcoded label so renames take effect
    # for existing users without a DB migration
    defaults_map = dict(_PKJ_DEFAULTS_LIST)
    for slug, label in _PKJ_DEFAULTS_LIST:
        if slug in slug_to_label:
            result.append((slug, label))  # hardcoded label wins over DB-stored
    # Custom user-created PEDs after defaults
    default_slugs = set(defaults_map)
    for slug, label in slug_to_label.items():
        if slug not in default_slugs:
            result.append((slug, label))
    return result


def _pkj_seed_defaults(user_phone: str) -> None:
    for slug, label in _PKJ_DEFAULTS_LIST:
        db.add_holding(user_phone, "pkj_meta", {
            "symbol":   label,
            "company_name": slug,
            "buy_price": 0,
            "buy_qty":   0,
            "buy_date":  "2000-01-01",
        })


def _pkj_add_ped(user_phone: str, raw_label: str) -> str:
    """Save a new PED and return its slug."""
    import re as _re
    slug = "pkj_" + _re.sub(r"[^a-z0-9]+", "_", raw_label.lower()).strip("_")
    db.add_holding(user_phone, "pkj_meta", {
        "symbol":       raw_label,
        "company_name": slug,
        "buy_price": 0,
        "buy_qty":   0,
        "buy_date":  date.today().isoformat(),
    })
    return slug


def render_paiso_ka_jungle():
    user_phone = st.session_state.user["phone_number"]

    st.markdown("## 🌳 Paiso Ka Jungle")
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Track your SIP &amp; lump-sum investments in index ETFs. "
        "Data saved to your account — persists across sessions.</p>",
        unsafe_allow_html=True,
    )

    # Load (or seed) PED list
    peds = _pkj_get_peds(user_phone)
    if not peds:
        _pkj_seed_defaults(user_phone)
        st.rerun()

    # ── "+ New PED" toggle button ─────────────────────────────────────────────
    _open_key = "pkj_add_ped_open"
    col_sp, col_btn = st.columns([9, 1])
    with col_btn:
        btn_label = "✖ Close" if st.session_state.get(_open_key) else "➕ New PED"
        if st.button(btn_label, key="pkj_new_ped_btn", use_container_width=True):
            st.session_state[_open_key] = not st.session_state.get(_open_key, False)
            st.rerun()

    if st.session_state.get(_open_key):
        with st.form("pkj_new_ped_form", clear_on_submit=True):
            st.markdown("**Create a new PED**")
            new_name = st.text_input("PED Name", placeholder="e.g. HDFC Nifty 100 PED")
            c1, c2 = st.columns(2)
            with c1:
                submitted = st.form_submit_button("✅ Create PED", use_container_width=True)
            with c2:
                cancelled = st.form_submit_button("✖ Cancel", use_container_width=True)
            if submitted:
                if new_name.strip():
                    # Guard against duplicates
                    existing_slugs = {s for s, _ in peds}
                    import re as _re
                    new_slug = "pkj_" + _re.sub(r"[^a-z0-9]+", "_", new_name.strip().lower()).strip("_")
                    if new_slug in existing_slugs:
                        st.warning("A PED with that name already exists.")
                    else:
                        _pkj_add_ped(user_phone, new_name.strip())
                        st.session_state[_open_key] = False
                        st.rerun()
                else:
                    st.warning("Please enter a PED name.")
            if cancelled:
                st.session_state[_open_key] = False
                st.rerun()

    # Pre-populate known ticker defaults into session state
    for slug, (sym, name) in _PKJ_DEFAULTS.items():
        _k = f"hf_{slug}_"
        st.session_state[f"{_k}sym"] = sym
        if not st.session_state.get(f"{_k}name"):
            st.session_state[f"{_k}name"] = name

    # ── Render one tab per PED ─────────────────────────────────────────────────
    tab_labels = [label for _, label in peds]
    tab_slugs  = [slug  for slug, _ in peds]
    tabs = st.tabs(tab_labels)
    for slug, tab in zip(tab_slugs, tabs):
        with tab:
            _render_holdings_tab(slug)


MIN_SELL_PROFIT = 1000.0   # Sell stays disabled until Virtual P&L reaches this (₹)


def _sell_gate(pnl) -> tuple[bool, str]:
    """(enabled, tooltip) for a Sell button given the position's Virtual P&L."""
    if pnl is None:
        return False, f"Sell unlocks at ₹{MIN_SELL_PROFIT:,.0f} profit — refresh prices first."
    if pnl >= MIN_SELL_PROFIT:
        return True, "Sell"
    return False, (f"Sell unlocks at ₹{MIN_SELL_PROFIT:,.0f} profit "
                   f"(current Virtual P&L: ₹{pnl:+,.2f}).")


def _symbol_virtual_pnl(holdings: list, live_prices: dict, sym: str):
    """Virtual P&L for a symbol: live price x net qty - total buy cost (as in Open Positions)."""
    buys = [h for h in holdings if h["symbol"] == sym and h.get("transaction_type", "BUY") == "BUY"]
    sold = sum(float(h.get("sell_qty") or h.get("buy_qty") or 0)
               for h in holdings if h["symbol"] == sym and h.get("transaction_type", "BUY") == "SELL")
    base = sum(float(h["buy_price"]) * float(h.get("buy_qty") or 0) for h in buys)
    net  = sum(float(h.get("buy_qty") or 0) for h in buys) - sold
    live = live_prices.get(sym)
    if not live or net <= 0.0001:
        return None
    return live * net - base


def _render_holdings_tab(asset_type: str, after_open_positions_fn=None, wrap_transactions=False) -> None:
    dark        = st.session_state.get("dark_mode", False)
    user_phone  = st.session_state.user["phone_number"]
    live_prices = st.session_state.get("holdings_live_prices", {})
    edit_id     = st.session_state.get("holdings_edit_id")

    # Info box for REITs & InvITs tab — list supported NSE symbols
    if asset_type == "reits_invits" or asset_type.endswith("_reits_invits"):
        _known_syms = ", ".join(sorted(_REIT_INVIT_NAMES.keys()))
        st.info(
            f"**NSE Symbols supported for auto company-name fill:** {_known_syms}  \n"
            "For any other REIT/InvIT enter the NSE symbol exactly as listed on "
            "[NSE India](https://www.nseindia.in) and type the company name manually."
        )

    holdings = db.get_holdings(user_phone, asset_type)

    # ── Auto-fetch live prices (runs on every render, 5-min TTL) ─────────────
    _open_buy_pre = [
        h for h in holdings
        if h.get("transaction_type", "BUY") == "BUY"
        and (h.get("remaining_qty") or 0) > 0.0001
        and not h.get("sell_date")
    ]
    _open_syms = list({h["symbol"] for h in _open_buy_pre})
    if _open_syms:
        _fkey  = f"holdings_prices_at_{asset_type}"
        _last  = st.session_state.get(_fkey)
        _miss  = any(s not in live_prices for s in _open_syms)
        _stale = (_last is None or
                  (datetime.now(IST) - _last).total_seconds() > 900)
        if _miss or _stale:
            with st.spinner("📡 Fetching live NSE prices for open positions…"):
                _fresh = _fetch_nse_live_prices_bulk(_open_syms)
            _new = dict(live_prices)
            _new.update({s: v["price"] for s, v in _fresh.items() if v.get("price")})
            st.session_state["holdings_live_prices"] = _new
            st.session_state[_fkey] = datetime.now(IST)
            live_prices = _new
            _still_missing = [s for s in _open_syms if s not in live_prices]
            if _still_missing:
                _reit_miss = [s for s in _still_missing if s in _REIT_INVIT_NAMES]
                _other_miss = [s for s in _still_missing if s not in _REIT_INVIT_NAMES]
                if _reit_miss:
                    st.warning(
                        f"⚠️ Live price unavailable for REIT/InvIT: {', '.join(_reit_miss)}. "
                        "NSE may be closed or the symbol is not in the supported list. "
                        "Try **Refresh Now** during market hours (9:15 AM – 3:30 PM IST)."
                    )
                if _other_miss:
                    st.warning(
                        f"⚠️ Could not fetch live price for: {', '.join(_other_miss)}. "
                        "NSE may be unavailable — try Refresh Now in a moment."
                    )

    # NOTE: no timed page reload here — the page must never refresh on its own;
    # prices update only on user actions (Refresh Now / next interaction when stale).

    # ── Summary bar + Portfolio card ──────────────────────────────────────────
    if holdings:
        buy_rows  = [h for h in holdings if h.get("transaction_type", "BUY") == "BUY"]
        sell_rows = [h for h in holdings if h.get("transaction_type", "BUY") == "SELL"]
        open_buy  = _open_buy_pre   # already computed above

        # ── Per-symbol net qty from SELL transaction totals ───────────────────
        # remaining_qty on BUY lots is only updated for the specific lot used as
        # sell source; when sell qty > lot remaining (independent rows), other lots
        # are untouched, making remaining_qty totals wrong. Use SELL rows instead.
        _sn_buy: dict = {}   # sym -> (total_cost, total_qty)
        for _h in buy_rows:
            _s = _h["symbol"]
            _c, _q = _sn_buy.get(_s, (0.0, 0.0))
            _sn_buy[_s] = (_c + float(_h["buy_price"]) * float(_h["buy_qty"]),
                           _q + float(_h["buy_qty"]))
        _sn_sold: dict = {}  # sym -> total_sold_qty
        for _h in sell_rows:
            _s = _h["symbol"]
            _sn_sold[_s] = _sn_sold.get(_s, 0.0) + float(_h.get("sell_qty") or _h.get("buy_qty") or 0)
        _sn_net: dict = {}   # sym -> net_qty remaining
        _sn_rc:  dict = {}   # sym -> remaining base cost (avg_price × net_qty)
        for _s, (_bc, _bq) in _sn_buy.items():
            _avg = _bc / _bq if _bq > 0 else 0.0
            _nq  = max(0.0, _bq - _sn_sold.get(_s, 0.0))
            _sn_net[_s] = _nq
            _sn_rc[_s]  = _avg * _nq

        # Compute portfolio numbers for the summary card
        # base_investment = original total buy cost (never changes after sells)
        # _remaining_cost = cost basis of only the shares still held
        base_investment = sum(cost for cost, _qty in _sn_buy.values())
        _remaining_cost = sum(_sn_rc.values())
        _avg_bp_map     = {_s: _c / _q for _s, (_c, _q) in _sn_buy.items() if _q > 0}
        # Booked Profit = full sell proceeds (base investment stays locked at gross, so proceeds = booked profit)
        total_booked_pnl = sum(
            float(h.get("sell_price") or 0)
            * float(h.get("sell_qty") or h.get("buy_qty") or 0)
            for h in sell_rows
        )
        cur_val_open, priced_cnt = 0.0, 0
        for _s, _nq in _sn_net.items():
            _lv = live_prices.get(_s)
            if _lv and _nq > 0:
                cur_val_open += _lv * _nq
                priced_cnt   += 1
        # Unrealized P&L vs gross base investment (gross never changes after sells)
        _unrealized_pnl = cur_val_open - base_investment
        # Virtual P&L = current value of remaining shares vs original total investment
        virt_pnl_total  = cur_val_open - base_investment
        has_prices     = priced_cnt > 0

        # Card styling
        tab_label = dict(_ASSET_TABS).get(asset_type, asset_type.replace("_"," ").title())
        lbl_c = "#94a3b8" if dark else "#64748b"
        if has_prices:
            pos   = virt_pnl_total >= 0
            brd_c = "#16a34a" if pos else "#dc2626"
            bg_c  = ("rgba(20,83,45,0.35)" if pos else "rgba(69,10,10,0.35)") if dark else \
                    ("rgba(220,252,231,0.7)" if pos else "rgba(254,226,226,0.7)")
            txt_c = ("#4ade80" if pos else "#f87171") if dark else ("#15803d" if pos else "#b91c1c")
            pct   = (virt_pnl_total / base_investment * 100) if base_investment else 0
            pnl_str = f"₹{virt_pnl_total:+,.2f} &nbsp; ({pct:+.2f}%)"
            price_note = f"{priced_cnt} of {len(open_buy)} positions priced"
        else:
            brd_c = "#64748b"; bg_c = "rgba(100,116,139,0.1)"
            txt_c = "#64748b"; pnl_str = "—"
            price_note = "Click 📡 Refresh Prices to see virtual P&L"
        cur_str = f"₹{cur_val_open:,.2f}" if has_prices else "—"

        st.markdown(f"""
<div style="background:{bg_c};border:2px solid {brd_c};border-radius:12px;
            padding:1rem 1.5rem;margin-bottom:1rem;
            display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:0.75rem;">
  <div>
    <div style="font-size:0.78rem;font-weight:700;color:{brd_c};text-transform:uppercase;letter-spacing:0.07em;">
      💼 {tab_label} Portfolio
    </div>
    <div style="font-size:0.76rem;color:{lbl_c};margin-top:3px;">
      {len(open_buy)} open &nbsp;·&nbsp; {len(buy_rows)} BUY rows &nbsp;·&nbsp; {len(sell_rows)} SELL txns
    </div>
  </div>
  <div style="text-align:center;">
    <div style="font-size:0.76rem;color:{lbl_c};">Base Investment</div>
    <div style="font-size:1.1rem;font-weight:700;">₹{base_investment:,.2f}</div>
  </div>
  <div style="text-align:center;">
    <div style="font-size:0.76rem;color:{lbl_c};">Current Value</div>
    <div style="font-size:1.1rem;font-weight:700;">{cur_str}</div>
  </div>
  <div style="text-align:right;">
    <div style="font-size:0.76rem;color:{lbl_c};">Virtual P&L &nbsp;·&nbsp; {price_note}</div>
    <div style="font-size:1.6rem;font-weight:900;color:{txt_c};">{pnl_str}</div>
  </div>
</div>""", unsafe_allow_html=True)

        # Metric strip — booked profit + optional orange alert
        # _avg_bp_map and total_booked_pnl already computed above
        total_invested    = base_investment  # gross original investment, never reduced by sells
        virt_cnt    = priced_cnt
        virt_pnl    = virt_pnl_total  # same formula as top card: cur_val_remaining − base_investment

        # Net qty and sold qty — derived from SELL transaction totals, not remaining_qty
        _sold_qty_total = sum(
            float(h.get("sell_qty") or h.get("buy_qty") or 0)
            for h in sell_rows
        )
        _total_buy_qty_all = sum(float(h.get("buy_qty") or 0) for h in buy_rows)
        _net_qty_total     = max(0.0, _total_buy_qty_all - _sold_qty_total)
        # Primary live price (first open symbol with a live quote)
        _primary_price = 0.0
        for _h in open_buy:
            _p = live_prices.get(_h["symbol"])
            if _p:
                _primary_price = _p
                break
        _price_ts = st.session_state.get(f"holdings_prices_at_{asset_type}")

        # Pre-compute: does any open symbol have qty-to-sell > 0?
        _any_qty_to_sell = False
        _pre_seen: set = set()
        for _ph in open_buy:
            _ps = _ph["symbol"]
            if _ps in _pre_seen:
                continue
            _pre_seen.add(_ps)
            _plv = live_prices.get(_ps)
            if not _plv or _plv <= 0:
                continue
            _pbq = sum(float(x.get("buy_qty") or 0) for x in holdings
                       if x["symbol"] == _ps and x.get("transaction_type", "BUY") == "BUY")
            _psq = sum(float(x.get("sell_qty") or x.get("buy_qty") or 0) for x in holdings
                       if x["symbol"] == _ps and x.get("transaction_type", "BUY") == "SELL")
            _pnq = _pbq - _psq
            if _pnq <= 0:
                continue
            _pbi = sum(float(x["buy_price"]) * float(x.get("buy_qty") or 0) for x in holdings
                       if x["symbol"] == _ps and x.get("transaction_type", "BUY") == "BUY")
            _pp  = _plv * _pnq - _pbi
            if _pp > 0 and int(_pp / _plv) > 0:
                _any_qty_to_sell = True
                break

        st.markdown(
            _portfolio_metrics_html(
                len(buy_rows), len(sell_rows),
                total_invested, virt_pnl, virt_cnt, total_booked_pnl,
                _primary_price, _price_ts, _net_qty_total, _sold_qty_total, dark,
                _any_qty_to_sell,
            ),
            unsafe_allow_html=True,
        )

        # Manual force-refresh + last-fetched timestamp
        if _open_syms:
            lc1, lc2 = st.columns([1, 5])
            with lc1:
                if st.button("🔄 Refresh Now", key=f"hlive_{asset_type}",
                             width='stretch'):
                    # Clear both the timestamp AND the cached prices for these symbols
                    # so stale values never persist across a manual refresh
                    st.session_state.pop(f"holdings_prices_at_{asset_type}", None)
                    _cur = dict(st.session_state.get("holdings_live_prices", {}))
                    for _s in _open_syms:
                        _cur.pop(_s, None)
                    st.session_state["holdings_live_prices"] = _cur
                    st.rerun()
            with lc2:
                _last_at = st.session_state.get(f"holdings_prices_at_{asset_type}")
                if _last_at:
                    _ago = int((datetime.now(IST) - _last_at).total_seconds())
                    fetched_syms = [s for s in _open_syms if s in live_prices]
                    st.caption(
                        f"✅ Prices fetched {_ago}s ago — {', '.join(fetched_syms)}. "
                        f"Click Refresh Now for the latest."
                    )
                else:
                    st.caption("Prices will be fetched automatically on next render.")
        st.markdown("---")

    # ── Add / Edit form (branches on BUY vs SELL) ─────────────────────────────
    sell_buy_id = st.session_state.get("holdings_sell_buy_id")

    editing = None
    if edit_id is not None:
        editing = next((h for h in holdings if h["id"] == edit_id), None)

    editing_is_sell = editing is not None and editing.get("transaction_type") == "SELL"

    # ── SELL edit form ────────────────────────────────────────────────────────
    if editing_is_sell:
        _se   = f"hfe_{asset_type}_"
        se_target = f"sell_{editing['id']}"
        old_qty = float(editing["buy_qty"] or 0)

        if st.session_state.get(f"{_se}target") != se_target:
            from datetime import date as _di
            st.session_state[f"{_se}sell_qty"]   = old_qty
            st.session_state[f"{_se}sell_price"] = float(editing.get("sell_price") or 0)
            st.session_state[f"{_se}sell_date"]  = (
                _di.fromisoformat(editing["sell_date"]) if editing.get("sell_date") else _di.today()
            )
            st.session_state[f"{_se}notes"]      = editing.get("notes") or ""
            st.session_state[f"{_se}target"]     = se_target

        _se_sfx = ("sell_qty", "sell_price", "sell_date", "notes", "target")

        with st.expander(f"✏️ Edit SELL — {editing['symbol']}", expanded=True):
            st.info(
                f"Original BUY · ₹{editing['buy_price']:,.2f} × {editing['buy_qty']:,.4g}"
                f"  |  Buy Date: {editing['buy_date']}"
            )
            ef1, ef2 = st.columns([1, 1])
            with ef1:
                st.number_input(
                    "Sell Qty *",
                    key=f"{_se}sell_qty",
                    min_value=0.0, format="%.4f",
                )
                st.number_input(
                    "Sell Price (₹) *", key=f"{_se}sell_price",
                    min_value=0.0, format="%.4f",
                )
            with ef2:
                st.date_input(
                    "Sell Date *", key=f"{_se}sell_date", max_value=date.today(),
                )
                st.text_area("Notes", key=f"{_se}notes", height=68)

            se1, se2 = st.columns([1, 1])
            with se1:
                if st.button("💾 Save SELL", type="primary", width='stretch',
                             key=f"{_se}save"):
                    new_qty   = float(st.session_state.get(f"{_se}sell_qty",   0))
                    new_price = float(st.session_state.get(f"{_se}sell_price", 0))
                    if new_qty <= 0:
                        st.error("Sell qty must be greater than zero.")
                    elif new_price <= 0:
                        st.error("Sell price must be greater than zero.")
                    else:
                        ok, msg = db.update_sell_transaction(
                            editing["id"], user_phone,
                            {
                                "sell_qty":   new_qty,
                                "sell_price": new_price,
                                "sell_date":  str(st.session_state.get(f"{_se}sell_date", date.today())),
                                "notes":      st.session_state.get(f"{_se}notes", ""),
                            },
                        )
                        if ok:
                            st.success("✅ SELL updated.")
                            for _sfx in _se_sfx:
                                st.session_state.pop(f"{_se}{_sfx}", None)
                            st.session_state["holdings_edit_id"] = None
                            st.rerun()
                        else:
                            st.error(f"Error: {msg}")
            with se2:
                if st.button("✖ Cancel", width='stretch', key=f"{_se}cancel"):
                    for _sfx in _se_sfx:
                        st.session_state.pop(f"{_se}{_sfx}", None)
                    st.session_state["holdings_edit_id"] = None
                    st.rerun()

    else:
        # ── BUY add / edit form ───────────────────────────────────────────────
        _k      = f"hf_{asset_type}_"
        _buy_sfx = ("sym", "name", "buy_date", "buy_price", "buy_qty", "notes", "lookup", "target")

        target = editing["id"] if editing else "new"

        if st.session_state.get(f"{_k}target") != target:
            from datetime import date as _di
            st.session_state[f"{_k}sym"]       = editing["symbol"]                      if editing else ""
            st.session_state[f"{_k}name"]      = (editing.get("company_name") or "")    if editing else ""
            st.session_state[f"{_k}buy_date"]  = _di.fromisoformat(editing["buy_date"]) if editing else _di.today()
            st.session_state[f"{_k}buy_price"] = float(editing["buy_price"])            if editing else 0.0
            st.session_state[f"{_k}buy_qty"]   = float(editing["buy_qty"])              if editing else 0.0
            st.session_state[f"{_k}notes"]     = (editing.get("notes") or "")           if editing else ""
            st.session_state[f"{_k}target"]    = target
            st.session_state[f"{_k}lookup"]    = ""

        pending_sym = st.session_state.get(f"{_k}lookup", "")
        if pending_sym:
            st.session_state[f"{_k}lookup"] = ""
            cached = st.session_state.get(f"_yf_name_{pending_sym}")
            if cached is not None:
                if cached:
                    st.session_state[f"{_k}name"] = cached
            else:
                with st.spinner(f"🔍 Looking up company name for {pending_sym}…"):
                    _name = ""
                    # 1. Static map — covers REITs, InvITs and other instruments
                    #    not reachable via NSE equity or yfinance APIs
                    _name = _REIT_INVIT_NAMES.get(pending_sym.upper(), "")
                    # 2. Try NSE via nsepython (most accurate for equity stocks)
                    if not _name:
                        try:
                            import logging as _lg; _lg.disable(_lg.WARNING)
                            from nsepython import nse_eq as _nse_eq
                            _lg.disable(_lg.NOTSET)
                            _nse_data = _nse_eq(pending_sym.upper())
                            _name = (_nse_data.get("info", {}).get("companyName")
                                     or _nse_data.get("metadata", {}).get("companyName") or "")
                        except Exception:
                            pass
                    # 3. Fall back to yfinance — try NSE:{sym}, then {sym}.NS
                    if not _name:
                        try:
                            import yfinance as _yf
                            for _ticker in (f"NSE:{pending_sym}", f"{pending_sym}.NS"):
                                _info = _yf.Ticker(_ticker).info or {}
                                _name = _info.get("longName") or _info.get("shortName") or ""
                                if _name:
                                    break
                        except Exception:
                            pass
                    st.session_state[f"_yf_name_{pending_sym}"] = _name
                    if _name:
                        st.session_state[f"{_k}name"] = _name

        def _on_sym_change():
            sym_val = st.session_state.get(f"{_k}sym", "").strip().upper()
            if sym_val:
                st.session_state[f"{_k}lookup"] = sym_val

        buy_form_title = f"✏️ Edit BUY — {editing['symbol']}" if editing else "➕ Add New BUY"
        # Keep the form expanded whenever the user has started typing (sym has a value),
        # so company-name lookup reruns don't collapse it unexpectedly.
        # Collapse when a Sell form is active — only the Sell section should be visible then.
        _buy_form_open = (sell_buy_id is None and
                          (editing is not None
                           or not holdings
                           or bool(st.session_state.get(f"{_k}sym", "").strip())))
        with st.expander(buy_form_title, expanded=_buy_form_open):
            st.caption(
                "💾 Your data is permanently saved to your account — it stays until you delete it. "
                "Click **Save BUY** when ready."
            )
            fc1, fc2 = st.columns([1, 1])
            with fc1:
                st.text_input("Symbol *", key=f"{_k}sym", placeholder="e.g. RELIANCE",
                              on_change=_on_sym_change,
                              help="Tab out — company name is fetched automatically")
                st.text_input("Company Name", key=f"{_k}name",
                              placeholder="Auto-filled when symbol is entered · editable")
                st.date_input("Buy Date *", key=f"{_k}buy_date", max_value=date.today())
            with fc2:
                st.number_input("Buy Price (₹) *", key=f"{_k}buy_price",
                                min_value=0.0, format="%.4f")
                st.number_input("Buy Qty *", key=f"{_k}buy_qty",
                                min_value=0.0, format="%.4f")
                st.text_area("Notes", key=f"{_k}notes", height=68)

            sc1, sc2 = st.columns([1, 1])
            with sc1:
                if st.button("💾 Save BUY", type="primary", width='stretch',
                             key=f"{_k}save_btn"):
                    sym_val   = st.session_state.get(f"{_k}sym", "").strip().upper()
                    buy_price = float(st.session_state.get(f"{_k}buy_price", 0))
                    buy_qty   = float(st.session_state.get(f"{_k}buy_qty",   0))
                    if not sym_val:
                        st.error("Symbol is required.")
                    elif buy_price <= 0 or buy_qty <= 0:
                        st.error("Buy Price and Buy Qty must be greater than zero.")
                    else:
                        payload = {
                            "symbol":       sym_val,
                            "company_name": st.session_state.get(f"{_k}name", "").strip(),
                            "buy_date":     str(st.session_state.get(f"{_k}buy_date", date.today())),
                            "buy_price":    buy_price,
                            "buy_qty":      buy_qty,
                            "notes":        st.session_state.get(f"{_k}notes", ""),
                        }
                        if editing:
                            db.update_holding(editing["id"], user_phone, payload)
                            st.success(f"✅ Updated {sym_val}")
                        else:
                            db.add_holding(user_phone, asset_type, payload)
                            st.success(f"✅ Added {sym_val}")
                        for _sfx in _buy_sfx:
                            st.session_state.pop(f"{_k}{_sfx}", None)
                        st.session_state["holdings_edit_id"] = None
                        st.rerun()
            with sc2:
                if st.button("✖ Cancel", width='stretch', key=f"{_k}cancel_btn"):
                    for _sfx in _buy_sfx:
                        st.session_state.pop(f"{_k}{_sfx}", None)
                    st.session_state["holdings_edit_id"] = None
                    st.rerun()

    # ── Sell Transaction form ─────────────────────────────────────────────────
    if sell_buy_id is not None:
        sell_src = next((h for h in holdings if h["id"] == sell_buy_id), None)
        if sell_src:
            _sk   = f"hfs_{asset_type}_"
            # Compute symbol-level net qty (independent of any specific lot)
            _sf_sym   = sell_src["symbol"]
            _sf_buys  = [h for h in holdings if h["symbol"] == _sf_sym
                         and h.get("transaction_type", "BUY") == "BUY"]
            _sf_buy_qty   = sum(float(h.get("buy_qty") or 0) for h in _sf_buys)
            _sf_buy_cost  = sum(float(h["buy_price"]) * float(h.get("buy_qty") or 0) for h in _sf_buys)
            _sf_sold_qty  = sum(float(h.get("sell_qty") or h.get("buy_qty") or 0)
                                for h in holdings if h["symbol"] == _sf_sym
                                and h.get("transaction_type", "BUY") == "SELL")
            _sf_net_qty   = max(0.0, _sf_buy_qty - _sf_sold_qty)
            _sf_avg_bp    = _sf_buy_cost / _sf_buy_qty if _sf_buy_qty > 0 else 0.0

            st.markdown(f"### 📤 Record Sell — **{_sf_sym}**")
            st.caption(
                f"Net position: **{_sf_net_qty:,.4g} units** · "
                f"Avg buy price: ₹{_sf_avg_bp:,.2f}"
            )
            sf1, sf2 = st.columns([1, 1])
            with sf1:
                st.number_input(
                    "Sell Qty *",
                    key=f"{_sk}sell_qty", min_value=0.0,
                    format="%.4f",
                )
                st.number_input(
                    "Sell Price (₹) *", key=f"{_sk}sell_price",
                    min_value=0.0, format="%.4f",
                )
            with sf2:
                st.date_input("Sell Date *", key=f"{_sk}sell_date",
                                        max_value=date.today())
                st.text_area("Notes", key=f"{_sk}notes", height=68)

            ss1, ss2 = st.columns([1, 1])
            with ss1:
                if st.button("💾 Confirm Sell", type="primary",
                             width='stretch', key=f"{_sk}confirm"):
                    sell_qty_v = float(st.session_state.get(f"{_sk}sell_qty", 0))
                    sell_px_v  = float(st.session_state.get(f"{_sk}sell_price", 0))
                    if sell_qty_v <= 0:
                        st.error("Sell qty must be greater than zero.")
                    elif sell_px_v <= 0:
                        st.error("Sell price must be greater than zero.")
                    else:
                        ok, msg, _ = db.add_sell_transaction(
                            user_phone, sell_buy_id,
                            {
                                "sell_qty":   sell_qty_v,
                                "sell_price": sell_px_v,
                                "sell_date":  str(st.session_state.get(f"{_sk}sell_date", date.today())),
                                "notes":      st.session_state.get(f"{_sk}notes", ""),
                            }
                        )
                        if ok:
                            st.success(f"✅ Sell of {sell_qty_v:,.4g} {sell_src['symbol']} recorded.")
                            for _sfx in ("sell_qty","sell_price","sell_date","notes"):
                                st.session_state.pop(f"{_sk}{_sfx}", None)
                            st.session_state["holdings_sell_buy_id"] = None
                            st.rerun()
                        else:
                            st.error(f"Error: {msg}")
            with ss2:
                if st.button("✖ Cancel Sell", width='stretch', key=f"{_sk}cancel"):
                    for _sfx in ("sell_qty","sell_price","sell_date","notes"):
                        st.session_state.pop(f"{_sk}{_sfx}", None)
                    st.session_state["holdings_sell_buy_id"] = None
                    st.rerun()

            st.markdown("---")

    # ── No data yet ───────────────────────────────────────────────────────────
    if not holdings:
        st.info("No holdings added yet. Use the form above to add your first BUY entry.")
        return

    # ── Open Positions — one card per symbol ─────────────────────────────────
    open_buy_rows = [h for h in holdings
                     if h.get("transaction_type", "BUY") == "BUY"
                     and (h.get("remaining_qty") or 0) > 0.0001
                     and not h.get("sell_date")]

    _active_syms_op: set = set()   # symbols that still have net qty > 0
    _net_qty_by_sym: dict = {}     # symbol -> net qty (bought - sold), same figure as Open Positions

    if open_buy_rows:
        _op_exp = st.expander("📂 Open Positions", expanded=True)
        _op_exp.__enter__()

        # Group by symbol
        from collections import defaultdict as _ddop
        _op_groups: dict = _ddop(list)
        for _h in open_buy_rows:
            _op_groups[_h["symbol"]].append(_h)

        _g = "#dcfce7"; _r = "#fee2e2"; _gc = "#15803d"; _rc = "#b91c1c"
        if dark:
            _g = "rgba(20,83,45,0.4)"; _r = "rgba(69,10,10,0.4)"
            _gc = "#4ade80";           _rc = "#f87171"

        for _sym, _lots in _op_groups.items():
            # Aggregate using ALL holdings for this symbol (matches table columns)
            _lots_sorted  = sorted(_lots, key=lambda x: x.get("buy_date", ""))
            _fifo_id      = _lots_sorted[0]["id"]   # oldest lot used as sell source (FIFO)
            _company      = next((x.get("company_name") for x in _lots_sorted if x.get("company_name")), _sym)

            # Pull per-symbol stats from all holdings (BUY + SELL)
            _all_buys_sym = [h for h in holdings if h["symbol"] == _sym and h.get("transaction_type","BUY") == "BUY"]
            _all_sell_qty = sum(float(h.get("sell_qty") or h.get("buy_qty") or 0)
                                for h in holdings if h["symbol"] == _sym and h.get("transaction_type","BUY") == "SELL")
            _base_inv_sym  = sum(float(h["buy_price"]) * float(h.get("buy_qty") or 0) for h in _all_buys_sym)
            _total_buy_qty = sum(float(h.get("buy_qty") or 0) for h in _all_buys_sym)
            _net_qty_sym   = _total_buy_qty - _all_sell_qty
            if _net_qty_sym <= 0.0001:
                continue   # fully sold — hide from Open Positions
            _active_syms_op.add(_sym)
            _net_qty_by_sym[_sym] = _net_qty_sym
            _avg_bp        = (_base_inv_sym / _total_buy_qty) if _total_buy_qty > 0 else 0.0
            _rem_cost_sym  = _avg_bp * _net_qty_sym   # cost basis of remaining shares only
            _total_rem     = sum(float(x.get("remaining_qty") or x.get("buy_qty") or 0) for x in _lots_sorted)
            _live          = live_prices.get(_sym)

            _pnl_op = 0.0
            if _live and _net_qty_sym > 0:
                _cur_val_op = _live * _net_qty_sym
                _pnl_op     = _cur_val_op - _base_inv_sym   # current remaining value vs original total buy cost
                _pnl_pct_op = (_pnl_op / _base_inv_sym * 100) if _base_inv_sym else 0
                bg_col = _g if _pnl_op >= 0 else _r
                fc_col = _gc if _pnl_op >= 0 else _rc
                pnl_label     = f"₹{_pnl_op:+,.2f} ({_pnl_pct_op:+.2f}%)"
                cur_price_str = f"₹{_live:,.2f}"
            else:
                bg_col = "rgba(100,116,139,0.1)"; fc_col = "#64748b"
                pnl_label = "⏳ Refresh for P&L"
                cur_price_str = "—"

            lot_note = f"{len(_lots_sorted)} lot{'s' if len(_lots_sorted) > 1 else ''}"

            # Qty to sell = int(virtual_P&L / current_price)
            # Matches the top-card "Qty to SELL" formula: sell shares worth the profit,
            # keeping the base investment still in the market.
            _sell_qty_needed = 0
            if _live and _live > 0 and _net_qty_sym > 0 and _pnl_op > 0:
                _sell_qty_needed = max(0, int(_pnl_op / _live))
                _remaining_after = max(0, _net_qty_sym - _sell_qty_needed)
                if _sell_qty_needed >= _net_qty_sym:
                    _sell_qty_label = f"Sell All ({int(_net_qty_sym)})"
                    _free_label     = "Full profit locked"
                else:
                    _sell_qty_label = f"{_sell_qty_needed}"
                    _free_label     = f"({int(_remaining_after)} remain after)"
                _sell_qty_color = "#7c3aed"
            elif _live and _live > 0 and _net_qty_sym > 0:
                _sell_qty_label = "—"
                _free_label     = "Not in profit"
                _sell_qty_color = "#b91c1c"
            else:
                _sell_qty_label = "—"
                _free_label     = "Refresh for price"
                _sell_qty_color = "#64748b"

            oc1, oc2, oc3, oc4, oc5, oc6, oc7, oc8, oc9 = st.columns([2, 2, 2, 1, 2, 2, 2, 2, 1])
            with oc1:
                st.markdown(
                    f"<div style='font-weight:700;font-size:1rem;'>{_sym}</div>"
                    f"<div style='font-size:0.75rem;color:#64748b;'>{_company}</div>"
                    f"<div style='font-size:0.72rem;color:#94a3b8;'>{lot_note}</div>",
                    unsafe_allow_html=True,
                )
            with oc2:
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Avg Price</div>"
                    f"<div style='font-weight:600;'>₹{_avg_bp:,.2f}</div>",
                    unsafe_allow_html=True,
                )
            with oc3:
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Current Price</div>"
                    f"<div style='font-weight:600;'>{cur_price_str}</div>",
                    unsafe_allow_html=True,
                )
            with oc4:
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Net Qty</div>"
                    f"<div style='font-weight:600;'>{_net_qty_sym:,.4g}</div>",
                    unsafe_allow_html=True,
                )
            with oc5:
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Base Investment</div>"
                    f"<div style='font-weight:600;'>₹{_base_inv_sym:,.2f}</div>",
                    unsafe_allow_html=True,
                )
            with oc6:
                _cur_val_str = f"₹{_cur_val_op:,.2f}" if _live else "—"
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Current Value</div>"
                    f"<div style='font-weight:600;'>{_cur_val_str}</div>",
                    unsafe_allow_html=True,
                )
            with oc7:
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Virtual P&L</div>"
                    f"<div style='font-weight:700;color:{fc_col};background:{bg_col};"
                    f"padding:2px 6px;border-radius:4px;display:inline-block;'>{pnl_label}</div>",
                    unsafe_allow_html=True,
                )
            with oc8:
                st.markdown(
                    f"<div style='font-size:0.82rem;color:#64748b;'>Qty to Sell to Book Profit</div>"
                    f"<div style='font-weight:700;color:{_sell_qty_color};font-size:1rem;'>{_sell_qty_label}</div>"
                    f"<div style='font-size:0.72rem;color:#64748b;'>{_free_label}</div>",
                    unsafe_allow_html=True,
                )
            with oc9:
                _sell_ok, _sell_help = _sell_gate(_pnl_op if (_live and _net_qty_sym > 0) else None)
                if _sell_qty_needed > 0 and _sell_ok:
                    _mid = f"rbs-{_sym.replace('.', '-').replace('&', '')}-{asset_type}"
                    st.markdown(
                        f'<div id="{_mid}"></div>'
                        f'<style>[data-testid="stElementContainer"]:has(#{_mid})'
                        f'+[data-testid="stElementContainer"] button{{'
                        f'background:#dc2626!important;border-color:#dc2626!important;'
                        f'color:#fff!important;}}</style>',
                        unsafe_allow_html=True,
                    )
                if st.button("📤 Sell", key=f"op_sell_{_sym}_{asset_type}",
                             width='stretch', disabled=not _sell_ok, help=_sell_help):
                    st.session_state["holdings_sell_buy_id"] = _fifo_id
                    st.session_state["holdings_edit_id"]     = None
                    # Pre-populate sell form with suggested qty and live price
                    _sk_pre = f"hfs_{asset_type}_"
                    _suggested = min(_sell_qty_needed, int(_net_qty_sym)) if _sell_qty_needed > 0 else 0
                    if _suggested > 0:
                        st.session_state[f"{_sk_pre}sell_qty"] = float(_suggested)
                    if _live and _live > 0:
                        st.session_state[f"{_sk_pre}sell_price"] = float(_live)
                    st.rerun()

        _op_exp.__exit__(None, None, None)

        st.markdown("---")

    # ── After-open-positions injection (optional) ─────────────────────────────
    # Only pass lots for symbols that still have positive net qty
    _active_open_rows = [{**r, "net_qty_sym": _net_qty_by_sym[r["symbol"]]}
                         for r in open_buy_rows if r["symbol"] in _active_syms_op]
    if after_open_positions_fn is not None:
        after_open_positions_fn(_active_open_rows)

    # ── Main table ────────────────────────────────────────────────────────────
    _txn_exp = None
    if wrap_transactions:
        _txn_exp = st.expander("📋 All Transactions", expanded=False)
        _txn_exp.__enter__()
    else:
        st.markdown("### 📋 All Transactions")

    # Per-symbol aggregations for Base Investment, Avg Price, Net Qty, Booked Profit
    from collections import defaultdict as _dd
    _sym_stats: dict = _dd(lambda: {"buy_cost": 0.0, "buy_qty": 0.0,
                                     "sell_qty": 0.0, "booked_profit": 0.0})
    # Pass 1: accumulate buy totals
    for _h in holdings:
        if _h.get("transaction_type", "BUY") == "BUY":
            _sym  = _h["symbol"]
            _bpx  = float(_h.get("buy_price") or 0)
            _bqt  = float(_h.get("buy_qty")   or 0)
            _sym_stats[_sym]["buy_cost"] += _bpx * _bqt
            _sym_stats[_sym]["buy_qty"]  += _bqt
    # Pass 2: accumulate sell totals (avg buy price now known)
    for _h in holdings:
        if _h.get("transaction_type", "BUY") == "SELL":
            _sym  = _h["symbol"]
            _sqt  = float(_h.get("sell_qty") or _h.get("buy_qty") or 0)
            _spx  = float(_h.get("sell_price") or 0)
            _sym_stats[_sym]["sell_qty"]      += _sqt
            _avg_bp_txn = (_sym_stats[_sym]["buy_cost"] / _sym_stats[_sym]["buy_qty"]
                           ) if _sym_stats[_sym]["buy_qty"] > 0 else 0.0
            _sym_stats[_sym]["booked_profit"] += round(_spx * _sqt, 2)

    rows = []
    for h in holdings:
        pnl_amt, pnl_pct, days, is_open, eff_price = _holding_pnl(h, live_prices)
        t_type    = h.get("transaction_type", "BUY")
        remaining = h.get("remaining_qty")
        if t_type == "BUY" and remaining is None:
            remaining = h.get("buy_qty")

        _ss       = _sym_stats[h["symbol"]]
        _base_inv    = _ss["buy_cost"]
        _net_qty     = _ss["buy_qty"] - _ss["sell_qty"]
        _avg_px  = _base_inv / _ss["buy_qty"] if _ss["buy_qty"] > 0 else 0.0  # avg buy price (unchanged by sells)
        _cur_val = round(float(eff_price or 0) * _net_qty, 2) if eff_price else None

        rows.append({
            "ID":              h["id"],
            "Txn":             t_type,
            "Symbol":          h["symbol"],
            "Company":         h["company_name"] or h["symbol"],
            "Buy Date":        h["buy_date"]              if t_type == "BUY"  else None,
            "Buy Price (₹)":   h["buy_price"]             if t_type == "BUY"  else None,
            "Qty":             h["buy_qty"]               if t_type == "BUY"  else None,
            "Invested (₹)":    round(float(h["buy_price"] or 0) * float(h["buy_qty"] or 0), 2)
                               if t_type == "BUY" else None,
            "Remaining":       remaining                  if t_type == "BUY"  else None,
            "Base Inv (₹)":    _base_inv,
            "Avg Price (₹)":   _avg_px,
            "Net Qty":         _net_qty,
            "Current Price":   eff_price,
            "Cur Value (₹)":   _cur_val,
            "P&L (₹)":         pnl_amt   if t_type == "BUY"  else None,
            "P&L %":           pnl_pct   if t_type == "BUY"  else None,
            "Booked Profit (₹)": pnl_amt if t_type == "SELL" else None,
            "Total Booked Profit (₹)": _ss["booked_profit"] if t_type == "SELL" else 0.0,
            "Days":            days                       if t_type == "BUY"  else None,
            "Sell Date":       h.get("sell_date") or "—",
            "Sell Price (₹)":  h.get("sell_price"),
            "Sell Qty":        float(h.get("sell_qty") or h.get("buy_qty") or 0)
                               if t_type == "SELL" else None,
        })

    df = pd.DataFrame(rows)
    df_disp = df.drop(columns=["ID"])

    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    col_cfg = {
        "Txn":            txt_col("Txn",             width="small"),
        "Symbol":         txt_col("Symbol",           width="small"),
        "Company":        txt_col("Company",           width="medium"),
        "Buy Date":       txt_col("Buy Date",          width="small"),
        "Buy Price (₹)":  num_col("Buy Price (₹)",    format="₹%.2f"),
        "Qty":            num_col("Qty",               format="%.4f"),
        "Invested (₹)":   num_col("Invested Amount",   format="₹%,.2f",
                                   help="Amount invested in this transaction = Buy Price × Buy Qty."),
        "Remaining":      num_col("Remaining",         format="%.4f"),
        "Base Inv (₹)":   num_col("Base Inv (₹)",     format="₹%,.2f",
                                   help="Total capital invested in this symbol via all BUY transactions. Never reduced by sells."),
        "Avg Price (₹)":  num_col("Avg Price (₹)",    format="₹%.2f",
                                   help="Avg Price = Base Investment ÷ Net Qty."),
        "Net Qty":        num_col("Net Qty",           format="%.4f",
                                   help="Current holding = Total shares bought − Total shares sold."),
        "Current Price":   num_col("Current Price",    format="₹%.2f"),
        "Cur Value (₹)":   num_col("Total Current Value", format="₹%,.2f",
                                    help="Total Current Value = Current Price × Net Qty."),
        "P&L (₹)":         num_col("P&L (₹)",          format="%+,.2f"),
        "P&L %":          num_col("P&L %",             format="%+.2f%%"),
        "Booked Profit (₹)": num_col("Booked Profit",  format="%+,.2f",
                                    help="Realized profit from this SELL transaction = (Sell Price − Buy Price) × Sell Qty."),
        "Total Booked Profit (₹)": num_col("Total Booked Profit", format="%+,.2f",
                                    help="Sum of all realized profits from SELL transactions for this symbol."),
        "Days":           num_col("Days",              format="%d d"),
        "Sell Date":      txt_col("Sell Date",         width="small"),
        "Sell Price (₹)": num_col("Sell Price (₹)",   format="₹%.2f"),
        "Sell Qty":       num_col("Sell Qty",          format="%.4f"),
    }

    def _style_pnl_abs(val):
        try:
            v = float(val)
        except (TypeError, ValueError):
            return ""
        if v > 0:
            return "background-color:#14532d;color:#4ade80" if dark else "background-color:#dcfce7;color:#15803d"
        if v < 0:
            return "background-color:#450a0a;color:#f87171" if dark else "background-color:#fee2e2;color:#b91c1c"
        return ""

    styled = df_disp.style
    if "P&L (₹)" in df_disp.columns:
        styled = styled.map(_style_pnl_abs, subset=["P&L (₹)"])
    if "P&L %" in df_disp.columns:
        styled = styled.map(_style_pnl_abs, subset=["P&L %"])
    if "Booked Profit (₹)" in df_disp.columns:
        styled = styled.map(_style_pnl_abs, subset=["Booked Profit (₹)"])
    if "Total Booked Profit (₹)" in df_disp.columns:
        styled = styled.map(_style_pnl_abs, subset=["Total Booked Profit (₹)"])

    evt = st.dataframe(
        styled, hide_index=True, width='stretch',
        on_select="rerun", selection_mode="multi-row",
        column_config=col_cfg,
        key=f"holdings_df_{asset_type}",
    )

    # Row-action buttons
    _sel_rows = evt.selection.rows if hasattr(evt, "selection") else []
    _sel_all_key = f"h_selall_{asset_type}"
    _sel_all = st.checkbox("☑️ Select All", key=_sel_all_key)
    _effective = list(range(len(df))) if _sel_all else _sel_rows

    if _effective:
        _sel_ids = [int(df.iloc[i]["ID"]) for i in _effective]
        _n = len(_effective)

        if _n == 1 and not _sel_all:
            # Single row — show Edit / Delete / Sell
            sel_row  = df.iloc[_effective[0]]
            sel_id   = _sel_ids[0]
            sel_sym  = sel_row["Symbol"]
            sel_type = sel_row["Txn"]
            sel_rem  = float(sel_row["Remaining"]) if str(sel_row["Remaining"]) not in ("nan", "None", "") else 0.0

            btns = [1, 1, 1, 3] if (sel_type == "BUY" and sel_rem > 0.0001) else [1, 1, 4]
            if sel_type == "BUY" and sel_rem > 0.0001:
                ac1, ac2, ac3, _ = st.columns(btns)
            else:
                ac1, ac2, _ = st.columns(btns)

            with ac1:
                if st.button("✏️ Edit", key=f"h_edit_{asset_type}", width='stretch'):
                    st.session_state["holdings_edit_id"]   = sel_id
                    st.session_state["holdings_sell_buy_id"] = None
                    st.rerun()
            with ac2:
                if st.button("🗑 Delete", key=f"h_del_{asset_type}",
                             width='stretch', type="secondary"):
                    db.delete_holding(sel_id, user_phone)
                    st.session_state["holdings_edit_id"]   = None
                    st.session_state["holdings_sell_buy_id"] = None
                    st.rerun()
            if sel_type == "BUY" and sel_rem > 0.0001:
                with ac3:
                    _hs_ok, _hs_help = _sell_gate(_symbol_virtual_pnl(holdings, live_prices, sel_sym))
                    if st.button(f"📤 Sell {sel_sym}", key=f"h_sell_{asset_type}",
                                 width='stretch', disabled=not _hs_ok, help=_hs_help):
                        st.session_state["holdings_sell_buy_id"] = sel_id
                        st.session_state["holdings_edit_id"]     = None
                        st.rerun()
        else:
            # Multiple rows — show Delete Selected button only
            ac1, _ = st.columns([1, 3])
            with ac1:
                if st.button(f"🗑 Delete Selected ({_n})", key=f"h_del_multi_{asset_type}",
                             width='stretch', type="secondary"):
                    for _sid in _sel_ids:
                        db.delete_holding(_sid, user_phone)
                    st.session_state.pop(_sel_all_key, None)
                    st.session_state["holdings_edit_id"]     = None
                    st.session_state["holdings_sell_buy_id"] = None
                    st.rerun()

    # CSV / Excel export
    ec1, ec2 = st.columns([1, 1])
    with ec1:
        st.download_button(
            "📥 CSV", df_disp.to_csv(index=False).encode(),
            f"holdings_{asset_type}_{_now_ist().strftime('%Y%m%d_%H%M')}.csv",
            "text/csv", key=f"h_csv_{asset_type}",
        )
    with ec2:
        try:
            import io
            buf = io.BytesIO()
            df_disp.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"holdings_{asset_type}_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key=f"h_xls_{asset_type}")
        except Exception:
            pass

    st.markdown("---")

    if _txn_exp is not None:
        _txn_exp.__exit__(None, None, None)

    # ── Signal Sections ───────────────────────────────────────────────────────
    computed = []
    for h in holdings:
        pnl_amt, pnl_pct, days, is_open, eff_price = _holding_pnl(h, live_prices)
        computed.append((h, pnl_amt, pnl_pct, days, is_open, eff_price))

    # Group open BUY positions by symbol (one card per symbol)
    all_open_buys = [(h, pa, pp, d, io, ep) for h, pa, pp, d, io, ep in computed
                     if h.get("transaction_type", "BUY") == "BUY" and io]
    grouped_open  = _group_open_buys(all_open_buys, live_prices, _sn_sold)

    open_above = [(h, pa, pp, d, io, ep) for h, pa, pp, d, io, ep in grouped_open
                  if pp is not None and pp > _THRESHOLD]
    open_below = [(h, pa, pp, d, io, ep) for h, pa, pp, d, io, ep in grouped_open
                  if pp is not None and pp <= _THRESHOLD]
    no_price   = [(h, pa, pp, d, io, ep) for h, pa, pp, d, io, ep in grouped_open
                  if pp is None]

    sell_pnl   = [(h, pa, pp, d, io, ep) for h, pa, pp, d, io, ep in computed
                  if h.get("transaction_type", "BUY") == "SELL" and pp is not None]

    open_above.sort(key=lambda x: x[2], reverse=True)
    open_below.sort(key=lambda x: x[2])
    sell_pnl.sort(key=lambda x: x[2], reverse=True)

    st.markdown("### 📊 Signal Sections")

    if open_above:
        with st.expander(f"🔴 Virtual P&L > {_THRESHOLD}% — Book Profit Candidates ({len(open_above)})",
                         expanded=True):
            cols = st.columns(min(3, len(open_above)))
            for i, (h, pa, pp, d, io, ep) in enumerate(open_above):
                with cols[i % 3]:
                    st.markdown(_holding_card_html(h, pa, pp, d, io, ep, dark),
                                unsafe_allow_html=True)

    if open_below:
        with st.expander(f"🟢 Virtual P&L ≤ {_THRESHOLD}% — Averaging Zone ({len(open_below)})",
                         expanded=False):
            cols = st.columns(min(3, len(open_below)))
            for i, (h, pa, pp, d, io, ep) in enumerate(open_below):
                with cols[i % 3]:
                    st.markdown(_holding_card_html(h, pa, pp, d, io, ep, dark),
                                unsafe_allow_html=True)

    if sell_pnl:
        total_realized = sum(pa for _, pa, *_ in sell_pnl)
        pos_label = "✅ Realized Profit" if total_realized >= 0 else "❌ Realized Loss"
        with st.expander(f"{pos_label} — SELL Transactions ({len(sell_pnl)}) · Total ₹{total_realized:+,.2f}",
                         expanded=False):
            st.markdown(
                _sell_summary_card_html(sell_pnl, total_realized, dark),
                unsafe_allow_html=True,
            )

    if no_price:
        with st.expander(f"⏳ Live Price Needed — Open Positions ({len(no_price)})",
                         expanded=False):
            st.caption("Click **Refresh Prices** above to load live NSE prices for these positions.")
            for h, *_ in no_price:
                remaining = float(h.get("remaining_qty") or h.get("buy_qty") or 0)
                invested  = h["buy_price"] * remaining
                st.markdown(
                    f"**{h['symbol']}** — {h['company_name'] or h['symbol']} · "
                    f"Buy ₹{h['buy_price']:,.2f} × {remaining:,.4g} = ₹{invested:,.2f} · "
                    f"Since {h['buy_date']}"
                )


# ── RSI Screener ─────────────────────────────────────────────────────────────

def _load_rsi_session(s: dict, prefix: str) -> None:
    from src.data.rsi_models import RSIData as _RSID
    rows    = json.loads(s["results_json"]) if isinstance(s["results_json"], str) else s["results_json"]
    results = []
    for r in rows:
        try:
            results.append(_RSID(**r))
        except Exception:
            results.append(_RSID(symbol=r.get("symbol", "?"), error="Load error"))
    st.session_state[f"{prefix}_data"]              = results
    st.session_state[f"{prefix}_active_scan_name"]  = s["scan_name"]
    st.session_state[f"{prefix}_last_fetched_at"]   = None
    st.session_state[f"{prefix}_last_scan_symbols"] = [r.symbol for r in results]


def _do_rsi_fetch(prefix: str, symbols: list, scan_name: str,
                  ref_date=None, save_to_history: bool = False) -> None:
    """Fetch RSI data then enrich current price from NSE GetQuoteApi."""
    from src.scrapers.rsi_fetcher import RSIFetcher
    from src.data.rsi_models import RSIData as _RSID

    fetcher   = RSIFetcher()
    slot      = st.empty()
    done_cnt  = [0]

    if len(symbols) == 1:
        slot.markdown(_spinner_html(f"⏳ Calculating RSI for <b>{symbols[0]}</b>…"), unsafe_allow_html=True)
        results = [fetcher.fetch(symbols[0], ref_date)]
        slot.empty()
    else:
        results_map: dict = {}
        slot.markdown(_spinner_html(f"⏳ Calculating RSI for {len(symbols)} symbols…  0 / {len(symbols)}"), unsafe_allow_html=True)
        with ThreadPoolExecutor(max_workers=20) as ex:
            futures = {ex.submit(fetcher.fetch, sym, ref_date): sym for sym in symbols}
            for future in as_completed(futures):
                sym = futures[future]
                try:
                    results_map[sym] = future.result(timeout=120)
                except Exception as exc:
                    results_map[sym] = _RSID(symbol=sym, error=str(exc))
                done_cnt[0] += 1
                slot.markdown(
                    _spinner_html(f"⏳ Calculating RSI for {len(symbols)} symbols…  {done_cnt[0]} / {len(symbols)}"),
                    unsafe_allow_html=True,
                )
        slot.empty()
        results = [results_map.get(s, _RSID(symbol=s, error="Not fetched")) for s in symbols]

    # NSE live price enrichment (same two-scenario logic as Daily Dukaan)
    nse_slot    = st.empty()
    market_open = _is_market_open()
    today_str   = str(date.today())
    is_today    = (ref_date is not None and str(ref_date) == today_str)
    is_weekday  = date.today().weekday() < 5
    today_sess  = is_today and is_weekday

    nse_slot.markdown(
        _spinner_html(
            "📡 Fetching live NSE prices…" if market_open
            else "📡 Fetching today's closing prices from NSE…" if today_sess
            else "📡 Fetching last-close prices from NSE…"
        ),
        unsafe_allow_html=True,
    )
    try:
        nse_px   = _fetch_nse_live_prices_bulk(symbols)
        enriched = []
        for r in results:
            lp = nse_px.get(r.symbol)
            if lp and not r.error:
                cp     = round(lp["price"], 2)
                source = "NSE Live" if market_open else "NSE Close"
                nse_date = r.ref_date
                if lp.get("time"):
                    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y"):
                        try:
                            parsed    = datetime.strptime(lp["time"], fmt)
                            candidate = parsed.strftime("%Y-%m-%d")
                            if today_sess or (candidate > (nse_date or "")):
                                nse_date = candidate
                            break
                        except Exception:
                            pass
                enriched.append(r.model_copy(update={
                    "current_price": cp,
                    "ref_date":      nse_date,
                    "price_source":  source,
                    "nse_live_time": lp["time"],
                    "prev_close":    lp.get("prev_close"),
                }))
            else:
                enriched.append(r)
        results = enriched
        nse_slot.empty()
    except Exception as exc:
        nse_slot.empty()
        st.warning(f"⚠️ Could not fetch NSE prices: {exc}")

    st.session_state[f"{prefix}_data"]              = results
    st.session_state[f"{prefix}_last_fetched_at"]   = _now_ist()
    st.session_state[f"{prefix}_last_scan_symbols"] = symbols
    st.session_state[f"{prefix}_active_scan_name"]  = scan_name

    if save_to_history:
        user_phone = st.session_state.user["phone_number"]
        scan_type  = "rsi_stock" if prefix == "rsi_stock" else "rsi_etf"
        dicts = [r.model_dump() for r in results]
        _save_scan(user_phone, scan_name, dicts, scan_type=scan_type)


def render_rsi_screener():
    st.markdown("## 📉 RSI Screener")
    tab_stock, tab_etf = st.tabs(["📊 Stock RSI Screener", "🏦 ETF RSI Screener"])
    with tab_stock:
        _render_rsi_tab("rsi_stock", label="Stock", sample_syms=["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"])
    with tab_etf:
        _render_rsi_tab("rsi_etf",   label="ETF",   sample_syms=["NIFTYBEES", "BANKBEES", "GOLDBEES", "JUNIORBEES", "ITBEES"])


def _render_rsi_tab(prefix: str, label: str, sample_syms: list) -> None:
    scan_type_key = "rsi_stock" if prefix == "rsi_stock" else "rsi_etf"
    _auto_restore_scan(f"{prefix}_data", lambda s: _load_rsi_session(s, prefix), scan_type_key)

    st.markdown(
        f"<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        f"14-period RSI across Daily / Weekly / Monthly timeframes for NSE {label}s · "
        f"RSI &lt; 35 = Oversold (green) · RSI &gt; 70 = Overbought (red)</p>",
        unsafe_allow_html=True,
    )

    today = _today_ist()
    if st.session_state.pop(f"_live_pending_{prefix}", False):
        st.session_state[f"{prefix}_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default(f"{prefix}_ref_date", f"{prefix}_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="RSI is calculated as of this date. Weekends / market holidays fall back to the previous trading day.",
            key=f"{prefix}_date_picker",
        )
        st.session_state[f"{prefix}_ref_date"] = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            f"{label} symbols",
            placeholder=f"Single: {sample_syms[0]}\nMultiple: {', '.join(sample_syms[:3])}\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key=f"{prefix}_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key=f"{prefix}_scan_m")
        with c2:
            st.caption("Use NSE symbols. RSI data via Yahoo Finance · Live price via NSE India.")
        if scan_btn and txt.strip():
            st.session_state[f"_{prefix}_pending_scan_name"] = f"RSI {label} — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key=f"{prefix}_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key=f"{prefix}_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": sample_syms})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               f"sample_rsi_{label.lower()}.csv", "text/csv",
                               key=f"{prefix}_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state[f"_{prefix}_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    if symbols:
        scan_name = st.session_state.pop(f"_{prefix}_pending_scan_name", f"RSI {label}")
        st.markdown(
            f"**Calculating RSI for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_rsi_fetch(prefix, symbols, scan_name, ref_date=ref_date_val, save_to_history=True)

    if st.session_state.get(f"{prefix}_do_refresh"):
        st.session_state[f"{prefix}_do_refresh"] = False
        syms = st.session_state.get(f"{prefix}_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get(f"{prefix}_data", [])]
        if syms:
            scan_name = st.session_state.get(f"{prefix}_active_scan_name") or f"RSI {label} Refresh"
            st.markdown(f"**Refreshing RSI for {len(syms)} symbol(s)…**")
            _do_rsi_fetch(prefix, syms, scan_name, ref_date=ref_date_val, save_to_history=True)

    data = st.session_state.get(f"{prefix}_data", [])
    if not data:
        return

    valid      = [d for d in data if not d.error]
    errors     = [d for d in data if d.error]
    fetched_at = st.session_state.get(f"{prefix}_last_fetched_at")
    all_dates  = [d.ref_date for d in valid if d.ref_date]
    latest_ref = max(all_dates) if all_dates else "—"

    _rsi_sn = st.session_state.get(f"{prefix}_active_scan_name", "")
    _rsi_sn_d = _rsi_sn.rsplit(".", 1)[0] if _rsi_sn and "." in _rsi_sn else _rsi_sn
    if _rsi_sn_d:
        _rsc1, _ = st.columns([1, 2])
        _rsc1.metric("📁 Data Source", _rsi_sn_d)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Symbols Scanned", len(data))
    c2.metric("Trading Day",     latest_ref)
    c3.metric("Loaded OK",       len(valid))
    if fetched_at:
        c4.metric("Last Fetched", _fmt_ts(fetched_at))

    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", width='stretch', key=f"{prefix}_save_btn",
                     help="Save current results to your account"):
            if st.session_state.get(f"{prefix}_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get(f"{prefix}_active_scan_name") or "Saved"
                _st = "rsi_stock" if prefix == "rsi_stock" else "rsi_etf"
                _d = [r.model_dump() for r in st.session_state[f"{prefix}_data"]]
                _save_scan(_u, _n, _d, scan_type=_st)
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", width='stretch', key=f"{prefix}_refresh_btn"):
            st.session_state[f"{prefix}_do_refresh"] = True
            st.rerun()
    with rb3:
        _live_btn(prefix, f"{prefix}_do_refresh", f"{prefix}_live_btn")
    with rb4:
        if _is_market_open():
            st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
        else:
            ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
            st.info(f"⏸ Market closed ({ist_now}). Live / Refresh fetches the latest NSE close price.")

    st.markdown("---")
    _render_rsi_table(data, prefix)
    st.markdown("---")
    _render_rsi_sections(valid, prefix)

    if errors:
        with st.expander(f"⚠️ Errors ({len(errors)} symbol(s))", expanded=False):
            for d in errors:
                st.markdown(f"**{d.symbol}** — {d.error}")


def _render_rsi_table(data: list, prefix: str) -> None:
    """Full RSI table with color-coded RSI cells using pandas Styler."""
    dark = st.session_state.get("dark_mode", False)
    rows = []
    for d in data:
        row = {
            "Symbol":       d.symbol,
            "Company Name": d.company_name or d.symbol,
            "Price (₹)":    d.current_price,
            "Prev Close":   d.prev_close,
            "% Day Change": (
                round((d.current_price - d.prev_close) / d.prev_close * 100, 2)
                if d.current_price and d.prev_close else None
            ),
            "Daily RSI":    d.daily_rsi,
            "Weekly RSI":   d.weekly_rsi,
            "Monthly RSI":  d.monthly_rsi,
            "Date":         d.ref_date or "—",
        }
        if d.error:
            row["Error"] = d.error
        rows.append(row)

    df = pd.DataFrame(rows)

    # Default sort: Daily RSI → Weekly RSI → Monthly RSI (all ascending)
    _sort_cols = [c for c in ("Daily RSI", "Weekly RSI", "Monthly RSI") if c in df.columns]
    if _sort_cols:
        df = df.sort_values(_sort_cols, ascending=True, na_position="last").reset_index(drop=True)

    # Seed the Filter & Sort widget defaults so ascending sort is pre-selected
    # on every fresh login (session state clears on logout; setdefault prevents
    # overwriting the user's mid-session manual changes)
    _sk = f"_flt_sort_{prefix}"
    _ak = f"_flt_asc_{prefix}"
    if _sk not in st.session_state:
        st.session_state[_sk] = _sort_cols
    if _ak not in st.session_state:
        st.session_state[_ak] = True

    h1, h2, h3 = st.columns([3, 1, 1])
    with h1:
        st.markdown(f"### 📊 RSI Results — {len(df)} symbol(s)")
    with h2:
        st.download_button(
            "📥 CSV", df.to_csv(index=False).encode(),
            f"rsi_{prefix}_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
            key=f"{prefix}_csv_dl",
        )
    with h3:
        try:
            import io
            buf = io.BytesIO()
            df.to_excel(buf, index=False, engine="openpyxl")
            st.download_button("📥 Excel", buf.getvalue(),
                               f"rsi_{prefix}_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                               key=f"{prefix}_xls_dl")
        except Exception:
            pass

    df = _df_filter_sort(df, prefix)

    def _style_rsi_cell(val):
        try:
            v = float(val)
        except (TypeError, ValueError):
            return ""
        if v < 35:
            return ("background-color:#14532d;color:#4ade80" if dark
                    else "background-color:#dcfce7;color:#15803d")
        if v > 70:
            return ("background-color:#450a0a;color:#f87171" if dark
                    else "background-color:#fee2e2;color:#b91c1c")
        return ""

    def _style_day_change(val):
        try:
            v = float(val)
        except (TypeError, ValueError):
            return ""
        if v > 0:
            return "color:#16a34a;font-weight:600"
        if v < 0:
            return "color:#dc2626;font-weight:600"
        return ""

    rsi_cols = [c for c in ("Daily RSI", "Weekly RSI", "Monthly RSI") if c in df.columns]
    styled = df.style.map(_style_rsi_cell, subset=rsi_cols)
    if "% Day Change" in df.columns:
        styled = styled.map(_style_day_change, subset=["% Day Change"])

    num_col = st.column_config.NumberColumn
    txt_col = st.column_config.TextColumn
    col_cfg: dict = {
        "Symbol":        txt_col("Symbol",       width="small"),
        "Company Name":  txt_col("Company Name", width="large"),
        "Price (₹)":     num_col("Price (₹)",    format="₹%.2f"),
        "Prev Close":    num_col("Prev Close",    format="₹%.2f"),
        "% Day Change":  num_col("% Day Change",  format="%.2f%%"),
        "Daily RSI":     num_col("Daily RSI",     format="%.2f"),
        "Weekly RSI":    num_col("Weekly RSI",    format="%.2f"),
        "Monthly RSI":   num_col("Monthly RSI",   format="%.2f"),
        "Date":          txt_col("Date",           width="small"),
    }
    if "Error" in df.columns:
        col_cfg["Error"] = txt_col("Error", width="large")

    st.dataframe(
        styled, hide_index=True, width='stretch',
        column_config=col_cfg,
        key=f"{prefix}_df",
    )


def _render_rsi_sections(valid: list, prefix: str) -> None:
    """Six collapsible sections: Oversold/Overbought × Daily/Weekly/Monthly."""
    dark = st.session_state.get("dark_mode", False)

    def _card_html(d, rsi_val: float, timeframe: str, oversold: bool) -> str:
        brd = "#16a34a" if oversold else "#dc2626"
        bg  = ("rgba(20,83,45,0.35)" if dark else "rgba(220,252,231,0.6)") if oversold else \
              ("rgba(69,10,10,0.35)" if dark else "rgba(254,226,226,0.6)")
        txt = "#4ade80" if (oversold and dark) else ("#15803d" if oversold else
              ("#f87171" if dark else "#b91c1c"))
        lbl = "#94a3b8" if dark else "#64748b"
        label = "🟢 Oversold" if oversold else "🔴 Overbought"
        price_str = f"₹{d.current_price:,.2f}" if d.current_price else "—"
        return f"""
<div style="background:{bg};border:1.5px solid {brd};border-radius:10px;
            padding:0.85rem 1.1rem;margin-bottom:0.6rem;">
  <div style="display:flex;justify-content:space-between;align-items:flex-start;">
    <div>
      <div style="font-size:1.3rem;font-weight:800;color:{brd};">{d.symbol}</div>
      <div style="font-size:0.85rem;color:{lbl};">{d.company_name or d.symbol}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.5rem;font-weight:800;color:{txt};">{timeframe} RSI {rsi_val:.2f}</div>
      <div style="font-size:0.82rem;color:{lbl};">
        {label} &nbsp;·&nbsp; Price {price_str} &nbsp;·&nbsp; {d.ref_date or "—"}
      </div>
    </div>
  </div>
  <div style="display:flex;gap:0.5rem;margin-top:0.7rem;padding-top:0.6rem;border-top:1px solid {brd}40;">
    <a href="https://www.tradingview.com/chart/?symbol=NSE:{d.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      📈 TradingView
    </a>
    <a href="https://www.nseindia.in/get-quotes/equity?symbol={d.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      🏛️ NSE
    </a>
  </div>
</div>"""

    def _section(title: str, items: list, timeframe: str, oversold: bool,
                 expanded: bool) -> None:
        if not items:
            return
        with st.expander(f"{title} ({len(items)} symbol(s))", expanded=expanded):
            cols = st.columns(min(3, len(items)))
            for i, (d, rsi_val) in enumerate(items):
                with cols[i % 3]:
                    st.markdown(_card_html(d, rsi_val, timeframe, oversold),
                                unsafe_allow_html=True)

    daily_os   = [(d, d.daily_rsi)   for d in valid if d.daily_rsi   is not None and d.daily_rsi   < 35]
    daily_ob   = [(d, d.daily_rsi)   for d in valid if d.daily_rsi   is not None and d.daily_rsi   > 70]
    weekly_os  = [(d, d.weekly_rsi)  for d in valid if d.weekly_rsi  is not None and d.weekly_rsi  < 35]
    weekly_ob  = [(d, d.weekly_rsi)  for d in valid if d.weekly_rsi  is not None and d.weekly_rsi  > 70]
    monthly_os = [(d, d.monthly_rsi) for d in valid if d.monthly_rsi is not None and d.monthly_rsi < 35]
    monthly_ob = [(d, d.monthly_rsi) for d in valid if d.monthly_rsi is not None and d.monthly_rsi > 70]

    daily_os.sort(key=lambda x: x[1])
    weekly_os.sort(key=lambda x: x[1])
    monthly_os.sort(key=lambda x: x[1])
    daily_ob.sort(key=lambda x: x[1], reverse=True)
    weekly_ob.sort(key=lambda x: x[1], reverse=True)
    monthly_ob.sort(key=lambda x: x[1], reverse=True)

    st.markdown("### 📊 RSI Signal Sections")

    _section("🟢 Daily RSI < 35 — Oversold (Daily)",    daily_os,   "Daily",   True,  True)
    _section("🔴 Daily RSI > 70 — Overbought (Daily)",   daily_ob,   "Daily",   False, False)
    _section("🟢 Weekly RSI < 35 — Oversold (Weekly)",   weekly_os,  "Weekly",  True,  False)
    _section("🔴 Weekly RSI > 70 — Overbought (Weekly)", weekly_ob,  "Weekly",  False, False)
    _section("🟢 Monthly RSI < 35 — Oversold (Monthly)", monthly_os, "Monthly", True,  False)
    _section("🔴 Monthly RSI > 70 — Overbought (Monthly)",monthly_ob,"Monthly", False, False)

    if not any([daily_os, daily_ob, weekly_os, weekly_ob, monthly_os, monthly_ob]):
        st.info("No RSI signals found. All values are between 35 and 70.")


# ── Base Price Screener ────────────────────────────────────────────────────────

def _fetch_base_price_single(symbol: str) -> dict:
    """Return 3yr/5yr SMA, 52W High/Low with dates, prev close for one NSE symbol."""
    import yfinance as _yf
    sym = symbol.strip().upper()
    result = {
        "symbol": sym, "company_name": sym,
        "current_price": None, "prev_close": None,
        "week52_low": None, "week52_low_date": None,
        "week52_high": None, "week52_high_date": None,
        "zone": None,
        "sma_3yr": None, "diff_3yr": None, "diff_3yr_pct": None,
        "sma_5yr": None, "diff_5yr": None, "diff_5yr_pct": None,
        "error": None,
    }
    try:
        t    = _yf.Ticker(f"{sym}.NS")
        hist = t.history(period="7y", interval="1d", auto_adjust=False)
        if hist.empty:
            result["error"] = "No data from Yahoo Finance"
            return result
        from src.data import last_session as _ls
        hist   = _ls.patch_history(sym, hist, _today_ist())      # Yahoo can be a session behind
        closes = hist["Close"].dropna()
        result["current_price"] = round(float(closes.iloc[-1]), 2)
        if len(closes) >= 2:
            result["prev_close"] = round(float(closes.iloc[-2]), 2)
        # Company name
        try:
            fi = t.fast_info
            for attr in ("long_name", "longName", "short_name", "shortName"):
                val = getattr(fi, attr, None)
                if val:
                    result["company_name"] = str(val)
                    break
        except Exception:
            pass
        # 52-week high/low (last 252 trading days)
        hist_52w = hist.tail(252)
        if not hist_52w.empty:
            low_idx  = hist_52w["Close"].idxmin()
            high_idx = hist_52w["Close"].idxmax()
            result["week52_low"]       = round(float(hist_52w.loc[low_idx, "Close"]), 2)
            result["week52_low_date"]  = str(low_idx.date()) if hasattr(low_idx, "date") else str(low_idx)[:10]
            result["week52_high"]      = round(float(hist_52w.loc[high_idx, "Close"]), 2)
            result["week52_high_date"] = str(high_idx.date()) if hasattr(high_idx, "date") else str(high_idx)[:10]
            # Green zone when 52W low is more recent than 52W high (stock near its low)
            result["zone"] = "Green" if result["week52_low_date"] >= result["week52_high_date"] else "Red"
        # 3-year SMA = last 738 trading days
        if len(closes) >= 738:
            sma3 = round(float(closes.tail(738).mean()), 2)
            result["sma_3yr"]      = sma3
            result["diff_3yr"]     = round(result["current_price"] - sma3, 2)
            result["diff_3yr_pct"] = round((result["diff_3yr"] / sma3 * 100) if sma3 else 0, 2)
        # 5-year SMA = last 1230 trading days
        if len(closes) >= 1230:
            sma5 = round(float(closes.tail(1230).mean()), 2)
            result["sma_5yr"]      = sma5
            result["diff_5yr"]     = round(result["current_price"] - sma5, 2)
            result["diff_5yr_pct"] = round((result["diff_5yr"] / sma5 * 100) if sma5 else 0, 2)
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _fetch_base_price_bulk(symbols: list) -> list:
    from concurrent.futures import ThreadPoolExecutor as _TPE, as_completed as _ac
    results_map: dict = {}
    _empty = lambda s: {
        "symbol": s.strip().upper(), "company_name": s, "error": "Not fetched",
        "current_price": None, "prev_close": None,
        "week52_low": None, "week52_low_date": None, "week52_high": None, "week52_high_date": None,
        "zone": None,
        "sma_3yr": None, "diff_3yr": None, "diff_3yr_pct": None,
        "sma_5yr": None, "diff_5yr": None, "diff_5yr_pct": None,
    }
    with _TPE(max_workers=6) as ex:
        futures = {ex.submit(_fetch_base_price_single, s): s for s in symbols}
        for fut in _ac(futures):
            sym = futures[fut]
            try:
                results_map[sym.strip().upper()] = fut.result(timeout=120)
            except Exception as e:
                r = _empty(sym); r["error"] = str(e)
                results_map[sym.strip().upper()] = r
    return [results_map.get(s.strip().upper(), _empty(s)) for s in symbols]


def _render_base_price_tab(tab_key: str) -> None:
    dark      = st.session_state.get("dark_mode", False)
    data_key  = f"{tab_key}_data"
    fetch_key = f"{tab_key}_last_fetched_at"
    name_key  = f"{tab_key}_active_scan_name"
    scan_type = tab_key
    load_fn   = _load_bps_stock_session if tab_key == "bps_stock" else _load_bps_etf_session
    _auto_restore_scan(data_key, load_fn, scan_type)

    # ── Input ─────────────────────────────────────────────────────────────────
    tab_m, tab_f = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_m:
        txt = st.text_area(
            "Symbols", height=100, label_visibility="collapsed",
            placeholder="RELIANCE, INFY, TCS  or one per line",
            key=f"{tab_key}_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary",
                                 width='stretch', key=f"{tab_key}_scan_m")
        with c2:
            st.caption("NSE symbols. Fetches 3-year (738d) & 5-year (1230d) SMA from Yahoo Finance.")
        if scan_btn and txt.strip():
            symbols = _parser.parse_text_input(txt)
            st.session_state[f"_bps_{tab_key}_pending_name"] = "Manual Scan"

    with tab_f:
        up = st.file_uploader(
            "Upload CSV/Excel/TXT", type=["csv","xlsx","xls","txt"],
            label_visibility="collapsed", key=f"{tab_key}_file_uploader",
        )
        cf1, cf2, cf3 = st.columns([1, 1, 4])
        with cf1:
            scan_f = st.button("🔍 Scan File", type="primary",
                               width='stretch', key=f"{tab_key}_scan_f")
        with cf2:
            _samp = pd.DataFrame({"symbol": ["RELIANCE","INFY","TCS","HDFCBANK","WIPRO"]})
            st.download_button("📥 Sample", _samp.to_csv(index=False).encode(),
                               "sample.csv", "text/csv", key=f"{tab_key}_sample_dl")
        with cf3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")
            else:
                st.session_state[f"_bps_{tab_key}_pending_name"] = up.name

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop(f"_bps_{tab_key}_pending_name", "Post RD Scan")
        st.markdown(
            f"**Calculating Post RD SMA for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        with st.spinner("📡 Fetching historical data from Yahoo Finance…"):
            data = _fetch_base_price_bulk(symbols)
            valid_syms = [d["symbol"] for d in data if not d.get("error")]
            if valid_syms:
                live_px = _fetch_nse_live_prices_bulk(valid_syms)
                for d in data:
                    lp = live_px.get(d["symbol"])
                    if lp and lp.get("price"):
                        cp = float(lp["price"])
                        d["current_price"] = cp
                        if lp.get("prev_close"):
                            d["prev_close"] = lp["prev_close"]
                        if d["sma_3yr"]:
                            d["diff_3yr"]     = round(cp - d["sma_3yr"], 2)
                            d["diff_3yr_pct"] = round((d["diff_3yr"] / d["sma_3yr"] * 100), 2)
                        if d["sma_5yr"]:
                            d["diff_5yr"]     = round(cp - d["sma_5yr"], 2)
                            d["diff_5yr_pct"] = round((d["diff_5yr"] / d["sma_5yr"] * 100), 2)
        _INF = float("inf")
        data.sort(key=lambda d: (
            d.get("diff_3yr_pct") if d.get("diff_3yr_pct") is not None else _INF,
            d.get("diff_5yr_pct") if d.get("diff_5yr_pct") is not None else _INF,
        ))
        st.session_state[data_key]  = data
        st.session_state[fetch_key] = datetime.now()
        st.session_state[name_key]  = scan_name
        st.session_state[f"{tab_key}_last_scan_symbols"] = [d["symbol"] for d in data]

    data = st.session_state.get(data_key, [])
    if not data:
        st.info("Enter NSE symbols above and click 🔍 Scan to calculate Post RD prices.")
        return

    # ── Handle Refresh / Live ─────────────────────────────────────────────────
    st.session_state.pop(f"_live_pending_{tab_key}", None)
    if st.session_state.get(f"{tab_key}_do_refresh"):
        st.session_state[f"{tab_key}_do_refresh"] = False
        _r_syms = (
            st.session_state.get(f"{tab_key}_last_scan_symbols")
            or [d["symbol"] for d in data]
        )
        if _r_syms:
            with st.spinner("📡 Refreshing prices from NSE…"):
                _lp = _fetch_nse_live_prices_bulk(_r_syms)
                for _d in data:
                    _lpi = _lp.get(_d["symbol"])
                    if _lpi and _lpi.get("price"):
                        _cp = float(_lpi["price"])
                        _d["current_price"] = _cp
                        if _lpi.get("prev_close"):
                            _d["prev_close"] = _lpi["prev_close"]
                        if _d.get("sma_3yr"):
                            _d["diff_3yr"]     = round(_cp - _d["sma_3yr"], 2)
                            _d["diff_3yr_pct"] = round((_d["diff_3yr"] / _d["sma_3yr"] * 100), 2)
                        if _d.get("sma_5yr"):
                            _d["diff_5yr"]     = round(_cp - _d["sma_5yr"], 2)
                            _d["diff_5yr_pct"] = round((_d["diff_5yr"] / _d["sma_5yr"] * 100), 2)
            _INF2 = float("inf")
            data.sort(key=lambda d: (
                d.get("diff_3yr_pct") if d.get("diff_3yr_pct") is not None else _INF2,
                d.get("diff_5yr_pct") if d.get("diff_5yr_pct") is not None else _INF2,
            ))
            st.session_state[data_key]  = data
            st.session_state[fetch_key] = datetime.now()

    fetched_at  = st.session_state.get(fetch_key)
    source_name = st.session_state.get(name_key, "")

    # ── Counts ─────────────────────────────────────────────────────────────────
    valid_data = [d for d in data if not d.get("error") and d.get("current_price")]
    buy_3yr  = sorted([d for d in valid_data if d.get("diff_3yr")  is not None and d["diff_3yr"]  < 0],
                      key=lambda x: x.get("diff_3yr_pct") or 0)
    buy_5yr  = sorted([d for d in valid_data if d.get("diff_5yr")  is not None and d["diff_5yr"]  < 0],
                      key=lambda x: x.get("diff_5yr_pct") or 0)
    sell_3yr = [d for d in valid_data if d.get("diff_3yr") is not None and d["diff_3yr"] >= 0]
    sell_5yr = [d for d in valid_data if d.get("diff_5yr") is not None and d["diff_5yr"] >= 0]

    _src_disp = source_name.rsplit(".", 1)[0] if source_name and "." in source_name else source_name
    if _src_disp:
        _bsc1, _ = st.columns([1, 2])
        _bsc1.metric("📁 Data Source", _src_disp)

    mc1, mc2, mc3, mc4 = st.columns(4)
    mc1.metric("🟢 3yr Buy Signals",  len(buy_3yr))
    mc2.metric("🟢 5yr Buy Signals",  len(buy_5yr))
    mc3.metric("🔴 3yr Don't Buy",    len(sell_3yr))
    mc4.metric("🔴 5yr Don't Buy",    len(sell_5yr))

    if fetched_at:
        st.caption(f"🕐 Fetched at {fetched_at.strftime('%d %b %Y %H:%M:%S')}")

    # ── Save / Refresh / Live / Market status ─────────────────────────────────
    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", width='stretch', key=f"{tab_key}_save_btn",
                     help="Save current results to your account"):
            if st.session_state.get(data_key) and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get(name_key) or "Saved"
                _save_scan(_u, _n, list(st.session_state[data_key]), scan_type=scan_type)
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", width='stretch', key=f"{tab_key}_refresh_btn"):
            st.session_state[f"{tab_key}_do_refresh"] = True
            st.rerun()
    with rb3:
        _live_btn(tab_key, f"{tab_key}_do_refresh", f"{tab_key}_live_btn")
    with rb4:
        if _is_market_open():
            st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
        else:
            _ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
            st.info(f"⏸ Market closed ({_ist_now}). Live / Refresh updates NSE prices.")

    # ── Top 3 Buy Signals (collapsed) ─────────────────────────────────────────
    if buy_3yr:
        with st.expander("💡 Top 3 Buy Signals — 3-Year SMA (Most Below)", expanded=False):
            top3_3yr = buy_3yr[:3]
            rows3 = [{
                "Rank": i + 1,
                "Symbol": d["symbol"],
                "Company": d.get("company_name", d["symbol"]),
                "Current Price": d.get("current_price"),
                "3yr SMA": d.get("sma_3yr"),
                "Diff vs 3yr %": d.get("diff_3yr_pct"),
            } for i, d in enumerate(top3_3yr)]
            sdf3 = pd.DataFrame(rows3)
            styled3 = (
                sdf3.style
                .format({
                    "Current Price": lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                    "3yr SMA":       lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                    "Diff vs 3yr %": "{:+.1f}%",
                }, na_rep="—")
                .apply(lambda col: [
                    "color: #16a34a; font-weight: 700" if pd.notna(v) else "" for v in col
                ], subset=["Diff vs 3yr %"])
            )
            st.dataframe(styled3, hide_index=True, use_container_width=True)

    if buy_5yr:
        with st.expander("💡 Top 3 Buy Signals — 5-Year SMA (Most Below)", expanded=False):
            top3_5yr = buy_5yr[:3]
            rows5 = [{
                "Rank": i + 1,
                "Symbol": d["symbol"],
                "Company": d.get("company_name", d["symbol"]),
                "Current Price": d.get("current_price"),
                "5yr SMA": d.get("sma_5yr"),
                "Diff vs 5yr %": d.get("diff_5yr_pct"),
            } for i, d in enumerate(top3_5yr)]
            sdf5 = pd.DataFrame(rows5)
            styled5 = (
                sdf5.style
                .format({
                    "Current Price": lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                    "5yr SMA":       lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                    "Diff vs 5yr %": "{:+.1f}%",
                }, na_rep="—")
                .apply(lambda col: [
                    "color: #16a34a; font-weight: 700" if pd.notna(v) else "" for v in col
                ], subset=["Diff vs 5yr %"])
            )
            st.dataframe(styled5, hide_index=True, use_container_width=True)

    # ── Comprehensive data table ───────────────────────────────────────────────
    tbl_rows = []
    for d in valid_data:
        cp  = d.get("current_price")
        pc  = d.get("prev_close")
        pct_day = round((cp - pc) / pc * 100, 2) if (cp and pc) else None
        tbl_rows.append({
            "Symbol":        d["symbol"],
            "Company Name":  d.get("company_name", d["symbol"]),
            "Current Price": cp,
            "Prev Close":    pc,
            "% Day Change":  pct_day,
            "52W Low":       d.get("week52_low"),
            "52W Low Date":  d.get("week52_low_date"),
            "52W High":      d.get("week52_high"),
            "52W High Date": d.get("week52_high_date"),
            "Zone":          d.get("zone"),
            "3yr SMA":       d.get("sma_3yr"),
            "Diff vs 3yr %": d.get("diff_3yr_pct"),
            "5yr SMA":       d.get("sma_5yr"),
            "Diff vs 5yr %": d.get("diff_5yr_pct"),
        })

    if tbl_rows:
        tbl_df = pd.DataFrame(tbl_rows)
        # Sort: primary by 3yr diff %, secondary by 5yr diff % — ascending (most negative = best buy first)
        tbl_df = tbl_df.sort_values(
            by=["Diff vs 3yr %", "Diff vs 5yr %"],
            ascending=[True, True],
            na_position="last",
        ).reset_index(drop=True)

        def _style_bps_table(df):
            styles = pd.DataFrame("", index=df.index, columns=df.columns)
            for col in ["% Day Change", "Diff vs 3yr %", "Diff vs 5yr %"]:
                if col in df.columns:
                    styles[col] = df[col].apply(
                        lambda v: "color: #dc2626; font-weight: 700" if (pd.notna(v) and float(v) < 0)
                        else ("color: #16a34a; font-weight: 700" if pd.notna(v) else "")
                    )
            if "Zone" in df.columns:
                styles["Zone"] = df["Zone"].apply(
                    lambda v: "color: #16a34a; font-weight: 700" if v == "Green"
                    else ("color: #dc2626; font-weight: 700" if v == "Red" else "")
                )
            return styles

        styled_tbl = (
            tbl_df.style
            .format({
                "Current Price": lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Prev Close":    lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "% Day Change":  lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
                "52W Low":       lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "52W High":      lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "3yr SMA":       lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Diff vs 3yr %": lambda v: f"{v:+.1f}%" if pd.notna(v) else "—",
                "5yr SMA":       lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Diff vs 5yr %": lambda v: f"{v:+.1f}%" if pd.notna(v) else "—",
            }, na_rep="—")
            .apply(_style_bps_table, axis=None)
        )
        st.dataframe(styled_tbl, hide_index=True, use_container_width=True)

    # ── Card renderer ──────────────────────────────────────────────────────────
    _g_bg = "rgba(20,83,45,0.4)"  if dark else "#dcfce7"
    _r_bg = "rgba(69,10,10,0.4)"  if dark else "#fee2e2"
    _g_fg = "#4ade80" if dark else "#15803d"
    _r_fg = "#f87171" if dark else "#b91c1c"
    _card_bg  = "#1e2130" if dark else "#f8fafc"
    _card_brd = "rgba(255,255,255,0.08)" if dark else "#e2e8f0"

    def _fmt(v):
        return f"₹{v:,.2f}" if v is not None else "—"

    def _fmt_diff(v, p):
        if v is None:
            return "—"
        sign = "+" if v >= 0 else ""
        return f"{sign}₹{v:,.2f} ({sign}{p:.1f}%)"

    def _render_bps_rows(rows: list) -> None:
        if not rows:
            st.caption("No stocks in this group.")
            return
        for d in rows[:5]:
            sym  = d["symbol"]
            name = d.get("company_name") or sym
            if d.get("error"):
                st.error(f"**{sym}**: {d['error'][:100]}")
                continue
            cp = d.get("current_price")
            s3 = d.get("sma_3yr");  d3 = d.get("diff_3yr");  p3 = d.get("diff_3yr_pct") or 0
            s5 = d.get("sma_5yr");  d5 = d.get("diff_5yr");  p5 = d.get("diff_5yr_pct") or 0

            bg3  = _g_bg if (d3 is not None and d3 < 0) else _r_bg
            fg3  = _g_fg if (d3 is not None and d3 < 0) else _r_fg
            sig3 = "✅ BUY" if (d3 is not None and d3 < 0) else "❌ WAIT"
            bg5  = _g_bg if (d5 is not None and d5 < 0) else _r_bg
            fg5  = _g_fg if (d5 is not None and d5 < 0) else _r_fg
            sig5 = "✅ BUY" if (d5 is not None and d5 < 0) else "❌ WAIT"

            tv_url  = f"https://www.tradingview.com/chart/?symbol=NSE:{sym}"
            nse_url = f"https://www.nseindia.in/get-quotes/equity?symbol={sym}"

            st.markdown(
                f'<div style="background:{_card_bg};border-radius:10px;padding:0.7rem 1rem;'
                f'margin-bottom:0.5rem;border:1px solid {_card_brd};">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;'
                f'flex-wrap:wrap;gap:0.5rem;margin-bottom:0.5rem;">'
                f'  <div>'
                f'    <span style="font-weight:800;font-size:1rem;">{sym}</span>'
                f'    <span style="font-size:0.78rem;color:#64748b;margin-left:0.6rem;">{name}</span>'
                f'  </div>'
                f'  <div style="display:flex;gap:0.4rem;">'
                f'    <a href="{tv_url}" target="_blank" style="font-size:0.73rem;padding:3px 9px;'
                f'       background:#2962ff;color:white;border-radius:4px;text-decoration:none;">📈 TradingView</a>'
                f'    <a href="{nse_url}" target="_blank" style="font-size:0.73rem;padding:3px 9px;'
                f'       background:#0d47a1;color:white;border-radius:4px;text-decoration:none;">🏛 NSE</a>'
                f'  </div>'
                f'</div>'
                f'<div style="display:flex;flex-wrap:wrap;gap:1rem;align-items:flex-start;">'
                f'  <div style="min-width:110px;">'
                f'    <div style="font-size:0.72rem;color:#64748b;">Current Price</div>'
                f'    <div style="font-weight:700;">{_fmt(cp)}</div>'
                f'  </div>'
                f'  <div style="min-width:120px;">'
                f'    <div style="font-size:0.72rem;color:#64748b;">3yr SMA (738d)</div>'
                f'    <div style="font-weight:600;">{_fmt(s3)}</div>'
                f'  </div>'
                f'  <div style="min-width:170px;background:{bg3};border-radius:6px;padding:3px 8px;">'
                f'    <div style="font-size:0.72rem;color:{fg3};">Diff vs 3yr · {sig3}</div>'
                f'    <div style="font-weight:700;color:{fg3};">{_fmt_diff(d3, p3)}</div>'
                f'  </div>'
                f'  <div style="min-width:120px;">'
                f'    <div style="font-size:0.72rem;color:#64748b;">5yr SMA (1230d)</div>'
                f'    <div style="font-weight:600;">{_fmt(s5) if s5 else "Need 5yr history"}</div>'
                f'  </div>'
                f'  <div style="min-width:170px;background:{bg5};border-radius:6px;padding:3px 8px;">'
                f'    <div style="font-size:0.72rem;color:{fg5};">Diff vs 5yr · {sig5}</div>'
                f'    <div style="font-weight:700;color:{fg5};">'
                f'      {_fmt_diff(d5, p5) if d5 is not None else "Need 5yr history"}'
                f'    </div>'
                f'  </div>'
                f'</div>'
                f'</div>',
                unsafe_allow_html=True,
            )

    # ── Expandable sections (collapsed by default, top 5 each) ────────────────
    st.markdown("---")
    with st.expander(f"🟢 3-Year Post RD — Buy Signals ({len(buy_3yr)} stocks)", expanded=False):
        st.markdown(
            "<p style='font-size:0.82rem;color:gray;'>"
            "Current price is <b>BELOW</b> the 3-year (738-day) SMA — potential buy zone. Showing top 5.</p>",
            unsafe_allow_html=True)
        _render_bps_rows(buy_3yr)

    with st.expander(f"🟢 5-Year Post RD — Buy Signals ({len(buy_5yr)} stocks)", expanded=False):
        st.markdown(
            "<p style='font-size:0.82rem;color:gray;'>"
            "Current price is <b>BELOW</b> the 5-year (1230-day) SMA — long-term buy zone. Showing top 5.</p>",
            unsafe_allow_html=True)
        _render_bps_rows(buy_5yr)

    with st.expander(f"🔴 3-Year Post RD — Don't Buy ({len(sell_3yr)} stocks)", expanded=False):
        st.markdown(
            "<p style='font-size:0.82rem;color:gray;'>"
            "Current price is <b>ABOVE</b> the 3-year (738-day) SMA — trading above base price. Showing top 5.</p>",
            unsafe_allow_html=True)
        _render_bps_rows(sell_3yr)

    with st.expander(f"🔴 5-Year Post RD — Don't Buy ({len(sell_5yr)} stocks)", expanded=False):
        st.markdown(
            "<p style='font-size:0.82rem;color:gray;'>"
            "Current price is <b>ABOVE</b> the 5-year (1230-day) SMA — trading above 5-year base. Showing top 5.</p>",
            unsafe_allow_html=True)
        _render_bps_rows(sell_5yr)

    errors = [d for d in data if d.get("error")]
    if errors:
        with st.expander(f"⚠️ Errors ({len(errors)})", expanded=False):
            for d in errors:
                st.error(f"**{d['symbol']}**: {d['error']}")


def render_base_price_screener() -> None:
    st.markdown("## 📐 Post RD Screener")
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "3-Year (738d) &amp; 5-Year (1230d) Simple Moving Average · "
        "🟢 Green = price below SMA (Buy) · 🔴 Red = price above SMA (Don't Buy) · "
        "Live prices from NSE India</p>",
        unsafe_allow_html=True,
    )
    tab_stock, tab_etf = st.tabs(["📊 Post RD Stock Screener", "🏦 Post RD ETF Screener"])
    with tab_stock:
        _render_base_price_tab("bps_stock")
    with tab_etf:
        _render_base_price_tab("bps_etf")


# ── TURTLE TRADING ────────────────────────────────────────────────────────────

def render_turtle_trading():
    st.markdown("## 🐢 Turtle Trading")
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "55-Day High breakout screener · BUY GTT signal when current price is &gt;10% below 55D High</p>",
        unsafe_allow_html=True,
    )

    _auto_restore_scan("tt_data", _load_tt_session, "turtle_trading")

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default("tt_ref_date", "tt_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Analysis is calculated as of this date.",
            key="tt_date_picker",
        )
        st.session_state.tt_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, "
            "the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="tt_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="tt_scan_m")
        with c2:
            st.caption("Use NSE symbols (stocks or ETFs). Data fetched from NSE India.")
        if scan_btn and txt.strip():
            st.session_state["_tt_pending_scan_name"] = f"Turtle Trading — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="tt_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="tt_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv", key="tt_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_tt_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Scan ──────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_tt_pending_scan_name", "Turtle Trading")
        _do_tt_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)
        st.rerun()

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get("tt_do_refresh"):
        st.session_state.tt_do_refresh = False
        syms = st.session_state.get("tt_last_scan_symbols", [])
        if not syms:
            syms = [d.get("symbol", "") for d in st.session_state.get("tt_data", []) if d.get("symbol")]
        if syms:
            scan_name = st.session_state.get("tt_active_scan_name") or "Turtle Trading Refresh"
            _do_tt_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)
            st.rerun()

    # ── Results ───────────────────────────────────────────────────────────────
    data = st.session_state.get("tt_data", [])
    if not data:
        return

    fetched_at = st.session_state.get("tt_last_fetched_at")
    valid      = [d for d in data if not d.get("error") and d.get("current_price")]
    gtt_count  = sum(1 for d in valid if d.get("gtt_trigger") is not None)

    # Data Source card
    _tt_sn = st.session_state.get("tt_active_scan_name", "")
    _tt_sn_d = _tt_sn.rsplit(".", 1)[0] if _tt_sn and "." in _tt_sn else _tt_sn
    if _tt_sn_d:
        _tsc1, _ = st.columns([1, 2])
        _tsc1.metric("📁 Data Source", _tt_sn_d)

    # Summary metric cards
    mc1, mc2, mc3, mc4 = st.columns(4)
    mc1.metric("Symbols Scanned", len(data))
    mc2.metric("Loaded OK",        len(valid))
    mc3.metric("🎯 GTT Signals",   gtt_count)
    if fetched_at:
        mc4.metric("Last Fetched", _fmt_ts(fetched_at))

    # Save / Refresh / Live / Market status row
    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", width='stretch', key="save_tt_btn",
                     help="Save current results to your account"):
            if st.session_state.get("tt_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("tt_active_scan_name") or "Saved"
                _save_scan(_u, _n, list(st.session_state.tt_data), scan_type="turtle_trading")
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", width='stretch', key="tt_refresh_btn"):
            st.session_state.tt_do_refresh = True
            st.rerun()
    with rb3:
        _live_btn("tt", "tt_do_refresh", "tt_live_btn")
    with rb4:
        _mkt = _is_market_open()
        if _mkt:
            st.success("🟢 **MARKET OPEN** — Live prices active")
        else:
            from datetime import datetime as _dt
            _now_s = _dt.now().strftime("%d %b %Y, %I:%M %p IST")
            st.info(f"⏸ Market closed ({_now_s}). Live / Refresh fetches the latest official NSE close price.")

    st.markdown("---")

    # ── Main table ────────────────────────────────────────────────────────────
    if not valid:
        st.warning("⚠️ No data loaded yet. Click **🔄 Refresh** to fetch.")
        return

    rows = []
    for d in data:
        cp    = d.get("current_price")
        pc    = d.get("prev_close")
        pct_d = round((cp - pc) / pc * 100, 2) if cp and pc else None
        h55   = d.get("day55_high")
        l20   = d.get("day20_low")
        diff  = d.get("diff_pct")
        gtt   = d.get("gtt_trigger")
        rows.append({
            "Symbol":            d.get("symbol", ""),
            "Company Name":      d.get("company_name") or d.get("symbol", ""),
            "Current Price":     cp    if cp    is not None else float("nan"),
            "Prev Close":        pc    if pc    is not None else float("nan"),
            "% Day Change":      pct_d if pct_d is not None else float("nan"),
            "52W Low":           d.get("week52_low")       if d.get("week52_low")  is not None else float("nan"),
            "52W Low Date":      d.get("week52_low_date")  or "—",
            "52W High":          d.get("week52_high")      if d.get("week52_high") is not None else float("nan"),
            "52W High Date":     d.get("week52_high_date") or "—",
            "Zone":              d.get("zone") or "—",
            "55D High":          h55   if h55   is not None else float("nan"),
            "55D High Date":     d.get("day55_high_date") or "—",
            "20D Low":           l20   if l20   is not None else float("nan"),
            "20D Low Date":      d.get("day20_low_date") or "—",
            "% Below 55D High":  diff  if diff  is not None else float("nan"),
            "GTT Trigger (BUY)": gtt   if gtt   is not None else float("nan"),
        })

    tdf = pd.DataFrame(rows)
    for _c in ["Current Price", "Prev Close", "% Day Change",
               "52W Low", "52W High",
               "55D High", "20D Low", "% Below 55D High", "GTT Trigger (BUY)"]:
        if _c in tdf.columns:
            tdf[_c] = pd.to_numeric(tdf[_c], errors="coerce")

    def _color_day_change(col):
        styles = []
        for v in col:
            if pd.isna(v):       styles.append("")
            elif v > 0:          styles.append("color: #16a34a; font-weight: 600")
            elif v < 0:          styles.append("color: #dc2626; font-weight: 600")
            else:                styles.append("")
        return styles

    def _color_zone(col):
        styles = []
        for v in col:
            if v == "Green":    styles.append("color: #16a34a; font-weight: 700")
            elif v == "Red":    styles.append("color: #dc2626; font-weight: 700")
            else:               styles.append("")
        return styles

    def _color_diff(col):
        styles = []
        for v in col:
            if pd.isna(v):
                styles.append("")
            elif v <= 0:
                styles.append("color: #16a34a; font-weight: 700")   # green — at/above 55D high
            elif v <= 10:
                styles.append("color: #d97706; font-weight: 700")   # amber — within 10%
            else:
                styles.append("color: #dc2626; font-weight: 700")   # red — >10% below, GTT zone
        return styles

    def _color_gtt(col):
        return [
            "background-color: #dcfce7; color: #15803d; font-weight: 700" if pd.notna(v) else ""
            for v in col
        ]

    styled = (
        tdf.style
        .format({
            "Current Price":        lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
            "Prev Close":           lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
            "% Day Change":         lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
            "52W Low":              lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
            "52W High":             lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
            "55D High":             lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
            "20D Low":              lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
            "% Below 55D High":     lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
            "GTT Trigger (BUY)":    lambda v: f"BUY @ ₹{v:,.2f}" if pd.notna(v) else "—",
        }, na_rep="—")
        .apply(_color_day_change, subset=["% Day Change"])
        .apply(_color_zone,       subset=["Zone"])
        .apply(_color_diff,       subset=["% Below 55D High"])
        .apply(_color_gtt,        subset=["GTT Trigger (BUY)"])
    )
    st.dataframe(styled, use_container_width=True, hide_index=True)

    # ── Export ────────────────────────────────────────────────────────────────
    ec1, ec2 = st.columns([1, 1])
    with ec1:
        st.download_button(
            "📥 CSV", tdf.to_csv(index=False).encode(),
            f"turtle_trading_{ref_date_val}.csv", "text/csv", key="tt_csv_dl",
        )
    with ec2:
        try:
            import io as _io
            _buf = _io.BytesIO()
            tdf.to_excel(_buf, index=False)
            st.download_button(
                "📥 Excel", _buf.getvalue(),
                f"turtle_trading_{ref_date_val}.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="tt_excel_dl",
            )
        except Exception:
            pass


# ── GURU SMART BUSINESS ───────────────────────────────────────────────────────

def render_guru_smart_business():
    tab_dd, tab_ll, tab_eff = st.tabs(["🛒 Daily Dukaan", "🌱 Life Long ETFs", "🌳 Eshwarana Fruit Forest"])
    with tab_dd:
        _render_daily_dukaan()
    with tab_ll:
        _render_ll_etf()
    with tab_eff:
        _render_eff()


def _render_daily_dukaan():
    _auto_restore_scan("dd_data", _load_dd_session, "daily_dukaan")
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "20-Day Moving Average analysis for stocks and ETFs · Data via NSE India (nsepython)</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_dd", False):
        st.session_state["dd_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date  = _ref_date_default("dd_ref_date", "dd_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="20 DMA is calculated as of this date. Weekends / market holidays automatically fall back to the previous trading day.",
            key="dd_date_picker",
        )
        st.session_state.dd_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  TCS\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="dd_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key="dd_scan_m")
        with c2:
            st.caption("Use NSE symbols (stocks or ETFs). Data fetched from NSE India.")
        if scan_btn and txt.strip():
            st.session_state["_dd_pending_scan_name"] = f"Daily Dukaan — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="dd_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key="dd_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_stocks.csv", "text/csv", key="dd_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_dd_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_dd_pending_scan_name", "Daily Dukaan")
        st.markdown(
            f"**Calculating 20 DMA for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_dd_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)
        # Date-snap: use the most common ref_date across all valid records so a single
        # low-liquidity ETF (last traded a day earlier) doesn't drag the picker backward.
        _snap_dates = [r.ref_date for r in st.session_state.get("dd_data", [])
                       if r.ref_date and not r.error]
        if _snap_dates:
            from collections import Counter as _Ctr
            from datetime import date as _dp
            _majority_date = _Ctr(_snap_dates).most_common(1)[0][0]
            try:
                _actual = _dp.fromisoformat(_majority_date)
                if _actual != ref_date_val:
                    st.session_state["dd_date_picker"] = _actual
                    st.rerun()
            except Exception:
                pass

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get("dd_do_refresh"):
        st.session_state.dd_do_refresh = False
        syms = st.session_state.get("dd_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("dd_data", [])]
        if syms:
            scan_name = st.session_state.get("dd_active_scan_name") or "Daily Dukaan Refresh"
            st.markdown(f"**Refreshing 20 DMA for {len(syms)} symbol(s)…**")
            _do_dd_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)
            _snap_dates2 = [r.ref_date for r in st.session_state.get("dd_data", [])
                            if r.ref_date and not r.error]
            if _snap_dates2:
                from collections import Counter as _Ctr2
                from datetime import date as _dp2
                _majority2 = _Ctr2(_snap_dates2).most_common(1)[0][0]
                try:
                    _actual2 = _dp2.fromisoformat(_majority2)
                    if _actual2 != ref_date_val:
                        st.session_state["dd_date_picker"] = _actual2
                        st.rerun()
                except Exception:
                    pass

    # ── Render results ────────────────────────────────────────────────────────
    data = st.session_state.get("dd_data", [])
    if not data:
        return

    # Trading Day = most recent ref_date across all valid records
    # (the majority of liquid stocks/ETFs determine the actual trading day)
    all_dates = [d.ref_date for d in data if d.ref_date and not d.error]
    if all_dates:
        from collections import Counter
        date_counts = Counter(all_dates)
        latest_ref  = date_counts.most_common(1)[0][0]  # most frequent date = actual trading day
    else:
        latest_ref = "—"
    fetched_at = st.session_state.get("dd_last_fetched_at")
    valid      = [d for d in data if not d.error]

    _dd_sn = st.session_state.get("dd_active_scan_name", "")
    _dd_sn_d = _dd_sn.rsplit(".", 1)[0] if _dd_sn and "." in _dd_sn else _dd_sn
    if _dd_sn_d:
        _dsc1, _ = st.columns([1, 2])
        _dsc1.metric("📁 Data Source", _dd_sn_d)
    # Summary metrics
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Symbols Scanned", len(data))
    c2.metric("Trading Day",     latest_ref, help=f"Trading day used for analysis: {latest_ref}")
    c3.metric("Loaded OK",       len(valid))
    if fetched_at:
        c4.metric("Last Fetched", (_fmt_ts(fetched_at) if fetched_at else "—"))
    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", use_container_width=True, key="save_dd_btn",
                     help="Save current results to your account"):
            if st.session_state.get("dd_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("dd_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.dd_data]
                _save_scan(_u, _n, _d, scan_type="daily_dukaan")
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", use_container_width=True, key="dd_refresh_btn"):
            st.session_state.dd_do_refresh = True
            st.rerun()
    with rb3:
        _live_btn("dd", "dd_do_refresh", "dd_live_btn")
    with rb4:
        if _is_market_open():
            st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
        else:
            ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
            st.info(
                f"⏸ Market closed ({ist_now}). "
                "Live / Refresh fetches the latest official NSE close price."
            )

    st.markdown("---")
    _render_daily_dukaan_table(data)


def _render_daily_dukaan_table(data: list) -> None:
    """Main 20-DMA table + collapsible suggestions panel (top 10 cheapest)."""
    dark    = st.session_state.get("dark_mode", False)
    valid   = [d for d in data if not d.error]
    errors  = [d for d in data if d.error]

    # ── NSE price source banner ───────────────────────────────────────────────
    nse_live_records  = [d for d in valid if d.price_source == "NSE Live"  and d.nse_live_time]
    nse_close_records = [d for d in valid if d.price_source == "NSE Close" and d.nse_live_time]
    yf_records        = [d for d in valid if d.price_source not in ("NSE Live", "NSE Close")]

    if nse_live_records:
        sample_ts = nse_live_records[0].nse_live_time
        live_bg  = "#052e16" if dark else "#f0fdf4"
        live_brd = "#16a34a"
        st.markdown(
            f"<div style='background:{live_bg};border:1px solid {live_brd};border-radius:8px;"
            f"padding:0.6rem 1rem;margin-bottom:0.8rem;font-size:0.9rem;color:{live_brd};font-weight:600;'>"
            f"📡 LIVE PRICES — NSE last update: <span style='font-family:monospace;'>{sample_ts}</span>"
            f" &nbsp;·&nbsp; {len(nse_live_records)} symbol(s) live"
            f"{f', {len(yf_records)} price(s) from NSE history only (no live quote)' if yf_records else ''}"
            f"</div>",
            unsafe_allow_html=True,
        )
    elif nse_close_records:
        sample_ts  = nse_close_records[0].nse_live_time
        sample_dt  = nse_close_records[0].ref_date
        close_bg   = "#172554" if dark else "#eff6ff"
        close_brd  = "#3b82f6"
        st.markdown(
            f"<div style='background:{close_bg};border:1px solid {close_brd};border-radius:8px;"
            f"padding:0.6rem 1rem;margin-bottom:0.8rem;font-size:0.9rem;color:{close_brd};font-weight:600;'>"
            f"📊 NSE CLOSE — Trading date: <span style='font-family:monospace;'>{sample_dt}</span>"
            f" &nbsp;·&nbsp; NSE timestamp: <span style='font-family:monospace;'>{sample_ts}</span>"
            f" &nbsp;·&nbsp; {len(nse_close_records)} symbol(s)"
            f"{f', {len(yf_records)} on Yahoo Finance fallback' if yf_records else ''}"
            f"</div>",
            unsafe_allow_html=True,
        )

    # ── Stale-date warning (suppressed on any weekday when user picked today) ────
    picker_date  = st.session_state.get("dd_ref_date")
    data_date    = next((d.ref_date for d in valid if d.ref_date), None)
    has_nse_data = bool(nse_live_records or nse_close_records)
    _warn_today  = (picker_date and str(picker_date) == str(date.today()))
    _warn_wkday  = date.today().weekday() < 5
    is_today_session = _warn_today and _warn_wkday  # any weekday: open OR just closed
    if picker_date and data_date and not has_nse_data and not is_today_session:
        try:
            if str(picker_date) != data_date:
                st.warning(
                    f"⚠️ Table shows data for **{data_date}** but the date picker is set to "
                    f"**{picker_date}**. Click **🔄 Refresh** to reload for the selected date.",
                    icon=None,
                )
        except Exception:
            pass

    # ── Suggestions — top 3 table + collapsible best-pick cards ────────────────
    ranked = sorted(
        [d for d in valid if d.pct_vs_dma20 is not None],
        key=lambda x: x.pct_vs_dma20,   # most negative first = cheapest
    )
    top3 = ranked[:3]
    top2 = ranked[:2]

    if len(ranked) >= 2:
        # ── Top 3 table (shown directly, before Filter & Sort) ────────────────
        st.markdown("**💡 Top 3 Suggestions — Best Value Picks (Most Below 20 DMA)**")
        sug_rows = [
            {
                "Rank":          i + 1,
                "% vs 20 DMA":   top3[i].pct_vs_dma20,
                "Symbol":        top3[i].symbol,
                "Company Name":  top3[i].company_name or top3[i].symbol,
                "Current Price": top3[i].current_price,
                "Prev Close":    top3[i].prev_close if top3[i].prev_close is not None else float("nan"),
                "% Day Change":  (
                    round((top3[i].current_price - top3[i].prev_close) / top3[i].prev_close * 100, 2)
                    if (top3[i].current_price and top3[i].prev_close) else float("nan")
                ),
            }
            for i in range(len(top3))
        ]
        sdf = pd.DataFrame(sug_rows)
        for _c in ["Prev Close", "% Day Change", "Current Price"]:
            if _c in sdf.columns:
                sdf[_c] = pd.to_numeric(sdf[_c], errors="coerce")

        def _color_pct_day(col):
            return [
                f"color: {'#dc2626' if (pd.notna(v) and v < 0) else '#16a34a'}; font-weight: 700"
                if pd.notna(v) else ""
                for v in col
            ]

        styled_sdf = (
            sdf.style
            .format({
                "% vs 20 DMA":   "{:+.2f}%",
                "Current Price": "₹{:.2f}",
                "Prev Close":    lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "% Day Change":  lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
            }, na_rep="—")
            .apply(_color_pct_day, subset=["% Day Change"])
        )
        st.dataframe(styled_sdf, hide_index=True, use_container_width=True)

        # ── Collapsible: highlight cards only (no table) ──────────────────────
        with st.expander("💡 Best Value Pick Cards (Most Below 20 DMA)", expanded=True):
            st.markdown(
                "<p style='color:gray;font-size:0.85rem;margin-bottom:0.8rem;'>"
                "Stocks / ETFs trading furthest <b>below</b> their 20-day moving average — "
                "ranked by largest negative % gap, indicating the best potential for a mean-reversion bounce.</p>",
                unsafe_allow_html=True,
            )
            for rank, d in enumerate(top2, start=1):
                pct  = d.pct_vs_dma20 or 0
                diff = d.price_vs_dma20 or 0
                pct_color  = "#16a34a" if pct >= 0 else "#dc2626"
                pct_sign   = "+" if pct >= 0 else ""
                diff_sign  = "+" if diff >= 0 else ""
                medal      = ["🥇", "🥈"][rank - 1]
                card_bg    = "#161b22" if dark else "#ffffff"
                border_c   = "#30363d" if dark else "#dde3ec"
                val_c      = "#c9d1d9" if dark else "#111827"
                label_c    = "#8b949e" if dark else "#6b7280"
                st.markdown(f"""
                <div style="background:{card_bg};border:1px solid {border_c};border-radius:12px;
                            padding:0.9rem 1.2rem;margin-bottom:0.5rem;">
                  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.5rem;">
                    <div style="display:flex;align-items:center;gap:0.8rem;">
                      <span style="font-size:1.5rem;">{medal}</span>
                      <div>
                        <div style="font-size:1rem;font-weight:700;color:{val_c};">{d.symbol}</div>
                        <div style="font-size:0.8rem;color:{label_c};">{d.company_name or d.symbol}</div>
                        <div style="display:flex;gap:0.35rem;margin-top:0.25rem;">
                          <a href="https://www.tradingview.com/chart/?symbol=NSE:{d.symbol}" target="_blank"
                             style="font-size:0.72rem;font-weight:600;color:#2563eb;text-decoration:none;
                                    background:rgba(37,99,235,0.08);border:1px solid #bfdbfe;
                                    border-radius:4px;padding:0.1rem 0.4rem;">📈 TradingView</a>
                          <a href="https://www.nseindia.in/get-quotes/equity?symbol={d.symbol}" target="_blank"
                             style="font-size:0.72rem;font-weight:600;color:#2563eb;text-decoration:none;
                                    background:rgba(37,99,235,0.08);border:1px solid #bfdbfe;
                                    border-radius:4px;padding:0.1rem 0.4rem;">🏛️ NSE</a>
                        </div>
                      </div>
                    </div>
                    <div style="text-align:right;">
                      <div style="font-size:1.3rem;font-weight:700;color:{pct_color};">
                        {pct_sign}{pct:.2f}%
                      </div>
                      <div style="font-size:0.8rem;color:{label_c};">
                        ₹{d.current_price:,.2f} &nbsp;·&nbsp; 20 DMA ₹{d.dma20:,.2f}
                        &nbsp;·&nbsp; Diff {diff_sign}{diff:.2f}
                        &nbsp;·&nbsp; {d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")}
                      </div>
                    </div>
                  </div>
                </div>
                """, unsafe_allow_html=True)

    # ── 🥇 MUST BUY card — #1 cheapest (most below 20 DMA) ──────────────────────
    ranked_all = sorted(
        [d for d in valid if d.pct_vs_dma20 is not None],
        key=lambda x: x.pct_vs_dma20,
    )
    if ranked_all:
        best = ranked_all[0]
        if best.pct_vs_dma20 < 0:   # only show when genuinely below DMA
            mb_bg     = "#052e16" if dark else "#f0fdf4"
            mb_border = "#16a34a"
            mb_text   = "#bbf7d0" if dark else "#14532d"
            mb_label  = "#86efac" if dark else "#15803d"
            diff_str  = f"{best.price_vs_dma20:+.2f}" if best.price_vs_dma20 is not None else "—"
            ts_str    = (best.nse_live_time
                         if best.price_source == "NSE Live"
                         else (best.ref_date or "—"))
            st.markdown(
                f"""
<div style="background:{mb_bg};border:2px solid {mb_border};border-radius:12px;
            padding:1rem 1.4rem;margin-bottom:1rem;">
  <div style="font-size:1.3rem;font-weight:800;color:{mb_border};margin-bottom:0.5rem;">
    🥇 MUST BUY — Best Value Pick (Most Below 20 DMA)
  </div>
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.8rem;">
    <div>
      <div style="font-size:1.5rem;font-weight:800;color:{mb_border};">{best.symbol}</div>
      <div style="font-size:0.9rem;color:{mb_text};">{best.company_name or best.symbol}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.6rem;font-weight:800;color:#dc2626;">{best.pct_vs_dma20:+.2f}%</div>
      <div style="font-size:0.85rem;color:{mb_label};">
        Price ₹{best.current_price:,.2f} &nbsp;·&nbsp; 20 DMA ₹{best.dma20:,.2f}
        &nbsp;·&nbsp; Diff {diff_str} &nbsp;·&nbsp; {ts_str}
      </div>
    </div>
  </div>
  <div style="display:flex;gap:0.5rem;margin-top:0.75rem;padding-top:0.65rem;border-top:1px solid {mb_border}40;">
    <a href="https://www.tradingview.com/chart/?symbol=NSE:{best.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{mb_border};background:rgba(255,255,255,0.4);border:1px solid {mb_border};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      📈 TradingView
    </a>
    <a href="https://www.nseindia.in/get-quotes/equity?symbol={best.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{mb_border};background:rgba(255,255,255,0.4);border:1px solid {mb_border};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      🏛️ NSE
    </a>
  </div>
</div>
""",
                unsafe_allow_html=True,
            )

    # ── Main data table ───────────────────────────────────────────────────────
    rows = []
    for d in valid:
        # "Price As Of" shows NSE live timestamp when live, otherwise the trading date
        price_as_of = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
        rows.append({
            "Symbol":            d.symbol,
            "Company Name":      d.company_name or d.symbol,
            "Current Price (₹)": d.current_price,
            "Price As Of":       price_as_of,
            "20 DMA (₹)":        d.dma20,
            "Price − 20 DMA":    d.price_vs_dma20,
            "% vs 20 DMA":       d.pct_vs_dma20,
        })

    if rows:
        df = pd.DataFrame(rows)
        df = _df_filter_sort(df, "daily_dukaan")
        num_col = st.column_config.NumberColumn
        txt_col = st.column_config.TextColumn
        st.dataframe(
            df, hide_index=True, width='stretch',
            column_config={
                "Symbol":            txt_col("Symbol",            width="small"),
                "Company Name":      txt_col("Company Name",      width="large"),
                "Current Price (₹)": num_col("Current Price (₹)", format="₹%.2f"),
                "Price As Of":       txt_col("Price As Of",       width="medium"),
                "20 DMA (₹)":        num_col("20 DMA (₹)",        format="₹%.2f"),
                "Price − 20 DMA":    num_col("Price − 20 DMA",    format="%+.2f"),
                "% vs 20 DMA":       num_col("% vs 20 DMA",       format="%+.2f%%"),
            },
        )
    else:
        st.info("No data to display. Scan some symbols first.")

    if errors:
        with st.expander(f"⚠️ {len(errors)} symbol(s) could not be fetched"):
            for d in errors:
                st.markdown(f"- **{d.symbol}**: {d.error}")


# ── Life Long ETFs ────────────────────────────────────────────────────────────

def _render_ll_etf():
    _auto_restore_scan("ll_etf_data", _load_ll_etf_session, "ll_etf")

    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Long-term ETF analysis — 52W Low, 3-Year &amp; 5-Year average prices vs Current Price · Data via NSE India (nsepython) · 5-Year history via Yahoo Finance</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_ll_etf", False):
        st.session_state["ll_etf_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default("ll_etf_ref_date", "ll_etf_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Prices and averages are calculated as of this date. Weekends / market holidays automatically fall back to the previous trading day.",
            key="ll_etf_date_picker",
        )
        st.session_state.ll_etf_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "ETF/Stock symbols",
            placeholder="Single symbol:  NIFTYBEES\nMultiple:  NIFTYBEES, BANKBEES, GOLDBEES\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="ll_etf_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="ll_etf_scan_m")
        with c2:
            st.caption("Use NSE symbols. Current price via NSE India · 5-year history via Yahoo Finance.")
        if scan_btn and txt.strip():
            st.session_state["_ll_etf_pending_scan_name"] = f"Life Long ETF — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="ll_etf_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="ll_etf_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["NIFTYBEES", "BANKBEES", "GOLDBEES", "JUNIORBEES", "ITBEES"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_ll_etfs.csv", "text/csv", key="ll_etf_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_ll_etf_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_ll_etf_pending_scan_name", "Life Long ETF")
        st.markdown(
            f"**Fetching Life Long ETF data for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_ll_etf_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get("ll_etf_do_refresh"):
        st.session_state.ll_etf_do_refresh = False
        syms = st.session_state.get("ll_etf_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("ll_etf_data", [])]
        if syms:
            scan_name = st.session_state.get("ll_etf_active_scan_name") or "Life Long ETF Refresh"
            st.markdown(f"**Refreshing Life Long ETF data for {len(syms)} symbol(s)…**")
            _do_ll_etf_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)

    # ── Render results ────────────────────────────────────────────────────────
    data = st.session_state.get("ll_etf_data", [])
    if not data:
        return

    valid      = [d for d in data if not d.error]
    fetched_at = st.session_state.get("ll_etf_last_fetched_at")
    all_dates  = [d.ref_date for d in valid if d.ref_date]
    if all_dates:
        latest_ref = max(all_dates)   # most recent NSE trading date across all records
    else:
        latest_ref = "—"

    _ll_sn = st.session_state.get("ll_etf_active_scan_name", "")
    _ll_sn_d = _ll_sn.rsplit(".", 1)[0] if _ll_sn and "." in _ll_sn else _ll_sn
    if _ll_sn_d:
        _lsc1, _ = st.columns([1, 2])
        _lsc1.metric("📁 Data Source", _ll_sn_d)
    # Summary metrics
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Symbols Scanned", len(data))
    c2.metric("Trading Day",     latest_ref, help=f"Trading day used for analysis: {latest_ref}")
    c3.metric("Loaded OK",       len(valid))
    if fetched_at:
        c4.metric("Last Fetched", (_fmt_ts(fetched_at) if fetched_at else "—"))

    # Refresh + Live buttons
    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", width='stretch', key="save_ll_etf_btn",
                     help="Save current results to your account"):
            if st.session_state.get("ll_etf_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("ll_etf_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.ll_etf_data]
                _save_scan(_u, _n, _d, scan_type="ll_etf")
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", width='stretch', key="ll_etf_refresh_btn"):
            st.session_state.ll_etf_do_refresh = True
            st.rerun()
    with rb3:
        _live_btn("ll_etf", "ll_etf_do_refresh", "ll_etf_live_btn")
    with rb4:
        if _is_market_open():
            st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
        else:
            ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
            st.info(
                f"⏸ Market closed ({ist_now}). "
                "Live / Refresh fetches the latest official NSE close price."
            )

    st.markdown("---")
    _render_ll_etf_table(data)


def _render_ll_etf_table(data: list) -> None:
    """Main Life Long ETF table + 3 collapsible ranked sections."""
    dark    = st.session_state.get("dark_mode", False)
    valid   = [d for d in data if not d.error]
    errors  = [d for d in data if d.error]

    # ── Helper: render top-3 table + collapsible best-pick cards ───────────
    def _rank_section(title: str, metric_key: str, diff_key: str,
                      pct_col: str, ref_col: str, ref_label: str,
                      ref_name: str, expanded: bool = True) -> None:
        # Sort ascending: most negative (most below ref price) = Rank 1
        ranked_all = sorted(
            [d for d in valid if getattr(d, metric_key) is not None],
            key=lambda x: getattr(x, metric_key),
        )
        if len(ranked_all) < 2:
            return

        top3 = ranked_all[:3]
        top2 = ranked_all[:2]

        # ── Top 3 table (shown directly, before Filter & Sort) ───────────────
        st.markdown(f"**{title}**")
        sug_rows = [
            {
                "Rank":           i + 1,
                pct_col:          getattr(top3[i], metric_key),
                "Symbol":         top3[i].symbol,
                "Company Name":   top3[i].company_name or top3[i].symbol,
                ref_label:        getattr(top3[i], ref_col),
                "Current Price":  top3[i].current_price,
                "Prev Close":     top3[i].prev_close if top3[i].prev_close is not None else float("nan"),
                "% Day Change":   (
                    round((top3[i].current_price - top3[i].prev_close) / top3[i].prev_close * 100, 2)
                    if (top3[i].current_price and top3[i].prev_close) else float("nan")
                ),
            }
            for i in range(len(top3))
        ]
        sdf = pd.DataFrame(sug_rows)
        for _c in ["Prev Close", "% Day Change", "Current Price"]:
            if _c in sdf.columns:
                sdf[_c] = pd.to_numeric(sdf[_c], errors="coerce")

        def _color_pct_day(col):
            return [
                f"color: {'#dc2626' if (pd.notna(v) and v < 0) else '#16a34a'}; font-weight: 700"
                if pd.notna(v) else ""
                for v in col
            ]

        styled_sdf = (
            sdf.style
            .format({
                pct_col:          "{:+.2f}%",
                ref_label:        lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Current Price":  lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Prev Close":     lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "% Day Change":   lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
            }, na_rep="—")
            .apply(_color_pct_day, subset=["% Day Change"])
        )
        st.dataframe(styled_sdf, hide_index=True, use_container_width=True)

        # ── Collapsible: highlight cards only (no table) ─────────────────────
        with st.expander("💡 Best Value Pick Cards", expanded=expanded):
            st.markdown(
                "<p style='color:gray;font-size:0.85rem;margin-bottom:0.8rem;'>"
                "Top 2 symbols trading furthest <b>below</b> their reference price — "
                "ranked by largest negative % gap (Rank 1 = best value pick). "
                "Negative % = below reference · Positive % = above reference.</p>",
                unsafe_allow_html=True,
            )
            highlight_colors = [
                ("#16a34a", "#f0fdf4", "#052e16", "#14532d", "#bbf7d0", "#15803d", "#86efac"),
                ("#2563eb", "#eff6ff", "#172554", "#1e3a5f", "#bfdbfe", "#1d4ed8", "#93c5fd"),
            ]
            for i, d in enumerate(top2):
                pct      = getattr(d, metric_key) or 0
                ref_val  = getattr(d, ref_col)
                diff_val = getattr(d, diff_key)
                brd, bg_l, bg_d, txt_l, txt_d, lbl_l, lbl_d = highlight_colors[i]
                bg   = bg_d  if dark else bg_l
                txt  = txt_d if dark else txt_l
                lbl  = lbl_d if dark else lbl_l
                medal_lbl = "🥇 BEST VALUE PICK #1" if i == 0 else "🥈 BEST VALUE PICK #2"
                pct_color = "#dc2626" if pct < 0 else "#166534"
                diff_str  = f"{diff_val:+.2f}" if diff_val is not None else "—"
                ref_str   = f"₹{ref_val:,.2f}" if ref_val else "—"
                ts_str    = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
                st.markdown(f"""
<div style="background:{bg};border:2px solid {brd};border-radius:12px;
            padding:1rem 1.4rem;margin-bottom:0.8rem;">
  <div style="font-size:1.1rem;font-weight:800;color:{brd};margin-bottom:0.5rem;">
    {medal_lbl} — Most Below {ref_name}
  </div>
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.8rem;">
    <div>
      <div style="font-size:1.5rem;font-weight:800;color:{brd};">{d.symbol}</div>
      <div style="font-size:0.9rem;color:{txt};">{d.company_name or d.symbol}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.6rem;font-weight:800;color:{pct_color};">{pct:+.2f}%</div>
      <div style="font-size:0.85rem;color:{lbl};">
        Price ₹{d.current_price:,.2f} &nbsp;·&nbsp; {ref_name} {ref_str}
        &nbsp;·&nbsp; Diff {diff_str} &nbsp;·&nbsp; {ts_str}
      </div>
    </div>
  </div>
  <div style="display:flex;gap:0.5rem;margin-top:0.75rem;padding-top:0.65rem;border-top:1px solid {brd}40;">
    <a href="https://www.tradingview.com/chart/?symbol=NSE:{d.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      📈 TradingView
    </a>
    <a href="https://www.nseindia.in/get-quotes/equity?symbol={d.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      🏛️ NSE
    </a>
  </div>
</div>
""", unsafe_allow_html=True)

    # ── Section 1: Ranked by % vs 52W Low ────────────────────────────────────
    _rank_section(
        title="💡 Top 3 — Most Below 52-Week Low",
        metric_key="pct_vs_52w_low",
        diff_key="diff_52w_low",
        pct_col="% vs 52W Low",
        ref_col="week52_low",
        ref_label="52W Low (₹)",
        ref_name="52-Week Low",
        expanded=True,
    )

    # ── Section 2: Ranked by % vs 3Y Avg ─────────────────────────────────────
    _rank_section(
        title="💡 Top 3 — Most Below 3-Year Average",
        metric_key="pct_vs_3y",
        diff_key="diff_3y",
        pct_col="% vs 3Y Avg",
        ref_col="avg_price_3y",
        ref_label="3Y Avg (₹)",
        ref_name="3-Year Average",
        expanded=False,
    )

    # ── Section 3: Ranked by % vs 5Y Avg ─────────────────────────────────────
    _rank_section(
        title="💡 Top 3 — Most Below 5-Year Average",
        metric_key="pct_vs_5y",
        diff_key="diff_5y",
        pct_col="% vs 5Y Avg",
        ref_col="avg_price_5y",
        ref_label="5Y Avg (₹)",
        ref_name="5-Year Average",
        expanded=False,
    )

    if valid:
        st.markdown("---")

    # ── Main data table ───────────────────────────────────────────────────────
    rows = []
    for d in valid:
        price_as_of = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
        rows.append({
            "Symbol":                     d.symbol,
            "Company Name":               d.company_name or d.symbol,
            "Current Price (₹)":          d.current_price,
            "Price As of Date":           price_as_of,
            "Price on the Date (₹)":      d.price_on_date,
            "52W Low (₹)":                d.week52_low,
            "Price − 52W Low":            d.diff_52w_low,
            "% vs 52W Low":               d.pct_vs_52w_low,
            "3Y Avg Price (₹)":           d.avg_price_3y,
            "5Y Avg Price (₹)":           d.avg_price_5y,
            "Price − 3Y Avg":             d.diff_3y,
            "% vs 3Y Avg":                d.pct_vs_3y,
            "Price − 5Y Avg":             d.diff_5y,
            "% vs 5Y Avg":                d.pct_vs_5y,
        })

    if rows:
        df = pd.DataFrame(rows)
        df = _df_filter_sort(df, "ll_etf")
        num_col = st.column_config.NumberColumn
        txt_col = st.column_config.TextColumn

        ec1, ec2, *_ = st.columns([1, 1, 4])
        with ec1:
            st.download_button(
                "📥 CSV", df.to_csv(index=False).encode(),
                f"ll_etf_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
                key="ll_etf_csv_dl",
            )
        with ec2:
            try:
                import io
                buf = io.BytesIO()
                df.to_excel(buf, index=False, engine="openpyxl")
                st.download_button("📥 Excel", buf.getvalue(),
                                   f"ll_etf_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                                   key="ll_etf_xls_dl")
            except Exception:
                pass

        st.dataframe(
            df, hide_index=True, width='stretch',
            column_config={
                "Symbol":                txt_col("Symbol",              width="small"),
                "Company Name":          txt_col("Company Name",        width="large"),
                "Current Price (₹)":     num_col("Current Price (₹)",   format="₹%.2f"),
                "Price As of Date":      txt_col("Price As of Date",    width="medium"),
                "Price on the Date (₹)": num_col("Price on the Date",   format="₹%.2f"),
                "52W Low (₹)":           num_col("52W Low (₹)",         format="₹%.2f"),
                "Price − 52W Low":       num_col("Price − 52W Low",     format="%+.2f"),
                "% vs 52W Low":          num_col("% vs 52W Low",        format="%+.2f%%"),
                "3Y Avg Price (₹)":      num_col("3Y Avg Price (₹)",    format="₹%.2f"),
                "5Y Avg Price (₹)":      num_col("5Y Avg Price (₹)",    format="₹%.2f"),
                "Price − 3Y Avg":        num_col("Price − 3Y Avg",      format="%+.2f"),
                "% vs 3Y Avg":           num_col("% vs 3Y Avg",         format="%+.2f%%"),
                "Price − 5Y Avg":        num_col("Price − 5Y Avg",      format="%+.2f"),
                "% vs 5Y Avg":           num_col("% vs 5Y Avg",         format="%+.2f%%"),
            },
        )
    else:
        st.info("No data to display. Scan some symbols first.")

    if errors:
        with st.expander(f"⚠️ {len(errors)} symbol(s) could not be fetched"):
            for d in errors:
                st.markdown(f"- **{d.symbol}**: {d.error}")


def _render_eff():
    _auto_restore_scan("eff_data", _load_eff_session, "eff")

    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Long-term analysis — 52W Low, 3-Year &amp; 5-Year average prices vs Current Price · Data via NSE India (nsepython) · 5-Year history via Yahoo Finance</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_eff", False):
        st.session_state["eff_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default("eff_ref_date", "eff_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Prices and averages are calculated as of this date. Weekends / market holidays automatically fall back to the previous trading day.",
            key="eff_date_picker",
        )
        st.session_state.eff_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "ETF/Stock symbols",
            placeholder="Single symbol:  NIFTYBEES\nMultiple:  NIFTYBEES, BANKBEES, GOLDBEES\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="eff_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", width='stretch', key="eff_scan_m")
        with c2:
            st.caption("Use NSE symbols. Current price via NSE India · 5-year history via Yahoo Finance.")
        if scan_btn and txt.strip():
            st.session_state["_eff_pending_scan_name"] = f"Eshwarana Fruit Forest — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="eff_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", width='stretch', key="eff_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["NIFTYBEES", "BANKBEES", "GOLDBEES", "JUNIORBEES", "ITBEES"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_eff.csv", "text/csv", key="eff_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_eff_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_eff_pending_scan_name", "Eshwarana Fruit Forest")
        st.markdown(
            f"**Fetching Eshwarana Fruit Forest data for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_eff_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True)

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get("eff_do_refresh"):
        st.session_state.eff_do_refresh = False
        syms = st.session_state.get("eff_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get("eff_data", [])]
        if syms:
            scan_name = st.session_state.get("eff_active_scan_name") or "Eshwarana Fruit Forest Refresh"
            st.markdown(f"**Refreshing Eshwarana Fruit Forest data for {len(syms)} symbol(s)…**")
            _do_eff_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True)

    # ── Render results ────────────────────────────────────────────────────────
    data = st.session_state.get("eff_data", [])
    if not data:
        return

    valid      = [d for d in data if not d.error]
    fetched_at = st.session_state.get("eff_last_fetched_at")
    all_dates  = [d.ref_date for d in valid if d.ref_date]
    if all_dates:
        latest_ref = max(all_dates)
    else:
        latest_ref = "—"

    _eff_sn = st.session_state.get("eff_active_scan_name", "")
    _eff_sn_d = _eff_sn.rsplit(".", 1)[0] if _eff_sn and "." in _eff_sn else _eff_sn
    if _eff_sn_d:
        _esc1, _ = st.columns([1, 2])
        _esc1.metric("📁 Data Source", _eff_sn_d)
    # Summary metrics
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Symbols Scanned", len(data))
    c2.metric("Trading Day",     latest_ref, help=f"Trading day used for analysis: {latest_ref}")
    c3.metric("Loaded OK",       len(valid))
    if fetched_at:
        c4.metric("Last Fetched", (_fmt_ts(fetched_at) if fetched_at else "—"))

    # Refresh + Live buttons
    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", width='stretch', key="save_eff_btn",
                     help="Save current results to your account"):
            if st.session_state.get("eff_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get("eff_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state.eff_data]
                _save_scan(_u, _n, _d, scan_type="eff")
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", width='stretch', key="eff_refresh_btn"):
            st.session_state.eff_do_refresh = True
            st.rerun()
    with rb3:
        _live_btn("eff", "eff_do_refresh", "eff_live_btn")
    with rb4:
        if _is_market_open():
            st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
        else:
            ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
            st.info(
                f"⏸ Market closed ({ist_now}). "
                "Live / Refresh fetches the latest official NSE close price."
            )

    st.markdown("---")
    _render_eff_table(data)


def _render_eff_table(data: list) -> None:
    """Main Eshwarana Fruit Forest table + 3 ranked sections (top-3 table + card expander)."""
    dark    = st.session_state.get("dark_mode", False)
    valid   = [d for d in data if not d.error]
    errors  = [d for d in data if d.error]

    # ── Helper: render top-3 table + collapsible best-pick cards ───────────
    def _rank_section(title: str, metric_key: str, diff_key: str,
                      pct_col: str, ref_col: str, ref_label: str,
                      ref_name: str, expanded: bool = True) -> None:
        ranked_all = sorted(
            [d for d in valid if getattr(d, metric_key) is not None],
            key=lambda x: getattr(x, metric_key),
        )
        if len(ranked_all) < 2:
            return

        top3 = ranked_all[:3]
        top2 = ranked_all[:2]

        # ── Top 3 table (shown directly, before Filter & Sort) ───────────────
        st.markdown(f"**{title}**")
        sug_rows = [
            {
                "Rank":           i + 1,
                pct_col:          getattr(top3[i], metric_key),
                "Symbol":         top3[i].symbol,
                "Company Name":   top3[i].company_name or top3[i].symbol,
                ref_label:        getattr(top3[i], ref_col),
                "Current Price":  top3[i].current_price,
                "Prev Close":     top3[i].prev_close if top3[i].prev_close is not None else float("nan"),
                "% Day Change":   (
                    round((top3[i].current_price - top3[i].prev_close) / top3[i].prev_close * 100, 2)
                    if (top3[i].current_price and top3[i].prev_close) else float("nan")
                ),
            }
            for i in range(len(top3))
        ]
        sdf = pd.DataFrame(sug_rows)
        for _c in ["Prev Close", "% Day Change", "Current Price"]:
            if _c in sdf.columns:
                sdf[_c] = pd.to_numeric(sdf[_c], errors="coerce")

        def _color_pct_day(col):
            return [
                f"color: {'#dc2626' if (pd.notna(v) and v < 0) else '#16a34a'}; font-weight: 700"
                if pd.notna(v) else ""
                for v in col
            ]

        styled_sdf = (
            sdf.style
            .format({
                pct_col:          "{:+.2f}%",
                ref_label:        lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Current Price":  lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "Prev Close":     lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                "% Day Change":   lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
            }, na_rep="—")
            .apply(_color_pct_day, subset=["% Day Change"])
        )
        st.dataframe(styled_sdf, hide_index=True, use_container_width=True)

        # ── Collapsible: highlight cards only (no table) ─────────────────────
        with st.expander("💡 Best Value Pick Cards", expanded=expanded):
            st.markdown(
                "<p style='color:gray;font-size:0.85rem;margin-bottom:0.8rem;'>"
                "Top 2 symbols trading furthest <b>below</b> their reference price — "
                "ranked by largest negative % gap (Rank 1 = best value pick). "
                "Negative % = below reference · Positive % = above reference.</p>",
                unsafe_allow_html=True,
            )
            highlight_colors = [
                ("#16a34a", "#f0fdf4", "#052e16", "#14532d", "#bbf7d0", "#15803d", "#86efac"),
                ("#2563eb", "#eff6ff", "#172554", "#1e3a5f", "#bfdbfe", "#1d4ed8", "#93c5fd"),
            ]
            for i, d in enumerate(top2):
                pct      = getattr(d, metric_key) or 0
                ref_val  = getattr(d, ref_col)
                diff_val = getattr(d, diff_key)
                brd, bg_l, bg_d, txt_l, txt_d, lbl_l, lbl_d = highlight_colors[i]
                bg   = bg_d  if dark else bg_l
                txt  = txt_d if dark else txt_l
                lbl  = lbl_d if dark else lbl_l
                medal_lbl = "🥇 BEST VALUE PICK #1" if i == 0 else "🥈 BEST VALUE PICK #2"
                pct_color = "#dc2626" if pct < 0 else "#166534"
                diff_str  = f"{diff_val:+.2f}" if diff_val is not None else "—"
                ref_str   = f"₹{ref_val:,.2f}" if ref_val else "—"
                ts_str    = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
                st.markdown(f"""
<div style="background:{bg};border:2px solid {brd};border-radius:12px;
            padding:1rem 1.4rem;margin-bottom:0.8rem;">
  <div style="font-size:1.1rem;font-weight:800;color:{brd};margin-bottom:0.5rem;">
    {medal_lbl} — Most Below {ref_name}
  </div>
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.8rem;">
    <div>
      <div style="font-size:1.5rem;font-weight:800;color:{brd};">{d.symbol}</div>
      <div style="font-size:0.9rem;color:{txt};">{d.company_name or d.symbol}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.6rem;font-weight:800;color:{pct_color};">{pct:+.2f}%</div>
      <div style="font-size:0.85rem;color:{lbl};">
        Price ₹{d.current_price:,.2f} &nbsp;·&nbsp; {ref_name} {ref_str}
        &nbsp;·&nbsp; Diff {diff_str} &nbsp;·&nbsp; {ts_str}
      </div>
    </div>
  </div>
  <div style="display:flex;gap:0.5rem;margin-top:0.75rem;padding-top:0.65rem;border-top:1px solid {brd}40;">
    <a href="https://www.tradingview.com/chart/?symbol=NSE:{d.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      📈 TradingView
    </a>
    <a href="https://www.nseindia.in/get-quotes/equity?symbol={d.symbol}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{brd};background:rgba(255,255,255,0.4);border:1px solid {brd};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      🏛️ NSE
    </a>
  </div>
</div>
""", unsafe_allow_html=True)

    # ── Section 1: Ranked by % vs 52W Low ────────────────────────────────────
    _rank_section(
        title="💡 Top 3 — Most Below 52-Week Low",
        metric_key="pct_vs_52w_low",
        diff_key="diff_52w_low",
        pct_col="% vs 52W Low",
        ref_col="week52_low",
        ref_label="52W Low (₹)",
        ref_name="52-Week Low",
        expanded=True,
    )

    # ── Section 2: Ranked by % vs 3Y Avg ─────────────────────────────────────
    _rank_section(
        title="💡 Top 3 — Most Below 3-Year Average",
        metric_key="pct_vs_3y",
        diff_key="diff_3y",
        pct_col="% vs 3Y Avg",
        ref_col="avg_price_3y",
        ref_label="3Y Avg (₹)",
        ref_name="3-Year Average",
        expanded=False,
    )

    # ── Section 3: Ranked by % vs 5Y Avg ─────────────────────────────────────
    _rank_section(
        title="💡 Top 3 — Most Below 5-Year Average",
        metric_key="pct_vs_5y",
        diff_key="diff_5y",
        pct_col="% vs 5Y Avg",
        ref_col="avg_price_5y",
        ref_label="5Y Avg (₹)",
        ref_name="5-Year Average",
        expanded=False,
    )

    if valid:
        st.markdown("---")

    # ── Main data table ───────────────────────────────────────────────────────
    rows = []
    for d in valid:
        price_as_of = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
        rows.append({
            "Symbol":                     d.symbol,
            "Company Name":               d.company_name or d.symbol,
            "Current Price (₹)":          d.current_price,
            "Price As of Date":           price_as_of,
            "Price on the Date (₹)":      d.price_on_date,
            "52W Low (₹)":                d.week52_low,
            "Price − 52W Low":            d.diff_52w_low,
            "% vs 52W Low":               d.pct_vs_52w_low,
            "3Y Avg Price (₹)":           d.avg_price_3y,
            "5Y Avg Price (₹)":           d.avg_price_5y,
            "Price − 3Y Avg":             d.diff_3y,
            "% vs 3Y Avg":                d.pct_vs_3y,
            "Price − 5Y Avg":             d.diff_5y,
            "% vs 5Y Avg":                d.pct_vs_5y,
        })

    if rows:
        df = pd.DataFrame(rows)
        df = _df_filter_sort(df, "eff")
        num_col = st.column_config.NumberColumn
        txt_col = st.column_config.TextColumn

        ec1, ec2, *_ = st.columns([1, 1, 4])
        with ec1:
            st.download_button(
                "📥 CSV", df.to_csv(index=False).encode(),
                f"eff_{_now_ist().strftime('%Y%m%d_%H%M')}.csv", "text/csv",
                key="eff_csv_dl",
            )
        with ec2:
            try:
                import io
                buf = io.BytesIO()
                df.to_excel(buf, index=False, engine="openpyxl")
                st.download_button("📥 Excel", buf.getvalue(),
                                   f"eff_{_now_ist().strftime('%Y%m%d_%H%M')}.xlsx",
                                   key="eff_xls_dl")
            except Exception:
                pass

        st.dataframe(
            df, hide_index=True, width='stretch',
            column_config={
                "Symbol":                txt_col("Symbol",              width="small"),
                "Company Name":          txt_col("Company Name",        width="large"),
                "Current Price (₹)":     num_col("Current Price (₹)",   format="₹%.2f"),
                "Price As of Date":      txt_col("Price As of Date",    width="medium"),
                "Price on the Date (₹)": num_col("Price on the Date",   format="₹%.2f"),
                "52W Low (₹)":           num_col("52W Low (₹)",         format="₹%.2f"),
                "Price − 52W Low":       num_col("Price − 52W Low",     format="%+.2f"),
                "% vs 52W Low":          num_col("% vs 52W Low",        format="%+.2f%%"),
                "3Y Avg Price (₹)":      num_col("3Y Avg Price (₹)",    format="₹%.2f"),
                "5Y Avg Price (₹)":      num_col("5Y Avg Price (₹)",    format="₹%.2f"),
                "Price − 3Y Avg":        num_col("Price − 3Y Avg",      format="%+.2f"),
                "% vs 3Y Avg":           num_col("% vs 3Y Avg",         format="%+.2f%%"),
                "Price − 5Y Avg":        num_col("Price − 5Y Avg",      format="%+.2f"),
                "% vs 5Y Avg":           num_col("% vs 5Y Avg",         format="%+.2f%%"),
            },
        )
    else:
        st.info("No data to display. Scan some symbols first.")

    if errors:
        with st.expander(f"⚠️ {len(errors)} symbol(s) could not be fetched"):
            for d in errors:
                st.markdown(f"- **{d.symbol}**: {d.error}")


# ── Admin Panel ───────────────────────────────────────────────────────────────

def render_admin():
    st.markdown("## ⚙️ Admin Panel")
    t_users, t_cache = st.tabs(["👥 User Management", "🗄️ Cache"])

    with t_users:
        st.markdown("### ➕ Add User")
        with st.form("add_user_form"):
            new_phone = st.text_input("Mobile Number", placeholder="+91XXXXXXXXXX")
            is_admin  = st.checkbox("Grant admin access")
            if st.form_submit_button("Add User", type="primary"):
                if not new_phone.strip():
                    st.error("Phone number is required.")
                else:
                    try:
                        db.add_user(new_phone.strip(), is_admin=is_admin)
                        st.success(f"✅ User {new_phone.strip()} added.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"❌ {exc}")

        st.markdown("### 👥 Existing Users")
        users = db.list_users()
        if users:
            for u in users:
                col_info, col_del = st.columns([5, 1])
                with col_info:
                    admin_badge = " 🔑 Admin" if u.get("is_admin") else ""
                    st.markdown(f"**{u['phone_number']}**{admin_badge}")
                with col_del:
                    if st.button("🗑", key=f"adm_del_{u['phone_number']}", help="Delete user"):
                        db.delete_user(u["phone_number"])
                        st.rerun()
        else:
            st.info("No users registered yet.")

    with t_cache:
        st.markdown("### 🗄️ Cache Status")
        cache_size = cache_manager.size()
        st.metric("Cached Symbols", cache_size)
        col1, col2 = st.columns(2)
        with col1:
            if st.button("🗑 Clear Memory Cache", width='stretch'):
                cache_manager.clear_all()
                st.success("Memory cache cleared.")
        with col2:
            if st.button("🗑 Clear DB Cache", width='stretch'):
                cleared = db.clear_cache()
                st.success(f"Cleared {cleared} cached entries from database.")


# ── GURU ETF Strategy ──────────────────────────────────────────────────────────

def render_etf_strategy():
    tab_etf_dma, tab_etf_dma_h, tab_etf_magic_sip, tab_etf_magic_h = st.tabs(
        ["📊 20DMA ETF SHOP DAILY", "📂 20 DMA ETF Holdings", "✨ ETF magic SIP", "📂 ETF Magic Holdings"]
    )
    with tab_etf_dma:
        _render_etf_dma_tab()
    with tab_etf_dma_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your 20 DMA ETF positions — add BUY entries and record SELL "
            "transactions. Live NSE prices are fetched automatically for open positions.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab("etf_20dma_equity", wrap_transactions=True)
    with tab_etf_magic_sip:
        _render_etf_magic_sip_tab()
    with tab_etf_magic_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your ETF Magic SIP positions — add BUY entries and record SELL "
            "transactions. Live NSE prices are fetched automatically for open positions.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab("etf_magic_equity", wrap_transactions=True)


def render_reverse_db():
    """GURU Reverse BOX Strategy: a duplicate of the first two GURU ETF Strategy tabs (the 20DMA ETF scan and
    its holdings) with its own scans, holdings and state."""
    tab_scan, tab_hold = st.tabs(["📊 GURU Reverse BOX Scan", "📂 GURU Reverse BOX Holdings"])
    with tab_scan:
        _render_etf_dma_tab(prefix="reverse_db", scan_type="reverse_db", label="GURU Reverse BOX")
    with tab_hold:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your GURU Reverse BOX positions — add BUY entries and record SELL "
            "transactions. Live NSE prices are fetched automatically for open positions.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab("reverse_db_equity", wrap_transactions=True)


def _load_etf_magic_sip_session(session: dict) -> None:
    raw = json.loads(session["results_json"])
    results = raw if isinstance(raw, list) else []
    st.session_state.etf_magic_sip_data = results
    st.session_state.etf_magic_sip_active_scan_name = session["scan_name"]
    st.session_state.etf_magic_sip_last_fetched_at = None
    for row in results:
        symbol = row.get("symbol")
        if symbol:
            st.session_state[f"etf_magic_sip_monthly_{symbol}"] = float(
                row.get("monthly_investment") or 0
            )


def _save_etf_magic_sip_scan(user_phone: str, scan_name: str, results: list) -> None:
    """Keep SIP amounts private while sharing the admin's default scan data."""
    scan_type = "etf_magic_sip"
    db.save_scan_session(user_phone, scan_name, results, scan_type=scan_type)
    if st.session_state.get("user", {}).get("is_admin"):
        shared_results = [
            {**row, "monthly_investment": 0.0}
            for row in results
        ]
        db.save_scan_session(
            _SHARED_PHONE,
            _SHARED_SCAN_NAME,
            shared_results,
            scan_type=scan_type,
        )


def _do_etf_magic_sip_fetch(records: list, scan_name: str,
                            save_to_history: bool = True) -> None:
    import math

    from src.data.etf_magic_sip import calculate_srtv, sort_etf_magic_sip_rows
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher

    symbols = [str(record["symbol"]).strip().upper() for record in records]
    symbols = list(dict.fromkeys(symbol for symbol in symbols if symbol))
    records_by_symbol = {str(record["symbol"]).strip().upper(): record for record in records}
    fetcher = ETFMagicSIPFetcher()
    fetched: dict[str, dict] = {}
    progress = st.empty()
    progress.progress(0, text=f"Loading 124-day NSE history for {len(symbols)} ETF(s)…")
    # The official NSE history of every ETF in ONE MCP session (split / bonus adjusted, one row per session): the very same
    # data GURU ETF SHOP uses, so both tabs show the same 124 DMA. nsepython / Yahoo remain the per-symbol fallback.
    try:
        from src.data import nse_mcp as _mcp
        official_hist = _mcp.fetch_history_ohlc(symbols, _today_ist(), days=300)
    except Exception:
        official_hist = {}

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(symbols)))) as executor:
        futures = {
            executor.submit(
                fetcher.fetch,
                symbol,
                date.today(),
                str(records_by_symbol[symbol].get("company_code") or ""),
                official_hist.get(symbol),
            ): symbol
            for symbol in symbols
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            symbol = futures[future]
            try:
                fetched[symbol] = future.result()
            except Exception as exc:
                fetched[symbol] = {
                    "symbol": symbol,
                    "dma124": None,
                    "history_close": None,
                    "history_prev_close": None,
                    "company_code": str(
                        records_by_symbol[symbol].get("company_code") or ""
                    ),
                    "history_source": "",
                    "ref_date": "",
                    "error": f"History fetch failed: {exc}",
                }
            progress.progress(
                completed / len(symbols),
                text=f"Loading 124-day NSE history… {completed} / {len(symbols)}",
            )
    progress.empty()

    try:
        nse_prices = _fetch_nse_live_prices_bulk(symbols)
    except Exception as exc:
        nse_prices = {}
        st.warning(f"Could not load live NSE quotes: {exc}")

    results = []
    for symbol in symbols:
        source_row = records_by_symbol[symbol]
        history_row = fetched[symbol]
        quote = nse_prices.get(symbol) or {}
        history_close = history_row.get("history_close")
        try:
            quote_price = float(quote.get("price"))
            nse_price = (
                round(quote_price, 2)
                if math.isfinite(quote_price) and quote_price > 0
                else None
            )
        except (TypeError, ValueError):
            nse_price = None
        try:
            current_price = float(nse_price or history_close)
            current_price = (
                round(current_price, 2)
                if math.isfinite(current_price) and current_price > 0
                else None
            )
        except (TypeError, ValueError):
            current_price = None
        try:
            prev_close = float(quote.get("prev_close") or history_row.get("history_prev_close"))
            prev_close = (
                round(prev_close, 2)
                if math.isfinite(prev_close) and prev_close > 0
                else None
            )
        except (TypeError, ValueError):
            prev_close = None
        errors = []
        if history_row.get("error"):
            errors.append(history_row["error"])
        if current_price is None:
            errors.append("No current NSE price or historical close is available.")

        pct_change = (
            round((current_price - prev_close) / prev_close * 100, 2)
            if current_price is not None and prev_close is not None and prev_close > 0
            else None
        )
        srtv = calculate_srtv(current_price, history_row.get("dma124"))
        results.append({
            "number": source_row.get("number") or len(results) + 1,
            "symbol": symbol,
            "company_code": (
                str(source_row.get("company_code") or "").strip()
                or history_row.get("company_code", "")
            ),
            "current_price": current_price,
            "prev_close": prev_close,
            "pct_prev_close_change": pct_change,
            "dma124": history_row.get("dma124"),
            "srtv": srtv,
            "monthly_investment": float(source_row.get("monthly_investment") or 0),
            "ref_date": history_row.get("ref_date", ""),
            "history_source": history_row.get("history_source", ""),
            "price_source": (
                "NSE quote" if nse_price is not None
                else history_row.get("history_source", "Unavailable")
            ),
            "nse_live_time": quote.get("time", ""),
            "error": "; ".join(errors) or None,
        })

    results = sort_etf_magic_sip_rows(results)
    st.session_state.etf_magic_sip_data = results
    st.session_state.etf_magic_sip_last_fetched_at = _now_ist()
    st.session_state.etf_magic_sip_active_scan_name = scan_name

    if save_to_history:
        user = st.session_state.get("user")
        if user:
            _save_etf_magic_sip_scan(
                user["phone_number"],
                scan_name,
                results,
            )
        else:
            st.warning("Sign in to save ETF Magic SIP scan history.")


def _render_etf_magic_sip_tab() -> None:
    from src.data.etf_magic_sip import (
        make_etf_magic_sip_rows,
        parse_etf_magic_sip_upload,
        srtv_text_style,
    )

    _auto_restore_scan(
        "etf_magic_sip_data",
        _load_etf_magic_sip_session,
        "etf_magic_sip",
    )
    st.markdown(
        "Scan your ETF watchlist against its 124-session average. "
        "SRTV is current price ÷ 124 DMA; lower values appear first."
    )
    st.caption(
        "NSE prices and history are used where available; Yahoo Finance is the "
        "historical fallback. Green: SRTV < 1.00 · Red: SRTV > 1.20."
    )

    manual_tab, file_tab = st.tabs(["Enter symbols", "Upload Excel / file"])
    scan_records: list[dict] = []
    with manual_tab:
        text = st.text_area(
            "ETF symbols",
            placeholder="NIFTYBEES, BANKBEES, GOLDBEES",
            height=100,
            key="etf_magic_sip_manual_input",
        )
        scan_manual = st.button(
            "Scan symbols",
            type="primary",
            key="etf_magic_sip_scan_manual",
        )
        if scan_manual and text.strip():
            scan_records = make_etf_magic_sip_rows(_parser.parse_text_input(text))
            if scan_records:
                st.session_state["_etf_magic_sip_pending_name"] = (
                    f"ETF magic SIP — {_now_ist().strftime('%d %b %H:%M')}"
                )
            else:
                st.warning("No valid ETF symbols were found.")

    with file_tab:
        uploaded_file = st.file_uploader(
            "Upload Excel, CSV, or TXT",
            type=["xlsx", "xls", "csv", "txt"],
            key="etf_magic_sip_file_uploader",
        )
        upload_col, sample_col = st.columns([1, 1])
        with upload_col:
            scan_file = st.button(
                "Scan uploaded file",
                type="primary",
                key="etf_magic_sip_scan_file",
            )
        with sample_col:
            sample = pd.DataFrame({
                "Number": [1, 2, 3],
                "Symbol": ["NIFTYBEES", "BANKBEES", "GOLDBEES"],
                "Company Code": ["", "", ""],
            })
            st.download_button(
                "Download sample",
                sample.to_csv(index=False).encode(),
                "etf_magic_sip_sample.csv",
                "text/csv",
                key="etf_magic_sip_sample_download",
            )
        st.caption(
            "Use Number, Symbol, and Company Code columns. Existing company "
            "codes are kept; NSE ISIN is used when the code is missing. "
            "A newly chosen file is scanned automatically."
        )
        # A newly chosen file is scanned straight away (once per distinct file); the button scans the same file again.
        _sig_key = "etf_magic_sip_uploaded_sig"
        _sig = (uploaded_file.name, uploaded_file.size) if uploaded_file is not None else None
        _new_upload = _sig is not None and st.session_state.get(_sig_key) != _sig
        if _sig is None:
            st.session_state.pop(_sig_key, None)
        if uploaded_file is not None and (scan_file or _new_upload):
            st.session_state[_sig_key] = _sig
            try:
                scan_records = parse_etf_magic_sip_upload(uploaded_file)
                st.session_state["_etf_magic_sip_pending_name"] = uploaded_file.name
            except ValueError as exc:
                st.error(str(exc))

    if scan_records:
        scan_name = st.session_state.pop(
            "_etf_magic_sip_pending_name", "ETF magic SIP"
        )
        _do_etf_magic_sip_fetch(scan_records, scan_name, save_to_history=True)
    elif st.session_state.pop("etf_magic_sip_do_refresh", False):
        records = [
            {
                "number": row.get("number"),
                "symbol": row.get("symbol"),
                "company_code": row.get("company_code", ""),
            }
            for row in st.session_state.get("etf_magic_sip_data", [])
        ]
        if records:
            _do_etf_magic_sip_fetch(
                records,
                st.session_state.get("etf_magic_sip_active_scan_name")
                or "ETF magic SIP refresh",
                save_to_history=True,
            )

    data = st.session_state.get("etf_magic_sip_data", [])
    if not data:
        return

    c1, c2, c3 = st.columns(3)
    c1.metric("ETFs scanned", len(data))
    c2.metric("Loaded with 124 DMA", sum(row.get("dma124") is not None for row in data))
    fetched_at = st.session_state.get("etf_magic_sip_last_fetched_at")
    c3.metric(
        "Last fetched",
        fetched_at.strftime("%d %b %H:%M") if fetched_at else "Saved scan",
    )

    action_col, refresh_col = st.columns(2)
    with action_col:
        save_scan = st.button(
            "💾 Save scan",
            key="etf_magic_sip_save",
        )
    with refresh_col:
        if st.button("🔄 Refresh prices and 124 DMA", key="etf_magic_sip_refresh"):
            st.session_state.etf_magic_sip_do_refresh = True
            st.rerun()

    if save_scan:
        scan_name = (
            st.session_state.get("etf_magic_sip_active_scan_name")
            or "ETF magic SIP"
        )
        user = st.session_state.get("user")
        if user:
            _save_etf_magic_sip_scan(
                user["phone_number"],
                scan_name,
                data,
            )
            st.success("ETF Magic SIP scan saved.")
        else:
            st.error("Sign in before saving scan results.")

    # ── Top 3 Suggestions + Best Value ETF Pick Cards ──────────────────────────
    dark = st.session_state.get("dark_mode", False)
    valid_sip = [row for row in data if row.get("srtv") is not None and row.get("current_price")]
    if valid_sip:
        ranked_srtv = sorted(valid_sip, key=lambda x: float(x.get("srtv") or 999))
        top5_sip = ranked_srtv[:5]
        top3_sip_cards = ranked_srtv[:5]            # one card per table row (was 3 cards under a 5-row table)

        if len(ranked_srtv) >= 2:
            st.markdown("**💡 Top 5 Suggestions — Best Value ETF Picks (Most Below 124 DMA)**")
            sug_rows = []
            for i, row in enumerate(top5_sip):
                sug_rows.append({
                    "Rank":          i + 1,
                    "SRTV":          float(row.get("srtv") or 0),
                    "Symbol":        row.get("symbol"),
                    "Company":       row.get("company_code") or row.get("symbol"),
                    "Current Price": float(row.get("current_price") or 0),
                    "Prev Close":    float(row.get("prev_close")) if row.get("prev_close") else float("nan"),
                    "% Day Change":  float(row.get("pct_prev_close_change")) if row.get("pct_prev_close_change") else float("nan"),
                })
            sdf_sip = pd.DataFrame(sug_rows)
            for _c in ["Prev Close", "% Day Change", "Current Price", "SRTV"]:
                if _c in sdf_sip.columns:
                    sdf_sip[_c] = pd.to_numeric(sdf_sip[_c], errors="coerce")

            def _sip_color_pct_day(col):
                return [
                    f"color: {'#dc2626' if (pd.notna(v) and v < 0) else '#16a34a'}; font-weight: 700"
                    if pd.notna(v) else ""
                    for v in col
                ]

            styled_sdf_sip = (
                sdf_sip.style
                .format({
                    "SRTV":          "{:.4f}",
                    "Current Price": "₹{:.2f}",
                    "Prev Close":    lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
                    "% Day Change":  lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
                }, na_rep="—")
                .apply(_sip_color_pct_day, subset=["% Day Change"])
            )
            st.dataframe(styled_sdf_sip, hide_index=True, use_container_width=True)

            with st.expander("💡 Best Value ETF Pick Cards (Most Below 124 DMA)", expanded=True):
                st.markdown(
                    "<p style='color:gray;font-size:0.85rem;margin-bottom:0.8rem;'>"
                    "ETFs trading furthest <b>below</b> their 124-day moving average — "
                    "ranked by SRTV (lowest = best value), indicating the best potential for a mean-reversion bounce.</p>",
                    unsafe_allow_html=True,
                )
                for _rank, _row in enumerate(top3_sip_cards, start=1):
                    _srtv_v  = float(_row.get("srtv") or 1)
                    _dma124  = float(_row.get("dma124") or 0)
                    _price_v = float(_row.get("current_price") or 0)
                    _diff_v  = round(_price_v - _dma124, 2)
                    srtv_color = "#16a34a" if _srtv_v < 1 else "#dc2626"
                    diff_sign  = "+" if _diff_v >= 0 else ""
                    medal      = _PICK_MEDALS[_rank - 1]
                    card_bg    = "#161b22" if dark else "#ffffff"
                    border_c   = "#30363d" if dark else "#dde3ec"
                    val_c      = "#c9d1d9" if dark else "#111827"
                    label_c    = "#8b949e" if dark else "#6b7280"
                    _sym_v     = _row.get("symbol", "")
                    _comp_v    = _row.get("company_code") or _sym_v
                    st.markdown(f"""
                    <div style="background:{card_bg};border:1px solid {border_c};border-radius:12px;
                                padding:0.9rem 1.2rem;margin-bottom:0.5rem;">
                      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.5rem;">
                        <div style="display:flex;align-items:center;gap:0.8rem;">
                          <span style="font-size:1.5rem;">{medal}</span>
                          <div>
                            <div style="font-size:1rem;font-weight:700;color:{val_c};">{_sym_v}</div>
                            <div style="font-size:0.8rem;color:{label_c};">{_comp_v}</div>
                            <div style="display:flex;gap:0.35rem;margin-top:0.25rem;">
                              <a href="https://www.tradingview.com/chart/?symbol=NSE:{_sym_v}" target="_blank"
                                 style="font-size:0.72rem;font-weight:600;color:#2563eb;text-decoration:none;
                                        background:rgba(37,99,235,0.08);border:1px solid #bfdbfe;
                                        border-radius:4px;padding:0.1rem 0.4rem;">📈 TradingView</a>
                              <a href="https://www.nseindia.in/get-quotes/equity?symbol={_sym_v}" target="_blank"
                                 style="font-size:0.72rem;font-weight:600;color:#2563eb;text-decoration:none;
                                        background:rgba(37,99,235,0.08);border:1px solid #bfdbfe;
                                        border-radius:4px;padding:0.1rem 0.4rem;">🏛️ NSE</a>
                            </div>
                          </div>
                        </div>
                        <div style="text-align:right;">
                          <div style="font-size:1.3rem;font-weight:700;color:{srtv_color};">
                            SRTV {_srtv_v:.4f}
                          </div>
                          <div style="font-size:0.8rem;color:{label_c};">
                            ₹{_price_v:,.2f} &nbsp;·&nbsp; 124 DMA ₹{_dma124:,.2f}
                            &nbsp;·&nbsp; Diff {diff_sign}{_diff_v:.2f}
                          </div>
                        </div>
                      </div>
                    </div>
                    """, unsafe_allow_html=True)

        # ── MUST BUY card ─────────────────────────────────────────────────────
        if ranked_srtv:
            best_sip  = ranked_srtv[0]
            _bs_srtv  = float(best_sip.get("srtv") or 1)
            _bs_pct   = round((_bs_srtv - 1) * 100, 2)
            if _bs_pct < 0:
                _bs_price  = float(best_sip.get("current_price") or 0)
                _bs_dma124 = float(best_sip.get("dma124") or 0)
                _bs_diff   = round(_bs_price - _bs_dma124, 2)
                _bs_sym    = best_sip.get("symbol", "")
                _bs_comp   = best_sip.get("company_code") or _bs_sym
                mb_bg     = "#052e16" if dark else "#f0fdf4"
                mb_border = "#16a34a"
                mb_text   = "#bbf7d0" if dark else "#14532d"
                mb_label  = "#86efac" if dark else "#15803d"
                st.markdown(
                    f"""
<div style="background:{mb_bg};border:2px solid {mb_border};border-radius:12px;
            padding:1rem 1.4rem;margin-bottom:1rem;">
  <div style="font-size:1.3rem;font-weight:800;color:{mb_border};margin-bottom:0.5rem;">
    🥇 MUST BUY — Best Value ETF Pick (Most Below 124 DMA)
  </div>
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.8rem;">
    <div>
      <div style="font-size:1.5rem;font-weight:800;color:{mb_border};">{_bs_sym}</div>
      <div style="font-size:0.9rem;color:{mb_text};">{_bs_comp}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.6rem;font-weight:800;color:#dc2626;">SRTV {_bs_srtv:.4f}</div>
      <div style="font-size:0.85rem;color:{mb_label};">
        Price ₹{_bs_price:,.2f} &nbsp;·&nbsp; 124 DMA ₹{_bs_dma124:,.2f}
        &nbsp;·&nbsp; Diff {_bs_diff:+.2f}
      </div>
    </div>
  </div>
  <div style="display:flex;gap:0.5rem;margin-top:0.75rem;padding-top:0.65rem;border-top:1px solid {mb_border}40;">
    <a href="https://www.tradingview.com/chart/?symbol=NSE:{_bs_sym}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{mb_border};background:rgba(255,255,255,0.4);border:1px solid {mb_border};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      📈 TradingView
    </a>
    <a href="https://www.nseindia.in/get-quotes/equity?symbol={_bs_sym}" target="_blank"
       style="display:inline-flex;align-items:center;gap:0.3rem;font-size:0.78rem;font-weight:600;
              color:{mb_border};background:rgba(255,255,255,0.4);border:1px solid {mb_border};
              border-radius:6px;padding:0.25rem 0.7rem;text-decoration:none;">
      🏛️ NSE
    </a>
  </div>
</div>
""",
                    unsafe_allow_html=True,
                )

    display_rows = [
        {
            "Number": row.get("number"),
            "Symbol": row.get("symbol"),
            "Company code": row.get("company_code") or "—",
            "Current price": row.get("current_price"),
            "Previous close": row.get("prev_close"),
            "% prev close change": row.get("pct_prev_close_change"),
            "124 DMA price": row.get("dma124"),
            "SRTV": row.get("srtv"),
        }
        for row in data
    ]
    table = pd.DataFrame(display_rows)
    for column in (
        "Current price",
        "Previous close",
        "% prev close change",
        "124 DMA price",
        "SRTV",
    ):
        table[column] = pd.to_numeric(table[column], errors="coerce")
    table = table.sort_values("SRTV", ascending=True, na_position="last").reset_index(drop=True)
    styled_table = table.style.map(srtv_text_style, subset=["SRTV"])
    st.dataframe(
        styled_table,
        column_config={
            "Current price": st.column_config.NumberColumn(format="₹%.2f"),
            "Previous close": st.column_config.NumberColumn(format="₹%.2f"),
            "% prev close change": st.column_config.NumberColumn(format="%.2f%%"),
            "124 DMA price": st.column_config.NumberColumn(format="₹%.2f"),
            "SRTV": st.column_config.NumberColumn(format="%.2f"),
        },
        hide_index=True,
        alt="ETF Magic SIP scan ranked by current price divided by 124-day average",
    )

    errors = [row for row in data if row.get("error")]
    if errors:
        with st.expander(f"{len(errors)} ETF(s) need attention"):
            for row in errors:
                st.warning(f"{row.get('symbol')}: {row['error']}")


def _render_etf_dma_tab(prefix: str = "etf_dma", scan_type: str = "etf_dma", label: str = "20DMA ETF"):
    _auto_restore_scan(f"{prefix}_data", lambda s: _load_etf_dma_session(s, prefix), scan_type)
    st.markdown(
        "<p style='color:gray;font-size:0.9rem;margin-bottom:0.5rem;'>"
        "20-Day Moving Average analysis for NSE ETFs · Data via NSE India</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop(f"_live_pending_{prefix}", False):
        st.session_state[f"{prefix}_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date  = _ref_date_default(f"{prefix}_ref_date", f"{prefix}_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="20 DMA is calculated as of this date. Weekends / market holidays automatically fall back to the previous trading day.",
            key=f"{prefix}_date_picker",
        )
        st.session_state[f"{prefix}_ref_date"] = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "ETF symbols",
            placeholder="Single ETF:  NIFTYBEES\nMultiple:  NIFTYBEES, BANKBEES, GOLDBEES\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key=f"{prefix}_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key=f"{prefix}_scan_m")
        with c2:
            st.caption("Use NSE ETF symbols. Data fetched from NSE India.")
        if scan_btn and txt.strip():
            st.session_state[f"_{prefix}_pending_scan_name"] = f"{label} — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key=f"{prefix}_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key=f"{prefix}_scan_f")
        with c2:
            sample = pd.DataFrame({"symbol": ["NIFTYBEES", "BANKBEES", "GOLDBEES", "JUNIORBEES", "ITBEES"]})
            st.download_button("📥 Sample", sample.to_csv(index=False).encode(),
                               "sample_etfs.csv", "text/csv", key=f"{prefix}_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state[f"_{prefix}_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop(f"_{prefix}_pending_scan_name", label)
        st.markdown(
            f"**Calculating 20 DMA for {len(symbols)} ETF(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_etf_dma_fetch(symbols, scan_name, ref_date=ref_date_val, save_to_history=True,
                           prefix=prefix, scan_type=scan_type)
        _snap_dates = [r.ref_date for r in st.session_state.get(f"{prefix}_data", [])
                       if r.ref_date and not r.error]
        if _snap_dates:
            from collections import Counter as _Ctr
            from datetime import date as _dp
            _majority_date = _Ctr(_snap_dates).most_common(1)[0][0]
            try:
                _actual = _dp.fromisoformat(_majority_date)
                if _actual != ref_date_val:
                    st.session_state[f"{prefix}_date_picker"] = _actual
                    st.rerun()
            except Exception:
                pass

    # ── Refresh ───────────────────────────────────────────────────────────────
    if st.session_state.get(f"{prefix}_do_refresh"):
        st.session_state[f"{prefix}_do_refresh"] = False
        syms = st.session_state.get(f"{prefix}_last_scan_symbols", [])
        if not syms:
            syms = [d.symbol for d in st.session_state.get(f"{prefix}_data", [])]
        if syms:
            scan_name = st.session_state.get(f"{prefix}_active_scan_name") or f"{label} Refresh"
            st.markdown(f"**Refreshing 20 DMA for {len(syms)} ETF(s)…**")
            _do_etf_dma_fetch(syms, scan_name, ref_date=ref_date_val, save_to_history=True,
                               prefix=prefix, scan_type=scan_type)
            _snap_dates2 = [r.ref_date for r in st.session_state.get(f"{prefix}_data", [])
                            if r.ref_date and not r.error]
            if _snap_dates2:
                from collections import Counter as _Ctr2
                from datetime import date as _dp2
                _majority2 = _Ctr2(_snap_dates2).most_common(1)[0][0]
                try:
                    _actual2 = _dp2.fromisoformat(_majority2)
                    if _actual2 != ref_date_val:
                        st.session_state[f"{prefix}_date_picker"] = _actual2
                        st.rerun()
                except Exception:
                    pass

    # ── Render results ────────────────────────────────────────────────────────
    data = st.session_state.get(f"{prefix}_data", [])
    if not data:
        return

    all_dates = [d.ref_date for d in data if d.ref_date and not d.error]
    if all_dates:
        from collections import Counter
        date_counts = Counter(all_dates)
        latest_ref  = date_counts.most_common(1)[0][0]
    else:
        latest_ref = "—"
    fetched_at = st.session_state.get(f"{prefix}_last_fetched_at")
    valid      = [d for d in data if not d.error]

    _sn = st.session_state.get(f"{prefix}_active_scan_name", "")
    _sn_d = _sn.rsplit(".", 1)[0] if _sn and "." in _sn else _sn
    if _sn_d:
        _dsc1, _ = st.columns([1, 2])
        _dsc1.metric("📁 Data Source", _sn_d)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("ETFs Scanned",  len(data))
    c2.metric("Trading Day",   latest_ref, help=f"Trading day used for analysis: {latest_ref}")
    c3.metric("Loaded OK",     len(valid))
    if fetched_at:
        c4.metric("Last Fetched", (_fmt_ts(fetched_at) if fetched_at else "—"))
    rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
    with rb1:
        if st.button("💾 Save", use_container_width=True, key=f"save_{prefix}_btn",
                     help="Save current results to your account"):
            if st.session_state.get(f"{prefix}_data") and st.session_state.get("user"):
                _u = st.session_state.user["phone_number"]
                _n = st.session_state.get(f"{prefix}_active_scan_name") or "Saved"
                _d = [r.model_dump() for r in st.session_state[f"{prefix}_data"]]
                _save_scan(_u, _n, _d, scan_type=scan_type)
                st.toast("✅ Saved!", icon="💾")
    with rb2:
        if st.button("🔄 Refresh", use_container_width=True, key=f"{prefix}_refresh_btn"):
            st.session_state[f"{prefix}_do_refresh"] = True
            st.rerun()
    with rb3:
        _live_btn(prefix, f"{prefix}_do_refresh", f"{prefix}_live_btn")
    with rb4:
        if _is_market_open():
            st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
        else:
            ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
            st.info(
                f"⏸ Market closed ({ist_now}). "
                "Live / Refresh fetches the latest official NSE close price."
            )

    st.markdown("---")
    _render_etf_dma_table(data, prefix)


_PICK_MEDALS = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]


def _day_change_pct(price, prev):
    """% change on the day, or NaN when either price is missing."""
    try:
        return round((float(price) - float(prev)) / float(prev) * 100, 2) if price and prev else float("nan")
    except (TypeError, ValueError, ZeroDivisionError):
        return float("nan")


def _fmt_pick_date(v) -> str:
    """'2026-12-11' / Timestamp / date -> '11-Dec-2026'; blanks and '—' -> ''."""
    if v is None:
        return ""
    try:
        if hasattr(v, "strftime"):
            return "" if pd.isna(v) else v.strftime("%d-%b-%Y")
        t = str(v).strip()
        return "" if t in ("", "—", "None", "NaT", "nan") else datetime.strptime(t[:10], "%Y-%m-%d").strftime("%d-%b-%Y")
    except (ValueError, TypeError):
        return str(v)


def _render_top_picks(picks: list, *, key: str, title: str, metric_label: str, blurb: str, cards_title: str,
                      must_title: str, dark: bool, n: int = 5, must_buy: bool = True,
                      metric_fmt: str = "{:+.2f}%", metric_caption: str = "") -> None:
    """The "Top 5 suggestions" section used by every current strategy: ONE collapsed section holding the ranked
    table, the pick cards and the top-pick card (Streamlit does not allow an expander inside an expander, so the
    cards sit directly in it).

    `picks` is best-first: dicts with symbol, company, price, prev_close, metric (float), detail (the grey line on the
    card) and optionally extra ({column label: value} shown as extra table columns). The table is row-selectable and
    gets the NSE Chart / TradingView / Screener.in buttons from src/ui/stock_links.py. `must_buy=False` hides the big
    card for the first pick."""
    import html as _html
    picks = [p for p in picks if p.get("metric") is not None and p["metric"] == p["metric"]][:n]
    if not picks:
        return
    extra_labels = list(picks[0].get("extra", {}).keys())
    sdf = pd.DataFrame([{
        "Rank": i + 1,
        metric_label: p["metric"],
        **{k: p.get("extra", {}).get(k) for k in extra_labels},
        "Symbol": p["symbol"],
        "Company Name": p.get("company") or p["symbol"],
        "Current Price": p.get("price"),
        "Prev Close": p.get("prev_close") if p.get("prev_close") is not None else float("nan"),
        "% Day Change": _day_change_pct(p.get("price"), p.get("prev_close")),
    } for i, p in enumerate(picks)])
    for _c in ("Current Price", "Prev Close", "% Day Change"):
        sdf[_c] = pd.to_numeric(sdf[_c], errors="coerce")

    def _day_color(col):
        return [f"color: {'#dc2626' if (pd.notna(v) and v < 0) else '#16a34a'}; font-weight: 700" if pd.notna(v) else ""
                for v in col]
    fmt = {metric_label: metric_fmt, "Current Price": lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
           "Prev Close": lambda v: f"₹{v:.2f}" if pd.notna(v) else "—",
           "% Day Change": lambda v: f"{v:+.2f}%" if pd.notna(v) else "—"}
    for k in extra_labels:
        if "₹" in k:
            fmt[k] = lambda v: f"₹{v:.2f}" if (v is not None and pd.notna(v)) else "—"
    styled = sdf.style.format(fmt, na_rep="—").apply(_day_color, subset=["% Day Change"])

    # ── card palette (light / dark) ──
    card_bg, border_c = ("#161b22", "#30363d") if dark else ("#ffffff", "#e2e8f0")
    val_c, label_c = ("#e6edf3", "#8b949e") if dark else ("#0f172a", "#64748b")
    chip_bg, chip_bd, chip_fg = ("rgba(56,139,253,0.12)", "#1f6feb", "#58a6ff") if dark else ("#eff6ff", "#bfdbfe", "#1d4ed8")
    shadow = "0 1px 2px rgba(0,0,0,0.25)" if dark else "0 1px 3px rgba(15,23,42,0.08)"

    def _chips(sym: str, size: str = "0.72rem") -> str:
        from urllib.parse import quote
        q = quote(sym, safe="")
        links = (("📈 TradingView", f"https://in.tradingview.com/chart/?symbol=NSE%3A{q}&interval=D"),
                 ("🏛️ NSE", f"https://www.nseindia.in/get-quotes/equity?symbol={q}"),
                 ("🔍 Screener", f"https://www.screener.in/company/{q}/"))
        return "".join(
            f'<a href="{u}" target="_blank" style="font-size:{size};font-weight:600;color:{chip_fg};text-decoration:none;'
            f'background:{chip_bg};border:1px solid {chip_bd};border-radius:999px;padding:0.15rem 0.65rem;'
            f'white-space:nowrap;">{t}</a>' for t, u in links)

    with st.expander(f"💡 {title}", expanded=False):                    # collapsed by default, on every page
        st.dataframe(styled, hide_index=True, use_container_width=True, key=f"{key}_tbl")
        st.markdown(f"<div style='margin:0.35rem 0 0.1rem 0;font-size:1rem;font-weight:700;color:{val_c};'>"
                    f"{_html.escape(cards_title)}</div>"
                    f"<div style='color:{label_c};font-size:0.82rem;line-height:1.4;'>{blurb}</div>", unsafe_allow_html=True)
        for rank, p in enumerate(picks, start=1):
            sym = _html.escape(str(p["symbol"]))
            comp = _html.escape(str(p.get("company") or p["symbol"]))
            m_color = "#16a34a" if p["metric"] >= 0 else "#dc2626"
            st.markdown(f"""
<div style="background:{card_bg};border:1px solid {border_c};border-radius:12px;box-shadow:{shadow};
            padding:0.95rem 1.25rem;">
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.9rem 1.5rem;">
    <div style="display:flex;align-items:center;gap:1rem;min-width:0;flex:1 1 320px;">
      <div style="font-size:1.7rem;line-height:1;flex:0 0 auto;">{_PICK_MEDALS[rank - 1]}</div>
      <div style="min-width:0;">
        <div style="font-size:1.05rem;font-weight:700;color:{val_c};line-height:1.25;">{sym}</div>
        <div style="font-size:0.82rem;color:{label_c};margin:0.1rem 0 0.55rem 0;line-height:1.3;">{comp}</div>
        <div style="display:flex;flex-wrap:wrap;gap:0.4rem;">{_chips(p["symbol"])}</div>
      </div>
    </div>
    <div style="text-align:right;flex:0 1 auto;">
      <div style="font-size:1.4rem;font-weight:800;color:{m_color};line-height:1.15;">{metric_fmt.format(p["metric"])}</div>
      <div style="font-size:0.72rem;color:{label_c};text-transform:uppercase;letter-spacing:0.04em;margin-bottom:0.35rem;">{_html.escape(metric_caption or metric_label)}</div>
      <div style="font-size:0.8rem;color:{label_c};line-height:1.45;">{_html.escape(str(p.get("detail") or ""))}</div>
    </div>
  </div>
</div>""", unsafe_allow_html=True)

        if must_buy:
            best = picks[0]
            sym = _html.escape(str(best["symbol"]))
            mb_bg = "#052e16" if dark else "#f0fdf4"
            mb_border = "#16a34a"
            mb_text = "#bbf7d0" if dark else "#14532d"
            mb_label = "#86efac" if dark else "#15803d"
            m_color = "#4ade80" if dark else "#15803d"
            st.markdown(f"""
<div style="background:{mb_bg};border:2px solid {mb_border};border-radius:12px;padding:1.1rem 1.4rem;">
  <div style="font-size:1.05rem;font-weight:800;color:{mb_border};margin-bottom:0.7rem;">🥇 {_html.escape(must_title)}</div>
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.9rem 1.5rem;">
    <div>
      <div style="font-size:1.5rem;font-weight:800;color:{mb_border};line-height:1.2;">{sym}</div>
      <div style="font-size:0.9rem;color:{mb_text};margin-top:0.15rem;">{_html.escape(str(best.get("company") or best["symbol"]))}</div>
    </div>
    <div style="text-align:right;">
      <div style="font-size:1.6rem;font-weight:800;color:{m_color};line-height:1.15;">{metric_fmt.format(best["metric"])}</div>
      <div style="font-size:0.72rem;color:{mb_label};text-transform:uppercase;letter-spacing:0.04em;margin-bottom:0.3rem;">{_html.escape(metric_caption or metric_label)}</div>
      <div style="font-size:0.85rem;color:{mb_label};line-height:1.45;">{_html.escape(str(best.get("detail") or ""))}</div>
    </div>
  </div>
  <div style="display:flex;flex-wrap:wrap;gap:0.5rem;margin-top:0.9rem;padding-top:0.8rem;border-top:1px solid {mb_border}40;">
    {_chips(best["symbol"], "0.78rem")}
  </div>
</div>""", unsafe_allow_html=True)


def _picks_from_results_table(df: "pd.DataFrame", n: int = 5) -> list:
    """The first `n` usable rows of a strategy's Screener Results table, IN THE ORDER THE TABLE SHOWS THEM.

    The Top 5 suggestions of the Guru Magic BOX / Peace Of Mind / REIT & InvIT tabs are exactly the top of the table
    right below them (most recent 52-week low first), so the two can never disagree. The table must have the columns
    Symbol, Company, Current Price (₹), Prev Close (₹), 52W Low (₹), 52W Low Date and % from 52W Low."""
    picks = []
    for _, r in df.iterrows():
        metric = r.get("% from 52W Low")
        if metric is None or pd.isna(metric) or not r.get("Symbol"):
            continue
        low, low_d = r.get("52W Low (₹)"), _fmt_pick_date(r.get("52W Low Date"))
        price = r.get("Current Price (₹)")
        detail = f"₹{float(price):,.2f}" if price is not None and pd.notna(price) else ""
        if low is not None and pd.notna(low):
            detail += f" · 52W Low ₹{float(low):,.2f}" + (f" on {low_d}" if low_d else "")
        picks.append({
            "symbol": r["Symbol"], "company": r.get("Company"), "price": price, "prev_close": r.get("Prev Close (₹)"),
            "metric": float(metric), "detail": detail,
            "extra": {"52W Low (₹)": low, "52W Low Date": low_d or "—"},
        })
        if len(picks) == n:
            break
    return picks


def _render_etf_dma_table(data: list, prefix: str = "etf_dma") -> None:
    """Main 20-DMA table for ETFs + collapsible suggestions panel (top 10 cheapest)."""
    dark    = st.session_state.get("dark_mode", False)
    valid   = [d for d in data if not d.error]
    errors  = [d for d in data if d.error]

    # ── NSE price source banner ───────────────────────────────────────────────
    nse_live_records  = [d for d in valid if d.price_source == "NSE Live"  and d.nse_live_time]
    nse_close_records = [d for d in valid if d.price_source == "NSE Close" and d.nse_live_time]
    yf_records        = [d for d in valid if d.price_source not in ("NSE Live", "NSE Close")]

    if nse_live_records:
        sample_ts = nse_live_records[0].nse_live_time
        live_bg  = "#052e16" if dark else "#f0fdf4"
        live_brd = "#16a34a"
        st.markdown(
            f"<div style='background:{live_bg};border:1px solid {live_brd};border-radius:8px;"
            f"padding:0.6rem 1rem;margin-bottom:0.8rem;font-size:0.9rem;color:{live_brd};font-weight:600;'>"
            f"📡 LIVE PRICES — NSE last update: <span style='font-family:monospace;'>{sample_ts}</span>"
            f" &nbsp;·&nbsp; {len(nse_live_records)} ETF(s) live"
            f"{f', {len(yf_records)} price(s) from NSE history only (no live quote)' if yf_records else ''}"
            f"</div>",
            unsafe_allow_html=True,
        )
    elif nse_close_records:
        sample_ts  = nse_close_records[0].nse_live_time
        sample_dt  = nse_close_records[0].ref_date
        close_bg   = "#172554" if dark else "#eff6ff"
        close_brd  = "#3b82f6"
        st.markdown(
            f"<div style='background:{close_bg};border:1px solid {close_brd};border-radius:8px;"
            f"padding:0.6rem 1rem;margin-bottom:0.8rem;font-size:0.9rem;color:{close_brd};font-weight:600;'>"
            f"📊 NSE CLOSE — Trading date: <span style='font-family:monospace;'>{sample_dt}</span>"
            f" &nbsp;·&nbsp; NSE timestamp: <span style='font-family:monospace;'>{sample_ts}</span>"
            f" &nbsp;·&nbsp; {len(nse_close_records)} ETF(s)"
            f"{f', {len(yf_records)} on Yahoo Finance fallback' if yf_records else ''}"
            f"</div>",
            unsafe_allow_html=True,
        )

    # ── Stale-date warning ────────────────────────────────────────────────────
    picker_date  = st.session_state.get(f"{prefix}_ref_date")
    data_date    = next((d.ref_date for d in valid if d.ref_date), None)
    has_nse_data = bool(nse_live_records or nse_close_records)
    _warn_today  = (picker_date and str(picker_date) == str(date.today()))
    _warn_wkday  = date.today().weekday() < 5
    is_today_session = _warn_today and _warn_wkday
    if picker_date and data_date and not has_nse_data and not is_today_session:
        try:
            if str(picker_date) != data_date:
                st.warning(
                    f"⚠️ Table shows data for **{data_date}** but the date picker is set to "
                    f"**{picker_date}**. Click **🔄 Refresh** to reload for the selected date.",
                    icon=None,
                )
        except Exception:
            pass

    # ── Top 5 suggestions + pick cards + MUST BUY card (the same block on every current strategy) ──
    ranked = sorted([d for d in valid if d.pct_vs_dma20 is not None], key=lambda x: x.pct_vs_dma20)
    picks = []
    for d in ranked[:5]:
        ts = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
        diff = d.price_vs_dma20 or 0
        picks.append({
            "symbol": d.symbol, "company": d.company_name or d.symbol, "price": d.current_price,
            "prev_close": d.prev_close, "metric": d.pct_vs_dma20,
            "detail": f"₹{d.current_price:,.2f} · 20 DMA ₹{(d.dma20 or 0):,.2f} · Diff {diff:+.2f} · {ts}",
        })
    _render_top_picks(
        picks, key=f"{prefix}_top5", dark=dark,
        title="Top 5 Suggestions — Best Value ETF Picks (Most Below 20 DMA)",
        metric_label="% vs 20 DMA",
        blurb=("ETFs trading furthest <b>below</b> their 20-day moving average — ranked by largest negative % gap, "
               "indicating the best potential for a mean-reversion bounce."),
        cards_title="Best Value ETF Pick Cards (Most Below 20 DMA)",
        must_title="MUST BUY — Best Value ETF Pick (Most Below 20 DMA)",
        must_buy=bool(picks) and picks[0]["metric"] < 0,          # only when the best pick really is below its DMA
    )

    # ── Main data table ───────────────────────────────────────────────────────
    rows = []
    for d in valid:
        price_as_of = d.nse_live_time if d.price_source == "NSE Live" else (d.ref_date or "—")
        rows.append({
            "Symbol":            d.symbol,
            "Company Name":      d.company_name or d.symbol,
            "Current Price (₹)": d.current_price,
            "Price As Of":       price_as_of,
            "20 DMA (₹)":        d.dma20,
            "Price − 20 DMA":    d.price_vs_dma20,
            "% vs 20 DMA":       d.pct_vs_dma20,
        })

    if rows:
        df = pd.DataFrame(rows)
        df = _df_filter_sort(df, prefix)
        num_col = st.column_config.NumberColumn
        txt_col = st.column_config.TextColumn
        st.dataframe(
            df, hide_index=True, width='stretch',
            column_config={
                "Symbol":            txt_col("Symbol",            width="small"),
                "Company Name":      txt_col("Company Name",      width="large"),
                "Current Price (₹)": num_col("Current Price (₹)", format="₹%.2f"),
                "Price As Of":       txt_col("Price As Of",       width="medium"),
                "20 DMA (₹)":        num_col("20 DMA (₹)",        format="₹%.2f"),
                "Price − 20 DMA":    num_col("Price − 20 DMA",    format="%+.2f"),
                "% vs 20 DMA":       num_col("% vs 20 DMA",       format="%+.2f%%"),
            },
        )
    else:
        st.info("No data to display. Scan some ETF symbols first.")

    if errors:
        with st.expander(f"⚠️ {len(errors)} symbol(s) could not be fetched"):
            for d in errors:
                st.markdown(f"- **{d.symbol}**: {d.error}")



def _do_darvas_fetch(symbols: list, scan_name: str, ref_date=None, prefix: str = "darvas",
                     brand: str = "GURU Magic BOX") -> None:
    """Fetch GURU Magic BOX data via yfinance (thread-safe, no NSE session needed)."""
    import threading, math

    slot = st.empty()
    slot.markdown(
        _spinner_html(f"⏳ Fetching {brand} data for {len(symbols)} symbol(s)…"),
        unsafe_allow_html=True,
    )

    results = [None] * len(symbols)
    done    = [0]
    lock    = threading.Lock()

    # ── Primary: official NSE MCP (today's scans only) ────────────────────────
    # The MCP 52-week tool has no as-of date, so past reference dates keep the
    # existing nsepython / Yahoo logic below. Symbols the MCP cannot fully
    # resolve are absent from _mcp_data and fall through to that same logic.
    _mcp_data: dict = {}
    _official: dict = {}
    _actions: dict = {}
    try:
        from datetime import date as _dm
        _rd_m = (ref_date if isinstance(ref_date, _dm)
                 else _dm.fromisoformat(str(ref_date))) if ref_date else _today_ist()
        from src.data.nse_mcp import fetch_darvas_bundle as _mcp_bundle, mcp_eligible as _mcp_ok
        from src.data.nse_quote import fetch_official_52w as _off52
        if _mcp_ok(_rd_m):
            # NSE's own 52-week figures (split/bonus adjusted) are the source of truth
            _official = _off52(symbols)
            _mcp_data = _mcp_bundle(symbols, _today_ist(), official=_official)
        else:
            # as-of-a-past-date scan uses raw NSE history: adjust it for splits/bonus up to that date
            from src.data.nse_mcp import fetch_price_actions as _fpa
            _actions = _fpa(symbols, _rd_m)
    except Exception:
        _mcp_data = {}

    def _fetch_one(args):
        idx, sym = args
        rec = {
            "number": idx + 1, "symbol": sym, "company_name": sym,
            "company_code": "", "current_price": None, "face_value": None,
            "prev_close": None, "pct_change": None,
            "week52_low": None, "week52_low_date": None,
            "week52_high": None, "week52_high_date": None,
            "zone": "—",
            "prev_week_high": None, "prev_week_high_date": None,
            "prev_week_high_rounded": None, "ref_date": None, "error": None,
        }
        try:
            from datetime import date as _d, timedelta as _td

            _ref_d = (ref_date if isinstance(ref_date, _d)
                      else _d.fromisoformat(str(ref_date))) if ref_date else _d.today()
            _start_d = _ref_d - _td(days=380)

            # ── Primary: NSE MCP result (if resolved above) ───────────────────
            _nse_ok = False
            _m = _mcp_data.get(sym)
            if _m:
                rec.update(_m)
                rec["data_source"] = "NSE MCP"
                _hd, _ld = rec["week52_high_date"] or "", rec["week52_low_date"] or ""
                if _hd and _ld:
                    rec["zone"] = "🟢 Green" if _ld > _hd else "🔴 Red"
                _nse_ok = True

            # ── Fallback 1: NSE equity_history (EQ series) ────────────────────
            # Uses NSE's own CH_52WEEK_HIGH/LOW — accurate even if daily data is sparse
            try:
                from nsepython import equity_history as _eqh
                _raw = None if _nse_ok else _eqh(sym, "EQ",
                            _start_d.strftime("%d-%m-%Y"),
                            _ref_d.strftime("%d-%m-%Y"))
                if _raw is not None and isinstance(_raw, pd.DataFrame) and not _raw.empty:
                    _df = pd.DataFrame({
                        "_dt":  pd.to_datetime(_raw["CH_TIMESTAMP"], errors="coerce"),
                        "Close": pd.to_numeric(_raw["CH_CLOSING_PRICE"],       errors="coerce"),
                        "Prev":  pd.to_numeric(_raw["CH_PREVIOUS_CLS_PRICE"],  errors="coerce"),
                        "High":  pd.to_numeric(_raw["CH_TRADE_HIGH_PRICE"],    errors="coerce"),
                        "Low":   pd.to_numeric(_raw["CH_TRADE_LOW_PRICE"],     errors="coerce"),
                        "W52H":  pd.to_numeric(_raw["CH_52WEEK_HIGH_PRICE"],   errors="coerce"),
                        "W52L":  pd.to_numeric(_raw["CH_52WEEK_LOW_PRICE"],    errors="coerce"),
                    }).dropna(subset=["_dt", "Close"]).sort_values("_dt")
                    _df = _df[_df["_dt"].dt.date <= _ref_d]
                    _acts = [a for a in _actions.get(sym.upper(), []) if a[0] <= _ref_d]
                    if _acts and not _df.empty:
                        from src.data.price_adjust import adjust_factor as _adj_f
                        _fac = _df["_dt"].dt.date.map(lambda _x: _adj_f(_x, _acts))
                        for _c in ("Close", "Prev", "High", "Low", "W52H", "W52L"):
                            _df[_c] = _df[_c] * _fac

                    if not _df.empty:
                        _last = _df.iloc[-1]
                        _cp   = float(_last["Close"])
                        _pc   = float(_last["Prev"]) if not pd.isna(_last["Prev"]) else _cp
                        rec["current_price"] = round(_cp, 2)
                        rec["prev_close"]    = round(_pc, 2)
                        rec["ref_date"]      = str(_last["_dt"].date())
                        if _cp and _pc and _pc > 0:
                            rec["pct_change"] = round((_cp - _pc) / _pc * 100, 2)

                        # 52W window: exactly 365 calendar days (matches NSE 52W calculation)
                        # Direct idxmax/idxmin avoids floating-point threshold issues
                        from src.data.price_adjust import window_start as _wstart
                        _df_52w = _df[_df["_dt"].dt.date >= _wstart(_last["_dt"].date())]   # NSE's window
                        if _df_52w.empty:
                            _df_52w = _df
                        _wh_idx = _df_52w["High"].iloc[::-1].idxmax()    # ties -> later date (as NSE)
                        _wl_idx = _df_52w["Low"].iloc[::-1].idxmin()
                        rec["week52_high"]      = round(float(_df_52w.loc[_wh_idx, "High"]), 2)
                        rec["week52_low"]       = round(float(_df_52w.loc[_wl_idx, "Low"]),  2)
                        rec["week52_high_date"] = str(_df_52w.loc[_wh_idx, "_dt"].date())
                        rec["week52_low_date"]  = str(_df_52w.loc[_wl_idx, "_dt"].date())

                        _hd = rec["week52_high_date"] or ""
                        _ld = rec["week52_low_date"]  or ""
                        if _hd and _ld:
                            rec["zone"] = "🟢 Green" if _ld > _hd else "🔴 Red"

                        # Previous week high — most recently completed Mon-Fri week
                        # (Sat/Sun: use Mon-Fri of THIS calendar week; weekday: use last week)
                        _prev_mon, _prev_fri = _scan_week_bounds(_ref_d)   # one shared week rule
                        _pw = _df[
                            (_df["_dt"].dt.date >= _prev_mon) &
                            (_df["_dt"].dt.date <= _prev_fri)
                        ]
                        if not _pw.empty:
                            _imax = _pw["High"].idxmax()
                            rec["prev_week_high"]         = round(float(_pw.loc[_imax, "High"]), 2)
                            rec["prev_week_high_date"]    = str(_pw.loc[_imax, "_dt"].date())
                            rec["prev_week_high_rounded"] = math.ceil(rec["prev_week_high"])

                        rec["data_source"] = "NSE equity_history"
                        _nse_ok = True

            except Exception:
                pass

            # ── Fallback 2: yfinance ───────────────────────────────────────────
            if not _nse_ok:
                rec["data_source"] = "Yahoo Finance"
                import yfinance as yf
                _t = yf.Ticker(f"{sym}.NS")

                if ref_date is not None:
                    _hist = _t.history(start=str(_start_d),
                                       end=str(_ref_d + _td(days=1)),
                                       interval="1d", auto_adjust=False)
                else:
                    _hist = _t.history(period="1y", interval="1d", auto_adjust=False)

                if _hist is None or _hist.empty:
                    rec["error"] = "No data from NSE/Yahoo Finance"
                    with lock:
                        results[idx] = rec
                        done[0] += 1
                    return

                if _hist.index.tz is not None:
                    _hist.index = _hist.index.tz_localize(None)
                _hist = _hist.sort_index()

                if ref_date is not None:
                    _hist = _hist[_hist.index.date <= _ref_d]
                    if _hist.empty:
                        rec["error"] = f"No trading data on or before {ref_date}"
                        with lock:
                            results[idx] = rec
                            done[0] += 1
                        return

                if len(_hist) >= 1:
                    rec["ref_date"] = str(_hist.index[-1].date())

                if ref_date is not None:
                    _cp = float(_hist["Close"].iloc[-1]) if len(_hist) >= 1 else None
                    _pc = float(_hist["Close"].iloc[-2]) if len(_hist) >= 2 else None
                else:
                    _fi  = _t.fast_info
                    _cp  = None
                    _pc  = None
                    try:
                        _cp = float(getattr(_fi, "last_price",     None) or 0) or None
                        _pc = float(getattr(_fi, "previous_close", None) or 0) or None
                    except Exception:
                        pass
                    if not _cp and len(_hist) >= 1:
                        _cp = float(_hist["Close"].iloc[-1])
                    if not _pc and len(_hist) >= 2:
                        _pc = float(_hist["Close"].iloc[-2])

                rec["current_price"] = round(float(_cp), 2) if _cp else None
                rec["prev_close"]    = round(float(_pc), 2) if _pc else None
                if rec["current_price"] and rec["prev_close"] and rec["prev_close"] > 0:
                    rec["pct_change"] = round(
                        (rec["current_price"] - rec["prev_close"]) / rec["prev_close"] * 100, 2
                    )

                rec["week52_high"]      = round(float(_hist["High"].max()), 2)
                rec["week52_low"]       = round(float(_hist["Low"].min()),  2)
                rec["week52_high_date"] = str(_hist["High"].idxmax().date())
                rec["week52_low_date"]  = str(_hist["Low"].idxmin().date())
                _hd = rec["week52_high_date"] or ""
                _ld = rec["week52_low_date"]  or ""
                if _hd and _ld:
                    rec["zone"] = "🟢 Green" if _ld > _hd else "🔴 Red"

                _prev_mon, _prev_fri = _scan_week_bounds(_ref_d)   # one shared week rule
                _pw = _hist[
                    (_hist.index.date >= _prev_mon) & (_hist.index.date <= _prev_fri)
                ]
                if not _pw.empty:
                    _imax_dt = _pw["High"].idxmax()
                    rec["prev_week_high"]         = round(float(_pw.loc[_imax_dt, "High"]), 2)
                    rec["prev_week_high_date"]    = str(_imax_dt.date())
                    rec["prev_week_high_rounded"] = math.ceil(rec["prev_week_high"])

            # ── Company info from yfinance (best-effort, both paths) ──────────
            try:
                import yfinance as _yf2
                _t2   = _yf2.Ticker(f"{sym}.NS")
                _info = _t2.info or {}
                rec["company_name"] = (_info.get("longName") or _info.get("shortName") or sym)
                rec["company_code"] = _info.get("isin", "")
                _fv = _info.get("faceValue")
                if _fv is not None:
                    rec["face_value"] = round(float(str(_fv).replace(",", "")), 2)
            except Exception:
                rec["company_name"] = sym

        except Exception as exc:
            rec["error"] = str(exc)

        try:   # whatever source filled the row, NSE's official 52-week figures win
            from src.data.nse_quote import apply_official as _apply_off
            _apply_off(rec, _official.get(sym.upper()))
        except Exception:
            pass

        with lock:
            results[idx] = rec
            done[0] += 1
        # NOTE: no st.* calls here — background threads have no Streamlit session context

    with ThreadPoolExecutor(max_workers=10) as _ex:
        futures = {_ex.submit(_fetch_one, (i, sym)): sym for i, sym in enumerate(symbols)}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                pass
            slot.markdown(
                _spinner_html(f"⏳ Fetching {brand} data… {done[0]} / {len(symbols)}"),
                unsafe_allow_html=True,
            )

    slot.empty()
    st.session_state[f"{prefix}_data"]              = [r for r in results if r is not None]
    st.session_state[f"{prefix}_last_fetched_at"]   = _now_ist()
    st.session_state[f"{prefix}_last_scan_symbols"] = symbols
    st.session_state[f"{prefix}_active_scan_name"]  = scan_name
    st.session_state.pop(f"{prefix}_holdings_live_prices", None)


def _render_advanced_darvas_range(open_buy_rows: list, prefix: str = "darvas", brand: str = "GURU Magic BOX",
                                  holdings_key: str | None = None) -> None:
    """
    'Advanced GURU Magic BOX Range' section — shown between Open Positions and
    All Transactions in the GURU Magic BOX holdings tab.

    For each symbol with an open BUY position, finds the most-recent BUY price,
    computes a ±2.75% range (the GURU Magic BOX), and cross-checks the Prev Wk High
    from the screener results to determine whether to Accumulate.
    """
    dark = st.session_state.get("dark_mode", False)
    hk = holdings_key or {"darvas": "darvas_equity", "darvas_nn50": "darvas_equity_nn50"}.get(prefix, f"{prefix}_equity")

    # Build prev_week_high lookup from screener session state
    _screener = st.session_state.get(f"{prefix}_data", [])
    _pwh_map  = {d.get("symbol", ""): d.get("prev_week_high") for d in _screener if d.get("symbol")}
    _cp_map   = {d.get("symbol", ""): d.get("current_price") for d in _screener if d.get("symbol")}

    with st.expander(f"📊 Advanced {brand} Range", expanded=True):
        if not open_buy_rows:
            st.info(f"No open positions found. Add a BUY transaction above to see the {brand} range analysis.")
            return

        # Find most recent BUY date per symbol
        _latest: dict = {}
        for row in open_buy_rows:
            sym   = row["symbol"]
            bdate = row.get("buy_date", "")
            if sym not in _latest or bdate > _latest[sym].get("buy_date", ""):
                _latest[sym] = row

        # Build table rows
        tbl_rows = []
        for sym, row in _latest.items():
            buy_price = float(row.get("buy_price") or 0)
            if not buy_price:
                continue
            company  = row.get("company_name") or sym
            rng_low  = round(buy_price * (1 - 0.0275), 2)
            rng_high = round(buy_price * (1 + 0.0275), 2)
            pwh      = _pwh_map.get(sym)
            _cp_adv  = _cp_map.get(sym)
            _pct_pwh_adv = (round((_cp_adv - pwh) / pwh * 100, 2)
                            if _cp_adv and pwh and pwh > 0 else None)

            if pwh is not None:
                in_range   = rng_low <= pwh <= rng_high
                accumulate = "Not Buy" if in_range else "Buy"
            else:
                accumulate = "— (run screener)"

            tbl_rows.append({
                "Symbol":            sym,
                "Company":           company,
                "Buy Price (₹)":    buy_price,
                "Range Low (₹)":    rng_low,
                "Range High (₹)":   rng_high,
                "±2.75% Range":     f"₹{rng_low:,.2f} — ₹{rng_high:,.2f}",
                "Prev Wk High (₹)": pwh,
                "% from Prev Wk High": _pct_pwh_adv,
                "Accumulate":        accumulate,
            })

        if not tbl_rows:
            st.info("No valid buy prices found.")
            return

        df_adv = pd.DataFrame(tbl_rows)

        def _adv_acc_color(val):
            if val == "Buy":
                return ("background-color:#166534;color:#bbf7d0;"
                        if dark else "background-color:#dcfce7;color:#14532d;")
            if val == "Not Buy":
                return ("background-color:#374151;color:#9ca3af;"
                        if dark else "background-color:#f3f4f6;color:#6b7280;")
            return ""

        def _adv_range_color(_):
            return "background-color:#1d4ed8;color:#ffffff;font-weight:700;"

        try:
            styled_adv = (df_adv.style
                          .map(_adv_range_color, subset=["±2.75% Range"])
                          .map(_adv_acc_color,   subset=["Accumulate"]))
        except AttributeError:
            styled_adv = (df_adv.style
                          .applymap(_adv_range_color, subset=["±2.75% Range"])
                          .applymap(_adv_acc_color,   subset=["Accumulate"]))

        # Drop the individual low/high columns — the combined range column covers them
        df_show_adv = df_adv.drop(columns=["Range Low (₹)", "Range High (₹)"])
        try:
            styled_adv = (df_show_adv.style
                          .map(_adv_range_color, subset=["±2.75% Range"])
                          .map(_adv_acc_color,   subset=["Accumulate"]))
        except AttributeError:
            styled_adv = (df_show_adv.style
                          .applymap(_adv_range_color, subset=["±2.75% Range"])
                          .applymap(_adv_acc_color,   subset=["Accumulate"]))

        st.dataframe(
            styled_adv, use_container_width=True, hide_index=True,
            column_config={
                "Accumulate": st.column_config.TextColumn(
                    "Accumulate",
                    help="Buy → Create GTT order for Buy | Not Buy → Prev Wk High is within ±2.75% range, no action needed",
                ),
                "±2.75% Range": st.column_config.TextColumn(
                    f"±2.75% {brand} Range",
                    help=f"Buy price ±2.75% — the {brand} boundary",
                ),
                "% from Prev Wk High": st.column_config.NumberColumn(
                    "% from Prev Wk High",
                    help="(Current Price − Prev Wk High) ÷ Prev Wk High × 100, using the price from the latest screener scan",
                    format="%+.2f%%",
                ),
            },
        )

    # ── Darvas Holdings ───────────────────────────────────────────────────────
    with st.expander(f"📈 {brand} Holdings", expanded=True):
        if not open_buy_rows:
            st.info("No open positions. Add a BUY transaction to see holdings summary.")
            return

        from collections import defaultdict as _ddh
        import yfinance as _yf_dh

        _GTT_PCT = 0.0628  # 6.28% profit target

        # Group by symbol first to know which prices are needed
        _groups: dict = _ddh(list)
        for _r in open_buy_rows:
            _groups[_r["symbol"]].append(_r)

        # Auto-fetch prices for symbols not yet cached (None = tried but failed)
        _auto_prices = st.session_state.get(f"{prefix}_holdings_live_prices", {})
        _btn_prices  = st.session_state.get(f"{hk}_live_prices", {})
        _missing_syms = [s for s in _groups if s not in _auto_prices and s not in _btn_prices]
        if _missing_syms:
            for _sf in _missing_syms:
                try:
                    _th = _yf_dh.Ticker(f"{_sf}.NS")
                    _hh = _th.history(period="2d", interval="1d", auto_adjust=False)
                    if _hh.index.tz is not None:
                        _hh.index = _hh.index.tz_localize(None)
                    _auto_prices[_sf] = float(_hh["Close"].iloc[-1]) if not _hh.empty else None
                except Exception:
                    _auto_prices[_sf] = None
            st.session_state[f"{prefix}_holdings_live_prices"] = _auto_prices

        # Live-button prices take priority over auto-fetched prices
        _live_prices = {**_auto_prices, **_btn_prices}

        _hold_rows = []
        for sym, lots in _groups.items():
            company       = next((x.get("company_name") for x in lots if x.get("company_name")), sym)
            total_buy_qty = sum(float(x.get("buy_qty") or 0) for x in lots)
            base_inv      = sum(float(x.get("buy_price") or 0) * float(x.get("buy_qty") or 0) for x in lots)
            net_qty       = next((float(x["net_qty_sym"]) for x in lots if x.get("net_qty_sym") is not None),
                                 sum(float(x.get("remaining_qty") or x.get("buy_qty") or 0) for x in lots))
            avg_bp        = (base_inv / total_buy_qty) if total_buy_qty > 0 else 0.0
            sell_gtt      = round(avg_bp * (1 + _GTT_PCT), 2)   # target sell price at +6.28%
            live          = _live_prices.get(sym)

            if live and live > 0 and net_qty > 0:
                cur_val    = round(live * net_qty, 2)
                pnl        = round(cur_val - base_inv, 2)
                pnl_pct    = round(pnl / base_inv * 100, 2) if base_inv else 0.0
                alert_val  = "✅ Achieved" if live >= sell_gtt else "—"
            else:
                cur_val   = None
                pnl       = None
                pnl_pct   = None
                alert_val = "—"

            _hold_rows.append({
                "Symbol":              sym,
                "Company":             company,
                "Lots":                len(lots),
                "Net Qty":             round(net_qty, 4),
                "Avg Buy Price (₹)":  round(avg_bp, 2),
                "Base Investment (₹)": round(base_inv, 2),  # gross original investment
                "Current Price (₹)":  round(live, 2) if live else None,
                "Current Value (₹)":  cur_val,
                "Virtual P&L (₹)":    pnl,
                "Virtual P&L (%)":    pnl_pct,
                "Sell GTT (₹)":       sell_gtt,
                "Alert":              alert_val,
            })

        if not _hold_rows:
            st.info("No holdings data available.")
            return

        # Build a compact HTML table with visible gridlines
        _bdr     = "#334155" if dark else "#cbd5e1"
        _hdr_bg  = "#1e3a5f" if dark else "#1e40af"
        _row_bg  = "#1e293b" if dark else "#ffffff"
        _alt_bg  = "#0f172a" if dark else "#f1f5f9"
        _hdr_c   = (f"padding:5px 8px;border:1px solid {_bdr};background:{_hdr_bg};"
                    f"color:#fff;font-weight:700;font-size:0.74rem;white-space:nowrap;")
        _rows_html = ""

        for _i, _hr in enumerate(_hold_rows):
            _bg       = _alt_bg if _i % 2 else _row_bg
            _c        = f"padding:5px 8px;border:1px solid {_bdr};background:{_bg};font-size:0.81rem;white-space:nowrap;"
            _pv       = _hr.get("Virtual P&L (₹)")
            _pp       = _hr.get("Virtual P&L (%)")
            _cp       = _hr.get("Current Price (₹)")
            _cv       = _hr.get("Current Value (₹)")
            _achieved = "Achieved" in str(_hr.get("Alert", ""))

            if _pv is not None and _pv > 0:
                _p_bg = "#dcfce7" if not dark else "rgba(20,83,45,0.5)"
                _p_fg = "#15803d" if not dark else "#4ade80"
            elif _pv is not None and _pv < 0:
                _p_bg = "#fee2e2" if not dark else "rgba(69,10,10,0.5)"
                _p_fg = "#b91c1c" if not dark else "#f87171"
            else:
                _p_bg = "transparent"; _p_fg = "#64748b"

            _pnl_html  = (f"<span style='background:{_p_bg};color:{_p_fg};padding:1px 5px;"
                          f"border-radius:3px;font-weight:600;'>₹{_pv:+,.2f}</span>"
                          if _pv is not None else "—")
            _pct_html  = (f"<span style='background:{_p_bg};color:{_p_fg};padding:1px 5px;"
                          f"border-radius:3px;font-weight:600;'>{_pp:+.2f}%</span>"
                          if _pp is not None else "—")
            _gtt_html  = (f"<span style='background:#1e40af;color:#fff;padding:1px 6px;"
                          f"border-radius:3px;font-weight:600;'>₹{_hr['Sell GTT (₹)']:,.2f}</span>")
            _alert_html = ("<span style='background:#ea580c;color:#fff;padding:1px 6px;"
                           "border-radius:3px;font-weight:700;'>✅ Achieved</span>"
                           if _achieved else "<span style='color:#94a3b8;'>—</span>")
            _cp_str = f"₹{_cp:,.2f}" if _cp else "—"
            _cv_str = f"₹{_cv:,.2f}" if _cv else "—"

            _rows_html += f"""<tr>
  <td style='{_c}font-weight:700;'>{_hr['Symbol']}</td>
  <td style='{_c}color:#64748b;'>{_hr['Company']}</td>
  <td style='{_c}text-align:right;'>{_hr['Net Qty']:g}</td>
  <td style='{_c}text-align:right;'>₹{_hr['Avg Buy Price (₹)']:,.2f}</td>
  <td style='{_c}text-align:right;'>₹{_hr['Base Investment (₹)']:,.2f}</td>
  <td style='{_c}text-align:right;'>{_cp_str}</td>
  <td style='{_c}text-align:right;'>{_cv_str}</td>
  <td style='{_c}text-align:right;'>{_pnl_html}</td>
  <td style='{_c}text-align:right;'>{_pct_html}</td>
  <td style='{_c}text-align:center;'>{_gtt_html}</td>
  <td style='{_c}text-align:center;'>{_alert_html}</td>
</tr>
"""

        _table_html = f"""<div style="overflow-x:auto;">
<table style="width:100%;border-collapse:collapse;font-size:0.82rem;">
  <thead><tr>
    <th style='{_hdr_c}text-align:left;'>Symbol</th>
    <th style='{_hdr_c}text-align:left;'>Company</th>
    <th style='{_hdr_c}text-align:right;'>Net Qty</th>
    <th style='{_hdr_c}text-align:right;'>Avg Buy (₹)</th>
    <th style='{_hdr_c}text-align:right;'>Base Inv (₹)</th>
    <th style='{_hdr_c}text-align:right;'>Curr Price (₹)</th>
    <th style='{_hdr_c}text-align:right;'>Curr Val (₹)</th>
    <th style='{_hdr_c}text-align:right;'>P&amp;L (₹)</th>
    <th style='{_hdr_c}text-align:right;'>P&amp;L (%)</th>
    <th style='{_hdr_c}text-align:center;'>Sell GTT (₹)</th>
    <th style='{_hdr_c}text-align:center;'>Alert</th>
  </tr></thead>
  <tbody>{_rows_html}</tbody>
</table></div>"""
        st.markdown(_table_html, unsafe_allow_html=True)

        # Sell buttons — compact row, one per Achieved symbol (red fill)
        _achieved_rows = [r for r in _hold_rows if "Achieved" in str(r.get("Alert", ""))]
        if _achieved_rows:
            st.markdown("<div style='margin-top:8px;'></div>", unsafe_allow_html=True)
            _sell_cols = st.columns([1] * len(_achieved_rows) + [4])
            for _i, _sr in enumerate(_achieved_rows):
                _ssym   = _sr["Symbol"]
                _lots_s = sorted([x for x in open_buy_rows if x["symbol"] == _ssym],
                                  key=lambda x: x.get("buy_date", ""))
                _fifo_s = _lots_s[0]["id"] if _lots_s else None
                _live_s = _live_prices.get(_ssym)
                _qty_s  = float(_sr.get("Net Qty") or 0)   # pre-fill with full net qty
                with _sell_cols[_i]:
                    _ds_ok, _ds_help = _sell_gate(_sr.get("Virtual P&L (₹)"))
                    if _ds_ok:
                        _mid = f"dh-rbs-{_ssym.replace('.', '-').replace('&', '')}"
                        st.markdown(
                            f'<div id="{_mid}"></div>'
                            f'<style>[data-testid="stElementContainer"]:has(#{_mid})'
                            f'+[data-testid="stElementContainer"] button{{'
                            f'background:#dc2626!important;border-color:#dc2626!important;'
                            f'color:#fff!important;}}</style>',
                            unsafe_allow_html=True,
                        )
                    if _fifo_s and st.button(
                        f"📤 Sell {_ssym}", key=f"dh_sell_{_ssym}", type="primary",
                        width="stretch", disabled=not _ds_ok, help=_ds_help,
                    ):
                        st.session_state["holdings_sell_buy_id"] = _fifo_s
                        st.session_state["holdings_edit_id"]     = None
                        _sk = f"hfs_{hk}_"
                        if _qty_s > 0:
                            st.session_state[f"{_sk}sell_qty"]   = float(_qty_s)
                        if _live_s and _live_s > 0:
                            st.session_state[f"{_sk}sell_price"] = float(_live_s)
                        st.rerun()


_TF_DEFAULTS = {"amount": 30000.0, "n": 12, "pct": 20.0, "sips": 15}
_POM_PREFIXES = ("khazana", "pom_banknifty")      # GURU POM NIFTY50 (the original "Peace Of Mind") and its BANKNIFTY duplicate
_PLAN_INT_FIELDS = ("n", "sips")


def _plan_defaults(prefix: str) -> dict:
    """Starting values of a tab's Investment Calculator. GURU Peace Of Mind has the full four-field plan;
    every other tab (GURU Magic BOX NIFTY50 / NIFTYNEXT50, Gold and Silver, REIT & InvIT) has the amount only."""
    if prefix in _POM_PREFIXES:
        return dict(_TF_DEFAULTS)
    return {"amount": 50000.0 if prefix == "reit" else 30000.0}


def _tf_keys(prefix: str) -> dict:
    keys = {"amount": f"{prefix}_invest_input", "n": f"{prefix}_plan_n_input",
            "pct": f"{prefix}_plan_pct_input", "sips": f"{prefix}_plan_sips_input"}
    return {f: keys[f] for f in _plan_defaults(prefix)}


def _tf_seed_state(prefix: str) -> None:
    """Fill the plan inputs before they are drawn: this session's last values, else the user's saved
    plan (loaded once per session), else the defaults."""
    vals = st.session_state.get(f"{prefix}_plan_vals")
    if vals is None:
        saved, user = None, st.session_state.get("user")
        if user:
            try:
                saved = db.get_user_plan(user["phone_number"], f"{prefix}_plan")
            except Exception:
                saved = None
        st.session_state[f"{prefix}_plan_saved"] = saved
        vals = dict(saved["data"]) if saved else _plan_defaults(prefix)
        st.session_state[f"{prefix}_plan_vals"] = vals
    for field, key in _tf_keys(prefix).items():
        if key not in st.session_state:
            v = vals.get(field)
            st.session_state[key] = None if v is None else (int(v) if field in _PLAN_INT_FIELDS else float(v))


def _tf_save_cb(prefix: str) -> None:
    keys = _tf_keys(prefix)
    cur = {f: st.session_state.get(k) for f, k in keys.items()}
    user = st.session_state.get("user")
    if any(v is None for v in cur.values()):
        st.session_state[f"{prefix}_plan_msg"] = ("warning", "Fill in all the details before saving.")
        return
    if not user:
        st.session_state[f"{prefix}_plan_msg"] = ("error", "Please log in to save your plan.")
        return
    data = {f: (int(v) if f in _PLAN_INT_FIELDS else float(v)) for f, v in cur.items()}
    try:
        db.save_user_plan(user["phone_number"], f"{prefix}_plan", data)
        st.session_state[f"{prefix}_plan_saved"] = db.get_user_plan(user["phone_number"], f"{prefix}_plan")
        st.session_state[f"{prefix}_plan_msg"] = ("success", "Plan saved — it will be here next time you come back.")
    except Exception as exc:
        st.session_state[f"{prefix}_plan_msg"] = ("error", f"Could not save the plan: {exc}")


def _tf_delete_cb(prefix: str) -> None:
    user = st.session_state.get("user")
    try:
        if user:
            db.delete_user_plan(user["phone_number"], f"{prefix}_plan")
    except Exception as exc:
        st.session_state[f"{prefix}_plan_msg"] = ("error", f"Could not delete the plan: {exc}")
        return
    for key in _tf_keys(prefix).values():
        st.session_state[key] = None            # blank every field so the user can start over
    st.session_state[f"{prefix}_plan_vals"] = {f: None for f in _tf_keys(prefix)}
    st.session_state[f"{prefix}_plan_saved"] = None
    st.session_state[f"{prefix}_plan_msg"] = ("info", "Saved plan deleted. Enter your details again, then click Save.")


def _tf_controls(prefix: str) -> None:
    """Save / Delete buttons and a status line under the plan inputs."""
    b1, b2, b3 = st.columns([1, 1, 3])
    with b1:
        st.button("💾 Save plan", key=f"{prefix}_plan_save", type="primary", use_container_width=True,
                  on_click=_tf_save_cb, args=(prefix,), help="Keep these details for your next visit")
    with b2:
        st.button("🗑 Delete plan", key=f"{prefix}_plan_delete", use_container_width=True,
                  on_click=_tf_delete_cb, args=(prefix,), help="Remove the saved plan and clear all fields")
    with b3:
        msg = st.session_state.pop(f"{prefix}_plan_msg", None)
        if msg:
            getattr(st, msg[0])(msg[1])
            return
        saved = st.session_state.get(f"{prefix}_plan_saved")
        cur = st.session_state.get(f"{prefix}_plan_vals") or {}
        if not saved:
            st.caption("ℹ️ No saved plan yet — click **Save plan** to keep these details.")
            return
        when = _created_ist({"created_at": saved["updated_at"]})
        stamp = when.strftime("%d %b %Y, %I:%M %p IST") if when else saved["updated_at"]
        same = all(cur.get(f) is not None and abs(float(cur[f]) - float(saved["data"].get(f, 0))) < 1e-9 for f in _tf_keys(prefix))
        st.caption(f"✅ Your saved plan — saved {stamp}" if same
                   else f"✏️ Unsaved changes — your saved plan is from {stamp}")


def _render_darvas_box(prefix: str = "darvas", label: str = "NIFTY50 GURU Magic BOX",
                       scan_type: str = "darvas", holdings_key: str = "darvas_equity",
                       brand: str = "GURU Magic BOX", icon: str = "📦") -> None:
    """GURU Magic BOX methodology screener tab."""
    import math

    dark     = st.session_state.get("dark_mode", False)
    card_bg  = "#1e293b" if dark else "#f8fafc"
    card_bdr = "#334155" if dark else "#e2e8f0"
    lbl_c    = "#94a3b8" if dark else "#64748b"
    val_c    = "#f1f5f9" if dark else "#0f172a"

    # Auto-restore last saved scan on page load / refresh
    _auto_restore_scan(f"{prefix}_data", lambda s: _load_darvas_session(s, prefix), scan_type)

    st.markdown(
        f"<p style='color:{lbl_c};font-size:0.9rem;margin-bottom:0.5rem;'>"
        f"{brand} methodology — identifies stocks near 52-week lows with "
        "breakout potential. Upload your watchlist to screen.</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop(f"_live_pending_{prefix}", False):
        st.session_state[f"{prefix}_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default(f"{prefix}_ref_date", f"{prefix}_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help=f"{brand} data is calculated as of this date. Weekends / market holidays automatically fall back to the previous available trading day.",
            key=f"{prefix}_date_picker",
        )
        st.session_state[f"{prefix}_ref_date"] = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Investment Calculator (always visible: independent of scan results) ────────
    # Investment calculator cards
    st.markdown("### 💰 Investment Calculator")
    _tf = prefix in _POM_PREFIXES        # the full four-field plan applies to the GURU POM screeners (NIFTY50 and BANKNIFTY)
    _tf_seed_state(prefix)               # every tab: restore this session's / the user's saved amount
    inv_col, _c2, _c3, _c4 = st.columns(4)
    if _tf:
        _k = _tf_keys(prefix)
        with inv_col:
            _tf_amt = st.number_input(
                "💰 Amount to Invest in each (₹)", min_value=0.0, value=None, step=1000.0, format="%.2f",
                key=_k["amount"])
        with _c2:
            _tf_n = st.number_input(
                "🔢 No. of instruments", min_value=1, step=1, value=None, key=_k["n"],
                help="Total planned = amount to invest in each × this number.")
        with _c3:
            _tf_pct = st.number_input(
                "🥇 First investment (% of amount)", min_value=0.0, max_value=100.0, step=1.0, format="%.1f",
                value=None, key=_k["pct"],
                help="Invested up front in each instrument. 20% of ₹30,000 = ₹6,000.")
        with _c4:
            _tf_sips = st.number_input(
                "🔁 No. of SIP instalments", min_value=1, step=1, value=None, key=_k["sips"],
                help="The amount left after the first investment is split into this many equal SIPs.")
        invest_amt = float(_tf_amt or 0.0)
        st.session_state[f"{prefix}_plan_vals"] = {"amount": _tf_amt, "n": _tf_n, "pct": _tf_pct, "sips": _tf_sips}
        _tf_controls(prefix)
    else:
        with inv_col:
            _amt = st.number_input(
                "💰 Amount to Invest (₹)", min_value=0.0, value=None, step=1000.0, format="%.2f",
                key=_tf_keys(prefix)["amount"])
        invest_amt = float(_amt or 0.0)
        st.session_state[f"{prefix}_plan_vals"] = {"amount": _amt}
        _tf_controls(prefix)

    gtt_amt = invest_amt / 10 if invest_amt else 0.0

    crd1, crd2 = st.columns(2)
    with crd1:
        st.markdown(
            f"""<div style="background:{card_bg};border:1px solid {card_bdr};border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:{lbl_c};font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">💰 Amount to Invest</div>
              <div style="font-size:1.3rem;font-weight:800;color:{val_c};">₹{invest_amt:,.2f}</div>
            </div>""",
            unsafe_allow_html=True,
        )
    with crd2:
        st.markdown(
            f"""<div style="background:#1d4ed8;border:1px solid #3b82f6;border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:#bfdbfe;font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">🎯 GTT Amount (÷10)</div>
              <div style="font-size:1.3rem;font-weight:800;color:#ffffff;">₹{gtt_amt:,.2f}</div>
            </div>""",
            unsafe_allow_html=True,
        )
    if _tf:
        _cur = st.session_state.get(f"{prefix}_plan_vals") or {}
        _pl = (_tf_plan(_cur["amount"], _cur["n"], _cur["pct"], _cur["sips"])
               if _cur and all(v is not None for v in _cur.values()) else None)

        def _plan_card(title: str, value, sub: str, accent: bool = False) -> str:
            bg, bd = ("#1d4ed8", "#3b82f6") if accent else (card_bg, card_bdr)
            tc, vc, sc = ("#bfdbfe", "#ffffff", "#dbeafe") if accent else (lbl_c, val_c, lbl_c)
            shown = "—" if value is None else f"₹{value:,.2f}"
            return (
                f'<div style="background:{bg};border:1px solid {bd};border-radius:10px;'
                f'padding:0.65rem 1rem;text-align:center;min-height:6.6rem;display:flex;flex-direction:column;'
                f'justify-content:center;box-sizing:border-box;">'
                f'<div style="font-size:0.75rem;color:{tc};font-weight:600;text-transform:uppercase;'
                f'letter-spacing:0.05em;margin-bottom:0.1rem;">{title}</div>'
                f'<div style="font-size:1.3rem;font-weight:800;color:{vc};">{shown}</div>'
                f'<div style="font-size:0.7rem;color:{sc};margin-top:0.15rem;line-height:1.35;">{sub}</div></div>'
            )

        _hint = "Enter all four details"
        _tp1, _tp2, _tp3, _tp4 = st.columns(4)
        with _tp1:
            st.markdown(_plan_card("📦 Total Planned", _pl and _pl["total_planned"],
                                   f"₹{_pl['amount']:,.2f} × {_pl['instruments']} instruments" if _pl else _hint),
                        unsafe_allow_html=True)
        with _tp2:
            st.markdown(_plan_card("🥇 First Investment (each)", _pl and _pl["first"],
                                   (f"{_pl['first_pct']:g}% of ₹{_pl['amount']:,.2f} · ₹{_pl['first_total']:,.2f} across {_pl['instruments']}"
                                    if _pl else _hint)), unsafe_allow_html=True)
        with _tp3:
            st.markdown(_plan_card("🧮 Remaining for SIP (each)", _pl and _pl["remaining"],
                                   (f"₹{_pl['amount']:,.2f} − ₹{_pl['first']:,.2f} · ₹{_pl['remaining_total']:,.2f} across {_pl['instruments']}"
                                    if _pl else _hint)), unsafe_allow_html=True)
        with _tp4:
            st.markdown(_plan_card(f"🔁 SIP per Instalment (÷{_pl['sip_count']})" if _pl else "🔁 SIP per Instalment",
                                   _pl and _pl["sip"],
                                   (f"₹{_pl['remaining']:,.2f} ÷ {_pl['sip_count']} · ₹{_pl['sip_total']:,.2f} across {_pl['instruments']}"
                                    if _pl else _hint), accent=True), unsafe_allow_html=True)
    # Top 5 suggestions are drawn here, right under the calculator, once the scan data is known (below)
    _top5_slot = st.container()

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  RELIANCE\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key=f"{prefix}_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key=f"{prefix}_scan_m")
        with c2:
            st.caption("Use NSE symbols (equity stocks). Data fetched via NSE/Yahoo Finance.")
        if scan_btn and txt.strip():
            st.session_state[f"_{prefix}_pending_scan_name"] = (
                f"{label} — {_now_ist().strftime('%d %b %H:%M')}"
            )
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key=f"{prefix}_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key=f"{prefix}_scan_f")
        with c2:
            _samp = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button(
                "📥 Sample", _samp.to_csv(index=False).encode(),
                "sample_darvas.csv", "text/csv", key=f"{prefix}_sample_dl",
            )
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state[f"_{prefix}_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Trigger fetch ─────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop(f"_{prefix}_pending_scan_name", label)
        st.markdown(
            f"**Fetching {label} data for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_darvas_fetch(symbols, scan_name, ref_date=ref_date_val, prefix=prefix, brand=brand)

    # ── Refresh trigger ───────────────────────────────────────────────────────
    if st.session_state.get(f"{prefix}_do_refresh"):
        st.session_state[f"{prefix}_do_refresh"] = False
        syms = st.session_state.get(f"{prefix}_last_scan_symbols") or [
            d["symbol"] for d in st.session_state.get(f"{prefix}_data", [])
        ]
        if syms:
            _do_darvas_fetch(syms, st.session_state.get(f"{prefix}_active_scan_name") or label,
                             ref_date=ref_date_val, prefix=prefix, brand=brand)
    # ── Results ───────────────────────────────────────────────────────────────
    data = st.session_state.get(f"{prefix}_data", [])
    if not data:
        return

    fetched_at = st.session_state.get(f"{prefix}_last_fetched_at")
    valid      = [d for d in data if not d.get("error")]
    errors     = [d for d in data if d.get("error")]
    _dsn       = st.session_state.get(f"{prefix}_active_scan_name", "")

    # ── Collapsible "GURU Magic BOX Strategy" section ─────────────────────────────
    with st.expander(f"{icon} {label} Strategy", expanded=True):

        _dsn_display = _dsn.rsplit(".", 1)[0] if _dsn and "." in _dsn else _dsn
        if _dsn_display:
            _dsc1, _ = st.columns([1, 2])
            _dsc1.metric("📁 Data Source", _dsn_display)

        # Trading Day = most common ref_date across valid records (actual last trading day)
        _d_dates = [d.get("ref_date") for d in data if d.get("ref_date") and not d.get("error")]
        if _d_dates:
            from collections import Counter as _Ctr
            _trading_day = _Ctr(_d_dates).most_common(1)[0][0]
        else:
            _trading_day = (
                fetched_at.strftime("%Y-%m-%d") if fetched_at and hasattr(fetched_at, "strftime")
                else datetime.now(IST).strftime("%Y-%m-%d")
            )

        mc1, mc2, mc3, mc4 = st.columns(4)
        mc1.metric("Symbols Scanned", len(data))
        mc2.metric("Trading Day",     _trading_day, help=f"Date when data was fetched: {_trading_day}")
        mc3.metric("Loaded OK",       len(valid))
        if fetched_at:
            mc4.metric("Last Fetched", _fmt_ts(fetched_at))

        rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
        with rb1:
            if st.button("💾 Save", use_container_width=True, key=f"{prefix}_save_btn",
                         help="Save current results to your account"):
                if data and st.session_state.get("user"):
                    _u = st.session_state.user["phone_number"]
                    _n = _dsn or label
                    _save_scan(_u, _n, data, scan_type=scan_type)
                    st.toast("✅ Saved! Data will auto-load on your next login.", icon="💾")
        with rb2:
            if st.button("🔄 Refresh", use_container_width=True, key=f"{prefix}_refresh_btn"):
                st.session_state[f"{prefix}_do_refresh"] = True
                st.rerun()
        with rb3:
            _live_btn(prefix, f"{prefix}_do_refresh", f"{prefix}_live_btn")
        with rb4:
            if _is_market_open():
                st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
            else:
                ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
                st.info(
                    f"⏸ Market closed ({ist_now}). "
                    "Live / Refresh fetches the latest official NSE close price."
                )

        st.markdown("---")

        # Results table (collapsible)
        with st.expander(f"📊 {label} Screener Results ({len(data)} stocks)", expanded=True):
            # Build Accumulate lookup from darvas_equity holdings (open positions)
            _acc_buy_price: dict = {}
            if st.session_state.get("user"):
                _acc_phone = st.session_state.user["phone_number"]
                _acc_hlds  = db.get_holdings(_acc_phone, holdings_key)
                _acc_open  = [h for h in _acc_hlds
                              if h.get("transaction_type", "BUY") == "BUY"
                              and (h.get("remaining_qty") or 0) > 0.0001]
                for _ah in sorted(_acc_open, key=lambda x: x.get("buy_date", "")):
                    _acc_buy_price[_ah["symbol"]] = float(_ah.get("buy_price") or 0)

            rows = []
            for d in data:
                pwh_r    = d.get("prev_week_high_rounded")
                units    = None
                if pwh_r and pwh_r > 0 and gtt_amt > 0:
                    units = math.ceil(gtt_amt / pwh_r)
                _cp52  = d.get("current_price")
                _lw52  = d.get("week52_low")
                _pct52 = (round((_cp52 - _lw52) / _lw52 * 100, 2)
                          if _cp52 and _lw52 and _lw52 > 0 else None)
                _pwh_v = d.get("prev_week_high")
                _pct_pwh = (round((_cp52 - _pwh_v) / _pwh_v * 100, 2)
                            if _cp52 and _pwh_v and _pwh_v > 0 else None)

                # Accumulate: check if Prev Wk High is within ±2.75% of latest buy price
                _sym_acc = d.get("symbol", "")
                _pwh_acc = d.get("prev_week_high")
                _bp_acc  = _acc_buy_price.get(_sym_acc)
                if _bp_acc and _pwh_acc:
                    _rl = _bp_acc * (1 - 0.0275)
                    _rh = _bp_acc * (1 + 0.0275)
                    _accumulate = "Not Buy" if _rl <= _pwh_acc <= _rh else "Buy"
                elif _pwh_acc:
                    _accumulate = "Buy"   # no existing position → candidate
                else:
                    _accumulate = "—"

                rows.append({
                    "#":                    d.get("number", ""),
                    "Symbol":               d.get("symbol", ""),
                    "Company":              d.get("company_name", ""),
                    "Current Price (₹)":   d.get("current_price"),
                    "Prev Close (₹)":      d.get("prev_close"),
                    "% Chg":                d.get("pct_change"),
                    "52W Low (₹)":         d.get("week52_low"),
                    "52W Low Date":        d.get("week52_low_date") or "—",
                    "% from 52W Low":      _pct52,
                    "52W High (₹)":        d.get("week52_high"),
                    "52W High Date":       d.get("week52_high_date") or "—",
                    "Zone":                 d.get("zone", "—"),
                    "Prev Wk High (₹)":    d.get("prev_week_high"),
                    "Prev Wk High Date":   d.get("prev_week_high_date") or "—",
                    "% from Prev Wk High": _pct_pwh,
                    "Prev Wk High ₹↑":    pwh_r,
                    "GTT Amt (₹)":         round(gtt_amt, 2) if gtt_amt else None,
                    "Units":                units,
                })

            df_show = pd.DataFrame(rows)
            # Sort by 52W Low Date descending (most recent low first)
            df_show["_sort_ld"] = pd.to_datetime(df_show["52W Low Date"], errors="coerce")
            df_show = (df_show.sort_values("_sort_ld", ascending=False, na_position="last", kind="mergesort")
                              .drop(columns="_sort_ld")
                              .reset_index(drop=True))
            df_show["#"] = range(1, len(df_show) + 1)

            def _zone_color(val):
                if "Green" in str(val):
                    return ("background-color:#166534;color:#bbf7d0;"
                            if dark else "background-color:#dcfce7;color:#14532d;")
                if "Red" in str(val):
                    return ("background-color:#7f1d1d;color:#fecaca;"
                            if dark else "background-color:#fee2e2;color:#991b1b;")
                return ""

            def _pct52_color(_):
                return ("background-color:#78350f;color:#fef08a;"
                        if dark else "background-color:#fef9c3;color:#713f12;")

            def _pct_clr(val):
                try:
                    v = float(val)
                    return "color:#0a8a3a" if v > 0 else ("color:#c62828" if v < 0 else "")
                except Exception:
                    return ""

            _dfmt = {
                "Current Price (₹)":  "{:.2f}",
                "Prev Close (₹)":     "{:.2f}",
                "% Chg":              "{:+.2f}%",
                "52W Low (₹)":        "{:.2f}",
                "52W High (₹)":       "{:.2f}",
                "% from 52W Low":     "{:.2f}%",
                "Prev Wk High (₹)":   "{:.2f}",
                "% from Prev Wk High": "{:+.2f}%",
                "GTT Amt (₹)":        "{:.2f}",
            }
            for _dc in ["52W Low Date", "52W High Date", "Prev Wk High Date"]:
                if _dc in df_show.columns:
                    df_show[_dc] = pd.to_datetime(df_show[_dc], errors="coerce")
                    _dfmt[_dc] = "{:%d-%b-%Y}"

            try:
                styled = (df_show.style
                          .map(_zone_color,  subset=["Zone"])
                          .map(_pct52_color, subset=["% from 52W Low"])
                          .map(_pct_clr,     subset=["% Chg", "% from Prev Wk High"]))
            except AttributeError:
                styled = (df_show.style
                          .applymap(_zone_color,  subset=["Zone"])
                          .applymap(_pct52_color, subset=["% from 52W Low"])
                          .applymap(_pct_clr,     subset=["% Chg", "% from Prev Wk High"]))
            styled = styled.format(_dfmt, na_rep="—")
            # Top 5 suggestions = the first 5 rows of THIS table, drawn in the placeholder under the calculator
            with _top5_slot:
                _render_top_picks(
                    _picks_from_results_table(df_show), key=f"{prefix}_top5", dark=dark,
                    title=f"Top 5 Suggestions — Most Recent 52-Week Lows · {label}",
                    metric_label="% from 52W Low", metric_caption="above its 52-week low", metric_fmt="{:.2f}%",
                    blurb=(f"The top 5 rows of the <b>{label} Screener Results</b> table below — the instruments whose "
                           "52-week low is the most recent, with how far each has risen from that low."),
                    cards_title="Best Value Pick Cards (Top of the Results Table)",
                    must_title="TOP PICK — Most Recent 52-Week Low",
                )
            _evt_dvs = st.dataframe(
                styled, use_container_width=True, hide_index=True,
                on_select="rerun", selection_mode="single-row",
                key=f"{prefix}_main_tbl",
            )
            _dvs_sel = _evt_dvs.selection.rows if hasattr(_evt_dvs, "selection") else []
            _dvs_sym = df_show.iloc[_dvs_sel[0]]["Symbol"] if _dvs_sel else None
            _dv1, _dv2, _dv3 = st.columns(3)
            if _dvs_sym:
                with _dv1:
                    st.link_button("📈 NSE Chart",
                                   f"https://www.nseindia.in/get-quotes/equity?symbol={_dvs_sym}",
                                   use_container_width=True, type="primary")
                with _dv2:
                    st.link_button("📊 TradingView",
                                   f"https://in.tradingview.com/chart/?symbol=NSE%3A{_dvs_sym}&interval=D",
                                   use_container_width=True)
                with _dv3:
                    st.link_button("🔍 Screener.in",
                                   f"https://www.screener.in/company/{_dvs_sym}/",
                                   use_container_width=True)
            else:
                with _dv1:
                    st.button("📈 NSE Chart",    disabled=True, use_container_width=True, key=f"{prefix}_nse_dis")
                with _dv2:
                    st.button("📊 TradingView", disabled=True, use_container_width=True, key=f"{prefix}_tv_dis")
                with _dv3:
                    st.button("🔍 Screener.in", disabled=True, use_container_width=True, key=f"{prefix}_sc_dis")
                st.caption("⬆️ Click a row in the table above to enable navigation buttons")

            if errors:
                with st.expander(f"⚠️ {len(errors)} symbol(s) with errors"):
                    for e in errors:
                        st.error(f"**{e['symbol']}**: {e.get('error', 'Unknown error')}")


def render_general_strategy_screener():
    st.markdown("## 🧭 General Strategy Screener")
    tab_darvas, = st.tabs(["📦 Guru Magic"])
    with tab_darvas:
        _render_darvas_box()



# ── Long Term Holding Stocks Analysis ────────────────────────────────────────

def _render_ltha_analysis() -> None:
    """Long Term Holding Stocks Analysis — price data with reference date."""
    from collections import Counter as _Ctr

    dark    = st.session_state.get("dark_mode", False)
    lbl_c   = "#94a3b8" if dark else "#64748b"

    _auto_restore_scan("ltha_data", _load_ltha_session, "ltha")

    st.markdown("## 📈 Long Term Holding Stocks Analysis")
    st.markdown(
        f"<p style='color:{lbl_c};font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Long-term stock price analysis with reference date support. "
        "Data fetched via NSE / Yahoo Finance.</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_ltha", False):
        st.session_state["ltha_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default("ltha_ref_date", "ltha_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Data is fetched as of this date. Weekends / market holidays automatically fall back to the previous available trading day.",
            key="ltha_date_picker",
        )
        st.session_state.ltha_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    # ── Screener.in Login ─────────────────────────────────────────────────────
    _logged_in = st.session_state.get("ltha_screener_logged_in", False)
    _login_badge = "🟢 Connected" if _logged_in else "🔴 Not connected"
    with st.expander(f"🔐 Screener.in Login  —  {_login_badge}", expanded=not _logged_in):
        st.markdown(
            "<p style='font-size:0.85rem;color:gray;margin-bottom:0.5rem;'>"
            "Enter your Screener.in credentials to fetch Pledged %, RONW and other premium data. "
            "Credentials are stored only for this session and never saved.</p>",
            unsafe_allow_html=True,
        )
        _lc1, _lc2, _lc3 = st.columns([2, 2, 1])
        with _lc1:
            _uname_input = st.text_input(
                "Screener Username / Email",
                value=st.session_state.get("ltha_screener_username", ""),
                placeholder="you@example.com",
                key="ltha_screener_uname_input",
                label_visibility="collapsed",
            )
        with _lc2:
            _pass_input = st.text_input(
                "Screener Password",
                value=st.session_state.get("ltha_screener_password", ""),
                placeholder="Password",
                type="password",
                key="ltha_screener_pass_input",
                label_visibility="collapsed",
            )
        with _lc3:
            _login_btn = st.button("🔑 Login", type="primary", use_container_width=True, key="ltha_screener_login_btn")

        if _login_btn:
            if _uname_input.strip() and _pass_input.strip():
                from src.scrapers.screener_scraper import ScreenerScraper as _SC
                _test_scraper = _SC()
                with st.spinner("Connecting to Screener.in…"):
                    _test_scraper._ensure_session(
                        username=_uname_input.strip(),
                        password=_pass_input.strip(),
                    )
                if _test_scraper._is_authenticated:
                    st.session_state["ltha_screener_username"] = _uname_input.strip()
                    st.session_state["ltha_screener_password"] = _pass_input.strip()
                    st.session_state["ltha_screener_logged_in"] = True
                    st.success("✅ Login successful! All Screener.in data including Pledged % will now be fetched.")
                    st.rerun()
                else:
                    st.error("❌ Login failed. Please check your username and password.")
            else:
                st.warning("Please enter both username and password.")

        if _logged_in:
            _clr1, _clr2 = st.columns([1, 5])
            with _clr1:
                if st.button("🔓 Logout", use_container_width=True, key="ltha_screener_logout_btn"):
                    st.session_state["ltha_screener_username"] = ""
                    st.session_state["ltha_screener_password"] = ""
                    st.session_state["ltha_screener_logged_in"] = False
                    st.rerun()
            with _clr2:
                st.info(f"🟢 Signed in as **{st.session_state.get('ltha_screener_username', '')}**  —  Pledged % and all premium data will be fetched.")

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  RELIANCE\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="ltha_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key="ltha_scan_m")
        with c2:
            st.caption("Use NSE symbols (equity stocks). Data fetched via NSE/Yahoo Finance.")
        if scan_btn and txt.strip():
            st.session_state["_ltha_pending_scan_name"] = (
                f"LTHA — {_now_ist().strftime('%d %b %H:%M')}"
            )
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="ltha_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key="ltha_scan_f")
        with c2:
            _samp = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button(
                "📥 Sample", _samp.to_csv(index=False).encode(),
                "sample_ltha.csv", "text/csv", key="ltha_sample_dl",
            )
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_ltha_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Trigger fetch ─────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_ltha_pending_scan_name", "LTHA Scan")
        st.markdown(
            f"**Fetching data for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_ltha_fetch(symbols, scan_name, ref_date=ref_date_val)

    # ── Refresh trigger ───────────────────────────────────────────────────────
    if st.session_state.get("ltha_do_refresh"):
        st.session_state.ltha_do_refresh = False
        syms = st.session_state.get("ltha_last_scan_symbols") or [
            d["symbol"] for d in st.session_state.get("ltha_data", [])
        ]
        if syms:
            _do_ltha_fetch(syms, st.session_state.get("ltha_active_scan_name") or "LTHA Scan",
                           ref_date=ref_date_val)

    # ── Results ───────────────────────────────────────────────────────────────
    data = st.session_state.get("ltha_data", [])
    if not data:
        return

    fetched_at = st.session_state.get("ltha_last_fetched_at")
    valid      = [d for d in data if not d.get("error")]
    errors     = [d for d in data if d.get("error")]
    _lsn       = st.session_state.get("ltha_active_scan_name", "")

    # ── TOP 20 button trigger ─────────────────────────────────────────────────
    if st.session_state.get("ltha_do_top20"):
        st.session_state.ltha_do_top20 = False
        _t20_valid = [d for d in data if not d.get("error")]
        _t20_sorted = sorted(
            _t20_valid,
            key=lambda x: (x.get("ltvi") is None, x.get("ltvi") or float("inf")),
        )
        _t20_syms = [d["symbol"] for d in _t20_sorted[:20]]
        # Build lookup of Screener.in price fallback
        _scr_prices = {d["symbol"]: d.get("current_price") for d in _t20_sorted[:20]}

        if _t20_syms:
            _t20_slot = st.empty()
            _t20_slot.markdown(
                _spinner_html(f"📡 Fetching 52W High/Low & prices from NSE for top {len(_t20_syms)} stocks…"),
                unsafe_allow_html=True,
            )

            # ── Single-session NSE fetch: ONE session, ONE call per symbol ────────
            import threading as _t20_thr
            _combined = {}
            _comb_lock = _t20_thr.Lock()

            def _nse_parse_dt(raw):
                if not raw:
                    return None
                try:
                    from datetime import datetime as _dtt
                    # NSE returns "24-Dec-2025 00:00:00" — strip time component first
                    s = str(raw).strip().split(" ")[0]
                    for _fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d"):
                        try:
                            return _dtt.strptime(s.title(), _fmt).strftime("%Y-%m-%d")
                        except ValueError:
                            pass
                    return None
                except Exception:
                    return None

            def _sf(v):
                try:
                    return round(float(str(v).replace(",", "")), 2) if v is not None else None
                except Exception:
                    return None

            try:
                # Layer-1 pattern: get session once, call sess.get() directly in workers.
                from nsepython.rahu import _get_nse_session as _gs_t20, headers as _nse_h  # noqa: F401
                _sess_t20 = _nse_in_session()
                _fetch_errs: dict = {}

                def _fetch_full(sym: str) -> None:
                    _last_err = None
                    for _url in (
                        "https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
                        f"?functionName=getSymbolData&marketType=N&series=EQ&symbol={sym}",
                        "https://www.nseindia.in/api/NextApi/apiClient/GetQuoteApi"
                        f"?functionName=getSymbolData&marketType=N&symbol={sym}",
                    ):
                        try:
                            _r = _sess_t20.get(_url, headers=_NSE_IN_HEADERS, timeout=8)
                            if _r.status_code == 200:
                                _j   = _r.json()
                                _eq  = _j.get("equityResponse") or [{}]
                                _row = _eq[0] if _eq else {}
                                _pi   = _row.get("priceInfo")  or {}
                                _meta = _row.get("metaData")   or {}
                                _ord  = _row.get("orderBook")  or {}
                                _trd  = _row.get("tradeInfo")  or {}
                                _cp  = _sf(_ord.get("lastPrice") or _trd.get("lastPrice") or _meta.get("closePrice"))
                                _pc  = _sf(_meta.get("previousClose") or _trd.get("previousPrice") or _trd.get("previousClose"))
                                _pct = _sf(_meta.get("pChange"))
                                if _pct is None and _cp and _pc and _pc > 0:
                                    _pct = round((_cp - _pc) / _pc * 100, 2)
                                with _comb_lock:
                                    _combined[sym] = {
                                        "current_price":    _cp,
                                        "prev_close":       _pc,
                                        "pct_change":       _pct,
                                        # NSE priceInfo — "yearHightDt" is NSE's own typo
                                        "week52_high":      _sf(_pi.get("yearHigh")),
                                        "week52_low":       _sf(_pi.get("yearLow")),
                                        "week52_high_date": _nse_parse_dt(_pi.get("yearHightDt")),
                                        "week52_low_date":  _nse_parse_dt(_pi.get("yearLowDt")),
                                    }
                                return
                            else:
                                _last_err = f"HTTP {_r.status_code}"
                        except Exception as _ex:
                            _last_err = str(_ex)[:80]
                    with _comb_lock:
                        _fetch_errs[sym] = _last_err or "no response"

                with ThreadPoolExecutor(max_workers=20) as _tex:
                    list(_tex.map(_fetch_full, _t20_syms))
            except Exception as _nse_err:
                st.warning(f"⚠️ NSE fetch issue: {_nse_err}")

            # yfinance fallback for symbols NSE couldn't provide 52W data for
            _yf_missing = [s for s in _t20_syms if not _combined.get(s, {}).get("week52_high")]
            if _yf_missing:
                _t20_slot.markdown(
                    _spinner_html(f"📡 yFinance fallback for {len(_yf_missing)} symbols…"),
                    unsafe_allow_html=True,
                )
                try:
                    import yfinance as _yf
                    _yf_lock = _t20_thr.Lock()

                    def _fetch_yf(sym: str) -> None:
                        try:
                            _yhist = _yf.Ticker(f"{sym}.NS").history(period="52wk", auto_adjust=False)
                            if not _yhist.empty:
                                _yclose = _yhist["Close"]
                                _yh = round(float(_yclose.max()), 2)
                                _yl = round(float(_yclose.min()), 2)
                                _yhdt = _yclose.idxmax()
                                _yldt = _yclose.idxmin()
                                _yclean = _yclose.dropna()
                                _ypc  = round(float(_yclean.iloc[-1]), 2) if not _yclean.empty else None
                                with _yf_lock:
                                    _ex = _combined.setdefault(sym, {})
                                    _ex.update({
                                        "week52_high":      _yh,
                                        "week52_low":       _yl,
                                        "week52_high_date": str(_yhdt.date()) if pd.notna(_yhdt) else None,
                                        "week52_low_date":  str(_yldt.date()) if pd.notna(_yldt) else None,
                                    })
                                    if not _ex.get("prev_close"):
                                        _ex["prev_close"] = _ypc
                        except Exception:
                            pass

                    with ThreadPoolExecutor(max_workers=10) as _yex:
                        list(_yex.map(_fetch_yf, _yf_missing))
                except Exception:
                    pass

            # Fallback: for any symbol still missing current price, use Screener.in price
            for _sym in _t20_syms:
                if _sym not in _combined:
                    _combined[_sym] = {}
                if not _combined[_sym].get("current_price") and _scr_prices.get(_sym):
                    _combined[_sym]["current_price"] = _scr_prices[_sym]

            # Compute pct_change for any symbol where NSE didn't return it
            for _sym in _t20_syms:
                _d = _combined.get(_sym, {})
                if _d.get("pct_change") is None and _d.get("current_price") and _d.get("prev_close"):
                    _pc_v = _d["prev_close"]
                    _cp_v = _d["current_price"]
                    if _pc_v > 0:
                        _d["pct_change"] = round((_cp_v - _pc_v) / _pc_v * 100, 2)

            # RSI-14 fetch for all top 20 symbols via yfinance
            try:
                import yfinance as _yf_rsi
                _rsi_lock = _t20_thr.Lock()

                def _fetch_rsi(sym: str) -> None:
                    try:
                        # Use 1y of history — Wilder's EMA (com=13) needs ~200+ bars to converge
                        _rh = _yf_rsi.Ticker(f"{sym}.NS").history(period="1y", auto_adjust=False)
                        if not _rh.empty:
                            _rc = _rh["Close"].dropna()
                            if len(_rc) >= 15:
                                _rd = _rc.diff().dropna()
                                _gain = _rd.clip(lower=0)
                                _loss = (-_rd.clip(upper=0))
                                # com=13 ≡ alpha=1/14 — same as RSIFetcher._calc_rsi_series
                                _avg_g = _gain.ewm(com=13, adjust=False).mean()
                                _avg_l = _loss.ewm(com=13, adjust=False).mean()
                                _lv = _avg_l.iloc[-1]
                                _rsi_v = round(100 - 100 / (1 + _avg_g.iloc[-1] / _lv), 2) if _lv > 0 else 100.0
                                with _rsi_lock:
                                    _combined.setdefault(sym, {})["rsi"] = _rsi_v
                    except Exception:
                        pass

                with ThreadPoolExecutor(max_workers=10) as _rsiex:
                    list(_rsiex.map(_fetch_rsi, _t20_syms))
            except Exception:
                pass

            st.session_state.ltha_52w_data      = _combined
            st.session_state.ltha_top20_fetched = True
            _t20_slot.empty()

    # ── Top 20 Stocks — 52-Week High/Low & Zone (NSE Data) ───────────────────
    # Auto-restore saved snapshot so the table reappears after login/refresh
    if not st.session_state.get("ltha_top20_fetched") and st.session_state.get("user"):
        _t20_phone = st.session_state.user["phone_number"]
        _t20_saved = db.get_scan_sessions(_t20_phone, limit=1, scan_type="ltha_top20")
        if _t20_saved:
            _t20_restored: dict = {}
            for _rr in json.loads(_t20_saved[0]["results_json"]):
                _rs = _rr.get("Symbol")
                if _rs:
                    _t20_restored[_rs] = {
                        "current_price":    _rr.get("Current Price"),
                        "prev_close":       _rr.get("Prev Close"),
                        "pct_change":       _rr.get("% Day Change"),
                        "week52_high":      _rr.get("52W High (₹)"),
                        "week52_low":       _rr.get("52W Low (₹)"),
                        "week52_high_date": _rr.get("52W High Date"),
                        "week52_low_date":  _rr.get("52W Low Date"),
                        "rsi":              _rr.get("RSI"),
                    }
            st.session_state["ltha_52w_data"]      = _t20_restored
            st.session_state["ltha_top20_fetched"] = True

    _ltha_w52_map = st.session_state.get("ltha_52w_data", {})
    _ltha_valid   = [d for d in data if not d.get("error")]
    _ltha_sorted  = sorted(
        _ltha_valid,
        key=lambda x: (x.get("ltvi") is None, x.get("ltvi") or float("inf")),
    )
    _ltha_top20 = _ltha_sorted[:20]

    if _ltha_top20 and st.session_state.get("ltha_top20_fetched"):
        _nd_c1, _nd_c2, _nd_c3 = st.columns([4, 1, 1])
        with _nd_c1:
            st.markdown("**📊 Top 20 Stocks — 52-Week High/Low & Zone (NSE Data)**")
        with _nd_c2:
            if st.button("🔄 NSE Data", key="ltha_nse_data_btn", use_container_width=True,
                         help="Re-fetch NSE live data for top 20 stocks"):
                st.session_state.ltha_do_top20 = True
                st.rerun()
        with _nd_c3:
            _save_placeholder = st.empty()   # Save button placed here, filled after rows built
        _lt20_rows = []
        for _i, _d in enumerate(_ltha_top20, start=1):
            _w52  = _ltha_w52_map.get(_d.get("symbol"), {})
            _w52h = _w52.get("week52_high")
            _w52l = _w52.get("week52_low")
            _w52hd = _w52.get("week52_high_date") or "—"
            _w52ld = _w52.get("week52_low_date")  or "—"
            _cp   = _w52.get("current_price") or _d.get("current_price")
            _pc   = _w52.get("prev_close")
            _pct  = _w52.get("pct_change")
            if _w52ld != "—" and _w52hd != "—":
                _zone = "🟢 Green" if _w52ld >= _w52hd else "🔴 Red"
            else:
                _zone = "—"
            _pct_from_low = (
                round((_cp - _w52l) / _w52l * 100, 2)
                if _cp and _w52l and _w52l > 0 else None
            )
            _lt20_rows.append({
                "Rank":             _i,
                "Symbol":           _d.get("symbol"),
                "Company Name":     _d.get("company_name") or _d.get("symbol"),
                "Current Price":    _cp,
                "Prev Close":       _pc,
                "% Day Change":     _pct,
                "52W Low (₹)":      _w52l,
                "52W Low Date":     _w52ld,
                "52W High (₹)":     _w52h,
                "52W High Date":    _w52hd,
                "% Above 52W Low":  _pct_from_low,
                "Zone":             _zone,
                "RSI":              _w52.get("rsi"),
            })

        _df_lt20 = pd.DataFrame(_lt20_rows)
        for _col in ["Current Price", "Prev Close", "% Day Change", "52W Low (₹)", "52W High (₹)", "% Above 52W Low", "RSI"]:
            if _col in _df_lt20.columns:
                _df_lt20[_col] = pd.to_numeric(_df_lt20[_col], errors="coerce")

        # Sort: RSI asc → Zone desc (Green first) → % Above 52W Low asc
        _df_lt20["_zone_key"] = _df_lt20["Zone"].map({"🟢 Green": 0, "🔴 Red": 1}).fillna(2)
        _df_lt20 = _df_lt20.sort_values(
            ["RSI", "_zone_key", "% Above 52W Low"],
            ascending=[True, True, True],
            na_position="last",
        ).drop(columns=["_zone_key"]).reset_index(drop=True)

        def _lt20_pct_color(col):
            return [
                f"color: {'#dc2626' if (pd.notna(v) and v < 0) else '#16a34a'}; font-weight: 700"
                if pd.notna(v) else ""
                for v in col
            ]

        def _lt20_zone_color(col):
            _out = []
            for v in col:
                if "Green" in str(v):
                    _out.append("color: #16a34a; font-weight: 700")
                elif "Red" in str(v):
                    _out.append("color: #dc2626; font-weight: 700")
                else:
                    _out.append("")
            return _out

        def _lt20_rsi_color(col):
            _out = []
            for v in col:
                if pd.notna(v):
                    if v <= 30:
                        _out.append("color: #16a34a; font-weight: 700")   # oversold → green
                    elif v >= 70:
                        _out.append("color: #dc2626; font-weight: 700")   # overbought → red
                    else:
                        _out.append("color: #d97706; font-weight: 600")   # neutral → amber
                else:
                    _out.append("")
            return _out

        _styled_lt20 = (
            _df_lt20.style
            .format({
                "Current Price":   lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "Prev Close":      lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "% Day Change":    lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
                "52W Low (₹)":     lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "52W High (₹)":    lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "% Above 52W Low": lambda v: f"{v:+.2f}%" if pd.notna(v) else "—",
                "RSI":             lambda v: f"{v:.1f}" if pd.notna(v) else "—",
            }, na_rep="—")
            .apply(_lt20_pct_color, subset=["% Day Change", "% Above 52W Low"])
            .apply(_lt20_zone_color, subset=["Zone"])
            .apply(_lt20_rsi_color, subset=["RSI"])
        )
        _evt_lt20 = st.dataframe(
            _styled_lt20, hide_index=True, use_container_width=True,
            on_select="rerun", selection_mode="single-row",
            key="ltha_top20_df",
        )
        with _save_placeholder:
            if st.button("💾 Save", key="ltha_top20_save_btn", use_container_width=True,
                         help="Save this table to your account — visible next login"):
                _sv_phone = st.session_state.user["phone_number"]
                db.save_scan_session(_sv_phone, "ltha_top20_snapshot", _lt20_rows, scan_type="ltha_top20")
                st.toast("✅ Top 20 saved!", icon="💾")
        # Row selection → navigation buttons
        _t20_sel_rows = _evt_lt20.selection.rows if hasattr(_evt_lt20, "selection") else []
        _t20_sel_sym  = _df_lt20.iloc[_t20_sel_rows[0]]["Symbol"] if _t20_sel_rows else None
        _t20_nb1, _t20_nb2, _t20_nb3 = st.columns(3)
        if _t20_sel_sym:
            st.caption(f"Selected: **{_t20_sel_sym}**")
            with _t20_nb1:
                st.link_button("📈 NSE Chart",
                    f"https://www.nseindia.in/get-quotes/equity?symbol={_t20_sel_sym}",
                    use_container_width=True, type="primary")
            with _t20_nb2:
                st.link_button("📊 TradingView",
                    f"https://in.tradingview.com/chart/?symbol=NSE%3A{_t20_sel_sym}&interval=D",
                    use_container_width=True)
            with _t20_nb3:
                st.link_button("🔍 Screener.in",
                    f"https://www.screener.in/company/{_t20_sel_sym}/",
                    use_container_width=True)
        else:
            with _t20_nb1:
                st.button("📈 NSE Chart", disabled=True, use_container_width=True, key="lt20_nse_dis")
            with _t20_nb2:
                st.button("📊 TradingView", disabled=True, use_container_width=True, key="lt20_tv_dis")
            with _t20_nb3:
                st.button("🔍 Screener.in", disabled=True, use_container_width=True, key="lt20_scr_dis")
            st.caption("⬆️ Click a row to select a stock, then use the buttons above to open it")
        st.markdown("---")

    with st.expander("📈 Long Term Holding Stocks Analysis", expanded=True):
        _lsn_display = _lsn.rsplit(".", 1)[0] if _lsn and "." in _lsn else _lsn
        if _lsn_display:
            _lsc1, _ = st.columns([1, 2])
            _lsc1.metric("📁 Data Source", _lsn_display)

        _l_dates = [d.get("ref_date") for d in data if d.get("ref_date") and not d.get("error")]
        if _l_dates:
            _trading_day = _Ctr(_l_dates).most_common(1)[0][0]
        else:
            _trading_day = (
                fetched_at.strftime("%Y-%m-%d") if fetched_at and hasattr(fetched_at, "strftime")
                else datetime.now(IST).strftime("%Y-%m-%d")
            )

        mc1, mc2, mc3, mc4 = st.columns(4)
        mc1.metric("Symbols Scanned", len(data))
        mc2.metric("Trading Day",     _trading_day, help=f"Last actual trading date in data: {_trading_day}")
        mc3.metric("Loaded OK",       len(valid))
        if fetched_at:
            mc4.metric("Last Fetched", _fmt_ts(fetched_at))

        rb1, rb2, rb3, rb4, rb5 = st.columns([1, 1, 1, 1, 2])
        with rb1:
            if st.button("💾 Save", use_container_width=True, key="ltha_save_btn",
                         help="Save current results to your account"):
                if data and st.session_state.get("user"):
                    _u = st.session_state.user["phone_number"]
                    _n = _lsn or "LTHA Scan"
                    _save_scan(_u, _n, data, scan_type="ltha")
                    st.toast("✅ Saved! Data will auto-load on your next login.", icon="💾")
        with rb2:
            if st.button("🔄 Refresh", use_container_width=True, key="ltha_refresh_btn"):
                st.session_state.ltha_do_refresh = True
                st.rerun()
        with rb3:
            _live_btn("ltha", "ltha_do_refresh", "ltha_live_btn")
        with rb4:
            if st.button("📊 TOP 20", use_container_width=True, key="ltha_top20_btn",
                         type="primary", help="Fetch 52W High/Low & Zone for top 20 stocks from NSE"):
                st.session_state.ltha_do_top20 = True
                st.rerun()
        with rb5:
            if _is_market_open():
                st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
            else:
                ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
                st.info(
                    f"⏸ Market closed ({ist_now}). "
                    "Live / Refresh fetches the latest official NSE close price."
                )

        st.markdown("---")

        # ── Table ─────────────────────────────────────────────────────────────
        rows = []
        for d in data:
            _pb    = d.get("pb_ratio")
            _pe    = d.get("stock_pe")
            _pronw = d.get("pronw")
            _pnsps = d.get("pnsps")
            _ltvi  = d.get("ltvi")
            rows.append({
                "#":                    d.get("number"),
                "Symbol":               d.get("symbol"),
                "Company Name":         d.get("company_name") or d.get("symbol"),
                "Sector":               d.get("sector") or "—",
                "Current Price (₹)":    d.get("current_price"),
                "Market Cap (Cr)":      d.get("market_cap_cr"),
                "Book Value (₹)":       d.get("book_value"),
                "RONW":                 d.get("ronw"),
                "Pledged %":            d.get("pledged_pct"),
                "EPS (₹)":              d.get("eps"),
                "Enterprise Value (Cr)":d.get("enterprise_value_cr"),
                "Sales (Cr)":           d.get("revenue_cr"),
                "NSPS (₹)":             d.get("nsps"),
                "P/B":                  _pb,
                "P/E":                  _pe,
                "PRONW":                _pronw,
                "PNSPS":                _pnsps,
                "LTVI":                 _ltvi,
            })

        df_ltha = pd.DataFrame(rows)
        _num_cols = [
            "Current Price (₹)", "Market Cap (Cr)", "Book Value (₹)", "RONW",
            "Pledged %", "EPS (₹)", "Enterprise Value (Cr)", "Sales (Cr)", "NSPS (₹)",
            "P/B", "P/E", "PRONW", "PNSPS", "LTVI",
        ]
        for _col in _num_cols:
            if _col in df_ltha.columns:
                df_ltha[_col] = pd.to_numeric(df_ltha[_col], errors="coerce")

        # Sort: LTVI ascending first, then Market Cap descending
        df_ltha = df_ltha.sort_values(
            ["LTVI", "Market Cap (Cr)"],
            ascending=[True, False],
            na_position="last",
        ).reset_index(drop=True)

        def _ltha_num_fmt(v):
            return f"{v:,.2f}" if pd.notna(v) else "—"

        styled_ltha = (
            df_ltha.style
            .format({
                "Current Price (₹)":     lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "Market Cap (Cr)":        _ltha_num_fmt,
                "Book Value (₹)":         lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "RONW":                   _ltha_num_fmt,
                "Pledged %":              lambda v: f"{v:.2f}%" if pd.notna(v) else "—",
                "EPS (₹)":                lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "Enterprise Value (Cr)":  _ltha_num_fmt,
                "Sales (Cr)":             _ltha_num_fmt,
                "NSPS (₹)":               lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "P/B":                    _ltha_num_fmt,
                "P/E":                    _ltha_num_fmt,
                "PRONW":                  _ltha_num_fmt,
                "PNSPS":                  _ltha_num_fmt,
                "LTVI":                   _ltha_num_fmt,
            }, na_rep="—")
        )
        evt_ltha = st.dataframe(
            styled_ltha, hide_index=True, use_container_width=True,
            on_select="rerun", selection_mode="single-row",
            key="ltha_analysis_df",
        )
        # Row selection → navigation buttons
        _ltha_sel_rows = evt_ltha.selection.rows if hasattr(evt_ltha, "selection") else []
        _ltha_sel_sym  = df_ltha.iloc[_ltha_sel_rows[0]]["Symbol"] if _ltha_sel_rows else None
        _lnb1, _lnb2, _lnb3 = st.columns(3)
        if _ltha_sel_sym:
            st.caption(f"Selected: **{_ltha_sel_sym}**")
            with _lnb1:
                st.link_button("📈 NSE Chart",
                    f"https://www.nseindia.in/get-quotes/equity?symbol={_ltha_sel_sym}",
                    use_container_width=True, type="primary")
            with _lnb2:
                st.link_button("📊 TradingView",
                    f"https://in.tradingview.com/chart/?symbol=NSE%3A{_ltha_sel_sym}&interval=D",
                    use_container_width=True)
            with _lnb3:
                st.link_button("🔍 Screener.in",
                    f"https://www.screener.in/company/{_ltha_sel_sym}/",
                    use_container_width=True)
        else:
            with _lnb1:
                st.button("📈 NSE Chart", disabled=True, use_container_width=True, key="ltha_nse_dis")
            with _lnb2:
                st.button("📊 TradingView", disabled=True, use_container_width=True, key="ltha_tv_dis")
            with _lnb3:
                st.button("🔍 Screener.in", disabled=True, use_container_width=True, key="ltha_scr_dis")
            st.caption("⬆️ Click a row to select a stock, then use the buttons above to open it")

    if errors:
        with st.expander(f"⚠️ {len(errors)} symbol(s) with errors"):
            for d in errors:
                st.warning(f"{d.get('symbol')}: {d.get('error')}")


def _render_ltha_equity_holdings() -> None:
    """My Holdings tab within LTHA — Equity only, with exclusive Save BUY button."""
    st.markdown("## 💼 My Holdings — Equity")
    _render_holdings_tab("equity")


def render_ltha() -> None:
    """LTHA — two-tab wrapper: LTHA Analysis + My Holdings."""
    _tab_ltha, _tab_holdings = st.tabs(["📈 LTHA Analysis", "💼 My Holdings"])
    with _tab_ltha:
        _render_ltha_analysis()
    with _tab_holdings:
        _render_ltha_equity_holdings()


def render_valuation_stocks() -> None:
    """Valuation Stocks Analysis — same infrastructure as LTHA; columns TBD."""
    from collections import Counter as _Ctr

    dark  = st.session_state.get("dark_mode", False)
    lbl_c = "#94a3b8" if dark else "#64748b"

    _auto_restore_scan("valuation_data", _load_valuation_session, "valuation_stocks")

    st.markdown("## 📊 Valuation Stocks Analysis")
    st.markdown(
        f"<p style='color:{lbl_c};font-size:0.9rem;margin-bottom:0.5rem;'>"
        "Valuation-based stock analysis. Data fetched via Screener.in.</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_valuation", False):
        st.session_state["valuation_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default("valuation_ref_date", "valuation_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Data is fetched as of this date.",
            key="valuation_date_picker",
        )
        st.session_state.valuation_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    # ── Screener.in Login ─────────────────────────────────────────────────────
    _logged_in   = st.session_state.get("valuation_screener_logged_in", False)
    _login_badge = "🟢 Connected" if _logged_in else "🔴 Not connected"
    with st.expander(f"🔐 Screener.in Login  —  {_login_badge}", expanded=not _logged_in):
        st.markdown(
            "<p style='font-size:0.85rem;color:gray;margin-bottom:0.5rem;'>"
            "Enter your Screener.in credentials to fetch premium data. "
            "Credentials are stored only for this session and never saved.</p>",
            unsafe_allow_html=True,
        )
        _lc1, _lc2, _lc3 = st.columns([2, 2, 1])
        with _lc1:
            _uname_input = st.text_input(
                "Screener Username / Email",
                value=st.session_state.get("valuation_screener_username", ""),
                placeholder="you@example.com",
                key="valuation_screener_uname_input",
                label_visibility="collapsed",
            )
        with _lc2:
            _pass_input = st.text_input(
                "Screener Password",
                value=st.session_state.get("valuation_screener_password", ""),
                placeholder="Password",
                type="password",
                key="valuation_screener_pass_input",
                label_visibility="collapsed",
            )
        with _lc3:
            _login_btn = st.button("🔑 Login", type="primary", use_container_width=True, key="valuation_screener_login_btn")

        if _login_btn:
            if _uname_input.strip() and _pass_input.strip():
                from src.scrapers.screener_scraper import ScreenerScraper as _SC
                _test_scraper = _SC()
                with st.spinner("Connecting to Screener.in…"):
                    _test_scraper._ensure_session(
                        username=_uname_input.strip(),
                        password=_pass_input.strip(),
                    )
                if _test_scraper._is_authenticated:
                    st.session_state["valuation_screener_username"] = _uname_input.strip()
                    st.session_state["valuation_screener_password"] = _pass_input.strip()
                    st.session_state["valuation_screener_logged_in"] = True
                    st.success("✅ Login successful! All Screener.in data will now be fetched.")
                    st.rerun()
                else:
                    st.error("❌ Login failed. Please check your username and password.")
            else:
                st.warning("Please enter both username and password.")

        if _logged_in:
            _clr1, _clr2 = st.columns([1, 5])
            with _clr1:
                if st.button("🔓 Logout", use_container_width=True, key="valuation_screener_logout_btn"):
                    st.session_state["valuation_screener_username"] = ""
                    st.session_state["valuation_screener_password"] = ""
                    st.session_state["valuation_screener_logged_in"] = False
                    st.rerun()
            with _clr2:
                st.info(f"🟢 Signed in as **{st.session_state.get('valuation_screener_username', '')}**")

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    with tab_manual:
        txt = st.text_area(
            "Stock symbols",
            placeholder="Single stock:  RELIANCE\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
            height=100,
            label_visibility="collapsed",
            key="valuation_manual_input",
        )
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key="valuation_scan_m")
        with c2:
            st.caption("Use NSE symbols (equity stocks). Data fetched via Screener.in.")
        if scan_btn and txt.strip():
            st.session_state["_valuation_pending_scan_name"] = (
                f"Valuation — {_now_ist().strftime('%d %b %H:%M')}"
            )
            symbols = _parser.parse_text_input(txt)

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="valuation_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key="valuation_scan_f")
        with c2:
            _samp = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button(
                "📥 Sample", _samp.to_csv(index=False).encode(),
                "sample_valuation.csv", "text/csv", key="valuation_sample_dl",
            )
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line.")
        if scan_f and up:
            st.session_state["_valuation_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # ── Trigger fetch ─────────────────────────────────────────────────────────
    if symbols:
        scan_name = st.session_state.pop("_valuation_pending_scan_name", "Valuation Scan")
        st.markdown(
            f"**Fetching data for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_valuation_fetch(symbols, scan_name, ref_date=ref_date_val)

    # ── Refresh trigger ───────────────────────────────────────────────────────
    if st.session_state.get("valuation_do_refresh"):
        st.session_state.valuation_do_refresh = False
        syms = st.session_state.get("valuation_last_scan_symbols") or [
            d["symbol"] for d in st.session_state.get("valuation_data", [])
        ]
        if syms:
            _do_valuation_fetch(syms,
                                st.session_state.get("valuation_active_scan_name") or "Valuation Scan",
                                ref_date=ref_date_val)

    # ── Results ───────────────────────────────────────────────────────────────
    data = st.session_state.get("valuation_data", [])
    if not data:
        return

    fetched_at = st.session_state.get("valuation_last_fetched_at")
    valid      = [d for d in data if not d.get("error")]
    errors     = [d for d in data if d.get("error")]
    _vsn       = st.session_state.get("valuation_active_scan_name", "")

    with st.expander("📊 Valuation Stocks Analysis", expanded=True):
        _vsn_display = _vsn.rsplit(".", 1)[0] if _vsn and "." in _vsn else _vsn
        if _vsn_display:
            _vsc1, _ = st.columns([1, 2])
            _vsc1.metric("📁 Data Source", _vsn_display)

        _v_dates = [d.get("ref_date") for d in data if d.get("ref_date") and not d.get("error")]
        if _v_dates:
            _trading_day = _Ctr(_v_dates).most_common(1)[0][0]
        else:
            _trading_day = (
                fetched_at.strftime("%Y-%m-%d") if fetched_at and hasattr(fetched_at, "strftime")
                else datetime.now(IST).strftime("%Y-%m-%d")
            )

        mc1, mc2, mc3, mc4 = st.columns(4)
        mc1.metric("Symbols Scanned", len(data))
        mc2.metric("Trading Day",     _trading_day)
        mc3.metric("Loaded OK",       len(valid))
        if fetched_at:
            mc4.metric("Last Fetched", _fmt_ts(fetched_at))

        rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
        with rb1:
            if st.button("💾 Save", use_container_width=True, key="valuation_save_btn",
                         help="Save current results to your account"):
                if data and st.session_state.get("user"):
                    _u = st.session_state.user["phone_number"]
                    _n = _vsn or "Valuation Scan"
                    _save_scan(_u, _n, data, scan_type="valuation")
                    st.toast("✅ Saved!", icon="💾")
        with rb2:
            if st.button("🔄 Refresh", use_container_width=True, key="valuation_refresh_btn"):
                st.session_state.valuation_do_refresh = True
                st.rerun()
        with rb3:
            _live_btn("valuation", "valuation_do_refresh", "valuation_live_btn")
        with rb4:
            if _is_market_open():
                st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
            else:
                ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
                st.info(
                    f"⏸ Market closed ({ist_now}). "
                    "Live / Refresh fetches the latest official NSE close price."
                )

        st.markdown("---")

        # ── Table (placeholder columns — user will specify later) ─────────────
        rows = []
        for d in data:
            rows.append({
                "#":               d.get("number"),
                "Symbol":          d.get("symbol"),
                "Company Name":    d.get("company_name") or d.get("symbol"),
                "Sector":          d.get("sector") or "—",
                "Current Price (₹)": d.get("current_price"),
                "Market Cap (Cr)": d.get("market_cap_cr"),
            })

        df_val = pd.DataFrame(rows)
        for _col in ["Current Price (₹)", "Market Cap (Cr)"]:
            if _col in df_val.columns:
                df_val[_col] = pd.to_numeric(df_val[_col], errors="coerce")

        styled_val = (
            df_val.style
            .format({
                "Current Price (₹)": lambda v: f"₹{v:,.2f}" if pd.notna(v) else "—",
                "Market Cap (Cr)":   lambda v: f"{v:,.2f}"  if pd.notna(v) else "—",
            }, na_rep="—")
        )
        st.dataframe(styled_val, hide_index=True, use_container_width=True)
        st.info("ℹ️ Additional valuation columns will be added here as per requirements.", icon="📋")

    if errors:
        with st.expander(f"⚠️ {len(errors)} symbol(s) with errors"):
            for d in errors:
                st.warning(f"{d.get('symbol')}: {d.get('error')}")



# ── GURU Magic BOX Strategy (NSE REIT & InvIT Tracker) ───────────────────

def _render_reit_invit_tracker():
    """REIT & InvIT Tracker — bhavcopy-powered scanner with Guru-Magic-style UI."""
    import math as _math

    dark     = st.session_state.get("dark_mode", False)
    card_bg  = "#1e293b" if dark else "#f8fafc"
    card_bdr = "#334155" if dark else "#e2e8f0"
    lbl_c    = "#94a3b8" if dark else "#64748b"
    val_c    = "#f1f5f9" if dark else "#0f172a"

    # Session state defaults
    st.session_state.setdefault("reit_data",              [])
    st.session_state.setdefault("reit_active_scan_name",  "")
    st.session_state.setdefault("reit_last_scan_symbols", [])
    st.session_state.setdefault("reit_fetched_at",        None)
    st.session_state.setdefault("reit_do_refresh",        False)
    st.session_state.setdefault("reit_ref_date",          None)

    # Restore last user scan from DB on browser/session refresh — no re-fetch needed
    _auto_restore_scan("reit_data", _load_reit_session, "reit")

    st.markdown(
        f"<p style='color:{lbl_c};font-size:0.9rem;margin-bottom:0.5rem;'>"
        "NSE REIT & InvIT Tracker — enter symbols or upload a CSV/Excel file to fetch data.</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop("_live_pending_reit", False):
        st.session_state["reit_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default("reit_ref_date", "reit_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date",
            value=saved_date,
            max_value=today,
            help="Bhavcopy data is calculated as of this date. Weekends / holidays fall back to the previous available trading day.",
            key="reit_date_picker",
        )
        st.session_state.reit_ref_date = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Investment Calculator (always visible: independent of scan results) ────────
    st.markdown("### 💰 Investment Calculator")
    _tf_seed_state("reit")
    inv_col, _c2, _c3, _c4 = st.columns(4)
    with inv_col:
        _amt = st.number_input(
            "💰 Amount to Invest (₹)", min_value=0.0, value=None, step=1000.0, format="%.2f",
            key=_tf_keys("reit")["amount"])
    invest_amt = float(_amt or 0.0)
    st.session_state["reit_plan_vals"] = {"amount": _amt}
    _tf_controls("reit")

    gtt_amt = invest_amt / 10 if invest_amt else 0.0

    crd1, crd2 = st.columns(2)
    with crd1:
        st.markdown(
            f"""<div style="background:{card_bg};border:1px solid {card_bdr};border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:{lbl_c};font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">💰 Amount to Invest</div>
              <div style="font-size:1.3rem;font-weight:800;color:{val_c};">₹{invest_amt:,.2f}</div>
            </div>""",
            unsafe_allow_html=True,
        )
    with crd2:
        st.markdown(
            f"""<div style="background:#1d4ed8;border:1px solid #3b82f6;border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:#bfdbfe;font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">🎯 GTT Amount (÷10)</div>
              <div style="font-size:1.3rem;font-weight:800;color:#ffffff;">₹{gtt_amt:,.2f}</div>
            </div>""",
            unsafe_allow_html=True,
        )
    _top5_slot = st.container()          # Top 5 suggestions are drawn here, right under the calculator

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []

    _default_syms = [e["symbol"] for e in _nd.SYMBOL_REGISTRY]

    with tab_manual:
        txt = st.text_area(
            "REIT / InvIT symbols",
            placeholder=(
                "Enter NSE symbols to scan\n"
                "Single:    EMBASSY\n"
                "Multiple:  EMBASSY, MINDSPACE, INDIGRID, CAPINVIT\n"
                "One per line also works"
            ),
            height=100,
            label_visibility="collapsed",
            key="reit_manual_input",
        )
        c1, c2, c3 = st.columns([1, 2, 4])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key="reit_scan_m")
        with c2:
            scan_all = st.button(f"📚 Scan all {len(_default_syms)} supported", use_container_width=True,
                                 key="reit_scan_all",
                                 help="Scan every REIT/InvIT this tracker supports: " + ", ".join(_default_syms))
        with c3:
            st.caption("Use NSE symbols exactly as listed on NSE India. Data fetched from the official NSE MCP / NSE quote API.")
        if scan_all:
            symbols = list(_default_syms)
            st.session_state["_reit_pending_scan_name"] = (
                f"REIT & InvIT (all {len(symbols)}) — {_now_ist().strftime('%d %b %H:%M')}"
            )
        elif scan_btn:
            if not txt.strip():
                st.warning("⚠️ Please enter at least one symbol.")
            else:
                symbols = _parser.parse_text_input(txt)
                st.session_state["_reit_pending_scan_name"] = (
                    f"REIT & InvIT — {_now_ist().strftime('%d %b %H:%M')}"
                )

    with tab_file:
        up = st.file_uploader(
            "Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
            label_visibility="collapsed", key="reit_file_uploader",
        )
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key="reit_scan_f")
        with c2:
            _samp = pd.DataFrame({
                "Symbol": ["EMBASSY", "MINDSPACE", "INDIGRID", "PGINVIT", "CAPINVIT"],
                "Series": ["RR",      "RR",        "IV",       "IV",      "IV"],
            })
            st.download_button(
                "📥 Sample", _samp.to_csv(index=False).encode(),
                "sample_reit_invit.csv", "text/csv", key="reit_sample_dl",
            )
        with c3:
            st.caption("CSV/Excel: 'Symbol' + optional 'Series' column (RR for REITs, IV/IL for InvITs). TXT: one per line.")
        if scan_f and up:
            sym_series = _parser.parse_file_with_series(up)
            symbols    = list(sym_series.keys())
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")
            else:
                st.session_state["_reit_pending_scan_name"]   = up.name
                st.session_state["_reit_pending_series_map"]  = sym_series

    # ── Trigger fetch ─────────────────────────────────────────────────────────
    if symbols:
        scan_name  = st.session_state.pop("_reit_pending_scan_name", "REIT & InvIT")
        series_map = st.session_state.pop("_reit_pending_series_map", None)
        st.markdown(
            f"**Fetching NSE quote data for {len(symbols)} symbol(s):** "
            f"{', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}"
        )
        _do_reit_fetch(symbols, scan_name, ref_date=ref_date_val, series_map=series_map)

    # ── Refresh trigger ───────────────────────────────────────────────────────
    if st.session_state.get("reit_do_refresh"):
        st.session_state.reit_do_refresh = False
        st.session_state["_reit_session_fetched"] = True  # prevents double-fetch below
        syms = st.session_state.get("reit_last_scan_symbols") or _default_syms
        _do_reit_fetch(
            syms,
            st.session_state.get("reit_active_scan_name") or "REIT & InvIT",
            ref_date=ref_date_val,
        )

    # ── Results ───────────────────────────────────────────────────────────────
    data = st.session_state.get("reit_data", [])
    if not data:
        return

    fetched_at = st.session_state.get("reit_fetched_at")
    valid  = [d for d in data if not d.get("error")]
    errors = [d for d in data if d.get("error")]
    _rsn   = st.session_state.get("reit_active_scan_name", "")

    with st.expander("🏢 REIT & InvIT Tracker Results", expanded=True):

        _rsn_display = _rsn.rsplit(".", 1)[0] if _rsn and "." in _rsn else _rsn
        if _rsn_display and not _rsn_display.startswith("__"):
            _rsc1, _ = st.columns([1, 2])
            _rsc1.metric("📁 Data Source", _rsn_display)

        _r_dates = [d.get("Current Date") for d in data if d.get("Current Date") and not d.get("error")]
        if _r_dates:
            from collections import Counter as _Ctr2
            _trading_day = str(_Ctr2([str(x) for x in _r_dates]).most_common(1)[0][0])
        else:
            _trading_day = datetime.now(IST).strftime("%Y-%m-%d")

        mc1, mc2, mc3, mc4 = st.columns(4)
        mc1.metric("Symbols Scanned", len(data))
        mc2.metric("Trading Day",     _trading_day)
        mc3.metric("Loaded OK",       len(valid))
        if fetched_at:
            mc4.metric("Last Fetched", _fmt_ts(fetched_at))

        rb1, rb2, rb3, rb4 = st.columns([1, 1, 1, 3])
        with rb1:
            if st.button("💾 Save", use_container_width=True, key="reit_save_btn",
                         help="Save current results to your account"):
                if data and st.session_state.get("user"):
                    _u = st.session_state.user["phone_number"]
                    _n = _rsn or "REIT & InvIT"
                    _save_scan(_u, _n, data, scan_type="reit")
                    st.toast("✅ Saved! Data will auto-load on your next login.", icon="💾")
        with rb2:
            if st.button("🔄 Refresh & Clear", use_container_width=True, key="reit_refresh_btn",
                         help="Delete old saved entries, clear bhavcopy cache, and fetch fresh NSE data"):
                if st.session_state.get("user"):
                    db.delete_scan_sessions_by_type(
                        st.session_state.user["phone_number"], "reit"
                    )
                _nd.load_nse_year.clear()
                st.session_state.pop("_reit_session_fetched", None)
                st.session_state["reit_data"] = []
                st.session_state.reit_do_refresh = True
                st.rerun()
        with rb3:
            _live_btn("reit", "reit_do_refresh", "reit_live_btn")
        with rb4:
            if _is_market_open():
                st.success("🟢 **MARKET OPEN** — Live fetches real-time NSE prices.")
            else:
                ist_now = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
                st.info(
                    f"⏸ Market closed ({ist_now}). "
                    "Live / Refresh fetches the latest official NSE close price."
                )

        st.markdown("---")

        # ── Results table ─────────────────────────────────────────────────────
        with st.expander(f"📊 REIT & InvIT Results ({len(data)} instruments)", expanded=True):

            def _build_rows(src_data):
                result = []
                for i, d in enumerate(src_data, 1):
                    pwh   = d.get("Prev Week High")
                    pwh_r = round(pwh) if pwh else None
                    _cp_r = d.get("Current Price")
                    _pct_pwh_r = (round((_cp_r - pwh) / pwh * 100, 2)
                                  if _cp_r and pwh and pwh > 0 else None)
                    _lw_r = d.get("52W Low")
                    _pct_low_r = (round((_cp_r - _lw_r) / _lw_r * 100, 2)      # same formula as the GURU Magic BOX tabs
                                  if _cp_r and _lw_r and _lw_r > 0 else None)
                    units = None
                    if pwh_r and pwh_r > 0 and gtt_amt > 0:
                        units = _math.ceil(gtt_amt / pwh_r)
                    result.append({
                        "#":                   i,
                        "Symbol":              d.get("Symbol", ""),
                        "Company":             d.get("Company Name", ""),
                        "Type":                d.get("Type", ""),
                        "Current Price (₹)":  d.get("Current Price"),
                        "Prev Close (₹)":     d.get("Previous Close"),
                        "% Chg":               d.get("% Change"),
                        "52W Low (₹)":        d.get("52W Low"),
                        "52W Low Date":       d.get("52W Low Date") or "—",
                        "% from 52W Low":      _pct_low_r,
                        "52W High (₹)":       d.get("52W High"),
                        "52W High Date":      d.get("52W High Date") or "—",
                        "Zone":                d.get("Zone", "—"),
                        "Prev Wk High (₹)":   pwh,
                        "Prev Wk High Date":  d.get("Prev Wk High Date") or "—",
                        "% from Prev Wk High": _pct_pwh_r,
                        "Prev Wk High ₹↑":   pwh_r,
                        "GTT Amt (₹)":        round(gtt_amt, 2) if gtt_amt else None,
                        "Units":               units,
                        "Source":              d.get("Source") or "—",   # where this row's numbers came from
                    })
                return result

            def _sort_and_show(rows, tab_key):
                df_s = pd.DataFrame(rows)
                if not df_s.empty:
                    # Sort by 52W Low Date descending (most recent low first)
                    df_s["_sort_ld"] = pd.to_datetime(df_s.get("52W Low Date", pd.Series()), errors="coerce")
                    df_s = (df_s.sort_values("_sort_ld", ascending=False, na_position="last", kind="mergesort")
                                .drop(columns="_sort_ld")
                                .reset_index(drop=True))
                    df_s["#"] = range(1, len(df_s) + 1)
                if df_s.empty:
                    st.info("No instruments match this filter.")
                    return
                def _reit_zone_color(val):
                    if val == "GREEN":
                        return ("background-color:#166534;color:#bbf7d0;"
                                if dark else "background-color:#dcfce7;color:#14532d;")
                    if val == "RED":
                        return ("background-color:#7f1d1d;color:#fecaca;"
                                if dark else "background-color:#fee2e2;color:#991b1b;")
                    return ""
                def _pct_color(val):
                    try:
                        v = float(val)
                        return "color:#0a8a3a" if v > 0 else ("color:#c62828" if v < 0 else "")
                    except Exception:
                        return ""
                def _pct_low_color(_):                       # the GURU Magic BOX tables' yellow "% from 52W Low" cell
                    return ("background-color:#78350f;color:#fef08a;"
                            if dark else "background-color:#fef9c3;color:#713f12;")
                _fmt = {
                    "Current Price (₹)": "{:.2f}",
                    "Prev Close (₹)":    "{:.2f}",
                    "% Chg":             "{:+.2f}%",
                    "52W Low (₹)":       "{:.2f}",
                    "% from 52W Low":    "{:.2f}%",
                    "52W High (₹)":      "{:.2f}",
                    "Prev Wk High (₹)":  "{:.2f}",
                    "% from Prev Wk High": "{:+.2f}%",
                    "GTT Amt (₹)":       "{:.2f}",
                }
                for _dc in ["52W Low Date", "52W High Date", "Prev Wk High Date"]:
                    if _dc in df_s.columns:
                        df_s[_dc] = pd.to_datetime(df_s[_dc], errors="coerce")
                        _fmt[_dc] = "{:%d-%b-%Y}"
                try:
                    styled = df_s.style.map(_reit_zone_color, subset=["Zone"])
                    styled = styled.map(_pct_low_color, subset=["% from 52W Low"])
                    styled = styled.map(_pct_color, subset=["% Chg", "% from Prev Wk High"])
                except AttributeError:
                    styled = df_s.style.applymap(_reit_zone_color, subset=["Zone"])
                    styled = styled.applymap(_pct_low_color, subset=["% from 52W Low"])
                    styled = styled.applymap(_pct_color, subset=["% Chg", "% from Prev Wk High"])
                styled = styled.format(_fmt, na_rep="—")
                if tab_key == "all":             # Top 5 suggestions = the first 5 rows of this table, under the calculator
                    with _top5_slot:
                        _render_top_picks(
                            _picks_from_results_table(df_s), key="reit_top5", dark=dark,
                            title="Top 5 Suggestions — Most Recent 52-Week Lows · REIT & InvIT",
                            metric_label="% from 52W Low", metric_caption="above its 52-week low", metric_fmt="{:.2f}%",
                            blurb=("The top 5 rows of the <b>REIT & InvIT Results</b> table below — the instruments whose "
                                   "52-week low is the most recent, with how far each has risen from that low."),
                            cards_title="Best Value Pick Cards (Top of the Results Table)",
                            must_title="TOP PICK — Most Recent 52-Week Low",
                        )
                _evt_reit = st.dataframe(
                    styled, use_container_width=True, hide_index=True,
                    on_select="rerun", selection_mode="single-row",
                    key=f"reit_tbl_{tab_key}",
                )
                _reit_sel = _evt_reit.selection.rows if hasattr(_evt_reit, "selection") else []
                _reit_sym = df_s.iloc[_reit_sel[0]]["Symbol"] if _reit_sel else None
                _rt1, _rt2, _rt3 = st.columns(3)
                if _reit_sym:
                    with _rt1:
                        st.link_button("📈 NSE Chart",
                                       f"https://www.nseindia.in/get-quotes/equity?symbol={_reit_sym}",
                                       use_container_width=True, type="primary")
                    with _rt2:
                        st.link_button("📊 TradingView",
                                       f"https://in.tradingview.com/chart/?symbol=NSE%3A{_reit_sym}&interval=D",
                                       use_container_width=True)
                    with _rt3:
                        st.link_button("🔍 Screener.in",
                                       f"https://www.screener.in/company/{_reit_sym}/",
                                       use_container_width=True)
                else:
                    with _rt1:
                        st.button("📈 NSE Chart",    disabled=True, use_container_width=True, key=f"reit_nse_dis_{tab_key}")
                    with _rt2:
                        st.button("📊 TradingView", disabled=True, use_container_width=True, key=f"reit_tv_dis_{tab_key}")
                    with _rt3:
                        st.button("🔍 Screener.in", disabled=True, use_container_width=True, key=f"reit_sc_dis_{tab_key}")
                    st.caption("⬆️ Click a row in the table above to enable navigation buttons")

            n_all   = len(valid)
            n_reit  = sum(1 for d in valid if d.get("Type") == "REIT")
            n_invit = sum(1 for d in valid if d.get("Type") == "InvIT")
            n_green = sum(1 for d in valid if d.get("Zone") == "GREEN")
            n_red   = sum(1 for d in valid if d.get("Zone") == "RED")

            tab_all, tab_reit, tab_invit, tab_green, tab_red, tab_help = st.tabs([
                f"🏢 All ({n_all})",
                f"🏗️ REITs ({n_reit})",
                f"⚡ InvITs ({n_invit})",
                f"🟢 Green zone ({n_green})",
                f"🔴 Red zone ({n_red})",
                "❓ Help",
            ])

            with tab_all:
                _sort_and_show(_build_rows(valid), "all")

            with tab_reit:
                reit_data = [d for d in valid if d.get("Type") == "REIT"]
                _sort_and_show(_build_rows(reit_data), "reit")

            with tab_invit:
                invit_data = [d for d in valid if d.get("Type") == "InvIT"]
                _sort_and_show(_build_rows(invit_data), "invit")

            with tab_green:
                green_data = [d for d in valid if d.get("Zone") == "GREEN"]
                _sort_and_show(_build_rows(green_data), "green")

            with tab_red:
                red_data = [d for d in valid if d.get("Zone") == "RED"]
                _sort_and_show(_build_rows(red_data), "red")

            with tab_help:
                st.markdown("""
**Zone Classification**

| Zone | Meaning |
|------|---------|
| 🟢 **GREEN** | 52-week **Low** date is **more recent** than the 52-week High date — instrument is near its yearly bottom, potentially a buying opportunity |
| 🔴 **RED** | 52-week **High** date is **more recent** than the 52-week Low date — instrument is near its yearly top |
| ⚪ **NEUTRAL** | 52-week High and Low occurred on the same date |

**Column Guide**
- **Current Price** — Latest available NSE closing price (official NSE equity history)
- **Prev Close** — Previous trading day's closing price
- **% Chg** — Day-over-day percentage change
- **52W Low / High** — Official NSE 52-week low and high prices (from NSE's own CH_52WEEK data)
- **52W Low / High Date** — The last trading date where the daily price touched the 52W extreme
- **% from 52W Low** — (Current Price − 52W Low) ÷ 52W Low × 100; how far the price has risen above its 52-week low (0% = at the low)
- **Prev Wk High** — Highest price traded during the most recently completed Mon–Fri week (on a weekend: the week that just ended)
- **% from Prev Wk High** — (Current Price − Prev Wk High) ÷ Prev Wk High × 100; positive = trading above last week's high
- **Prev Wk High ₹↑** — Prev Wk High rounded up to nearest ₹1 (used for GTT order price)
- **GTT Amt (₹)** — Amount allocated per instrument (Investment Amount ÷ 10)
- **Units** — Number of units = GTT Amt ÷ Prev Wk High ₹↑ (rounded up)

**Data Source**
All prices fetched from **NSE India** via equity_history API (series RR for REITs, IV for InvITs). Falls back to NSE bhavcopy archives if equity_history is unavailable for a symbol.
                """)

            if errors:
                with st.expander(f"⚠️ {len(errors)} symbol(s) with errors"):
                    for e in errors:
                        st.markdown(f"- **{e.get('Symbol', '')}**: {e.get('error', 'Unknown error')}")

        # ── Download buttons ──────────────────────────────────────────────────
        stamp = datetime.now(IST).strftime("%Y%m%d_%H%M")
        dl1, dl2, _ = st.columns([1, 1, 4])
        df_dl = pd.DataFrame(data)
        with dl1:
            st.download_button(
                "⬇️ CSV",
                data=df_dl.to_csv(index=False).encode("utf-8"),
                file_name=f"reit_invit_{stamp}.csv",
                mime="text/csv",
                use_container_width=True,
                key="reit_dl_csv",
            )
        with dl2:
            st.download_button(
                "⬇️ Excel",
                data=_nd.to_excel_bytes(df_dl),
                file_name=f"reit_invit_{stamp}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                key="reit_dl_xlsx",
            )




def render_nicolas_darvas():
    """GURU Magic BOX Strategy: full Darvas scanner + REIT & InvIT tracker."""
    st.markdown("## 📦 GURU Magic BOX Strategy")
    _tab_darvas, _tab_darvas_h, _tab_reit, _tab_reit_h, _tab_nn50, _tab_nn50_h, _tab_reit_ref = st.tabs([
        "📦 NIFTY50 Strategy",
        "📂 NIFTY50 Holdings",
        "🏢 REIT & InvIT Strategy",
        "📂 REIT & InvIT Holdings",
        "📦 NIFTYNEXT50 Strategy",
        "📂 NIFTYNEXT50 Holdings",
        "🏠 REIT & InvIT Reference",
    ])
    with _tab_darvas:
        _render_darvas_box(prefix="darvas", label="NIFTY50 GURU Magic BOX",
                           scan_type="darvas", holdings_key="darvas_equity")
    with _tab_darvas_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your NIFTY50 GURU Magic BOX positions — add BUY entries and record SELL "
            "transactions based on the screener recommendations above.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab(
            "darvas_equity",
            after_open_positions_fn=lambda rows: _render_advanced_darvas_range(rows, prefix="darvas"),
            wrap_transactions=True,
        )
    with _tab_reit:
        _render_reit_invit_tracker()
    with _tab_reit_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your REIT and InvIT positions — add BUY entries and record SELL "
            "transactions. Live NSE prices are fetched automatically for open positions.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab("reits_invits")
    with _tab_nn50:
        _render_darvas_box(prefix="darvas_nn50", label="NIFTYNEXT50 GURU Magic BOX",
                           scan_type="darvas_nn50", holdings_key="darvas_equity_nn50")
    with _tab_nn50_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your NIFTYNEXT50 GURU Magic BOX positions — add BUY entries and record SELL "
            "transactions based on the screener recommendations above.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab(
            "darvas_equity_nn50",
            after_open_positions_fn=lambda rows: _render_advanced_darvas_range(rows, prefix="darvas_nn50"),
            wrap_transactions=True,
        )
    with _tab_reit_ref:
        render_reit_reference(auto_fetch=False)   # heavy NSE download: only when Refresh Data is clicked


def render_khazana():
    """GURU Peace Of Mind Strategy: the GURU POM NIFTY50 and GURU POM BANKNIFTY screeners and Gold and Silver (each a copy of the
    GURU Magic BOX NIFTY50 screener) with their own holdings books; every tab has its own scans, holdings and state."""
    st.markdown("## 📦 GURU Peace Of Mind Strategy")
    _tab_kh, _tab_kh_h, _tab_bn, _tab_bn_h, _tab_gs, _tab_gs_h = st.tabs([
        "📦 GURU POM NIFTY50 Strategy",
        "📂 GURU POM NIFTY50 Holdings",
        "📦 GURU POM BANKNIFTY Strategy",
        "📂 GURU POM BANKNIFTY Holdings",
        "📦 Gold and Silver Strategy",
        "📂 Gold and Silver Holdings",
    ])
    with _tab_kh:
        _render_darvas_box(prefix="khazana", label="GURU Peace Of Mind",
                           scan_type="khazana", holdings_key="khazana_equity",
                           brand="GURU Peace Of Mind", icon="📦")
    with _tab_kh_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your GURU POM NIFTY50 positions — add BUY entries and record SELL "
            "transactions based on the screener recommendations above.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab(
            "khazana_equity",
            after_open_positions_fn=lambda rows: _render_advanced_darvas_range(
                rows, prefix="khazana", brand="GURU Peace Of Mind", holdings_key="khazana_equity"),
            wrap_transactions=True,
        )
    with _tab_bn:
        # Independent duplicate of the GURU POM NIFTY50 screener: own scans, scan type, holdings and state
        _render_darvas_box(prefix="pom_banknifty", label="GURU POM BANKNIFTY",
                           scan_type="pom_banknifty", holdings_key="pom_banknifty_equity",
                           brand="GURU POM BANKNIFTY", icon="📦")
    with _tab_bn_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your GURU POM BANKNIFTY positions — add BUY entries and record SELL "
            "transactions based on the GURU POM BANKNIFTY screener recommendations. "
            "This is a separate book from GURU POM NIFTY50 Holdings.</p>",
            unsafe_allow_html=True,
        )
        _render_holdings_tab(
            "pom_banknifty_equity",
            after_open_positions_fn=lambda rows: _render_advanced_darvas_range(
                rows, prefix="pom_banknifty", brand="GURU POM BANKNIFTY", holdings_key="pom_banknifty_equity"),
            wrap_transactions=True,
        )
    with _tab_gs:
        # Independent duplicate of the GURU Peace Of Mind screener: own scans, scan type and state
        _render_darvas_box(prefix="gold_silver", label="Gold and Silver",
                           scan_type="gold_silver", holdings_key="gold_silver_equity",
                           brand="Gold and Silver", icon="📦")
    with _tab_gs_h:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>"
            "Track your Gold and Silver positions — add BUY entries and record SELL "
            "transactions based on the Gold and Silver screener recommendations. "
            "This is a separate book from GURU Peace Of Mind Holdings.</p>",
            unsafe_allow_html=True,
        )
        # Own holdings book (asset type gold_silver_equity); the range analysis reads the Gold and Silver screener results
        _render_holdings_tab(
            "gold_silver_equity",
            after_open_positions_fn=lambda rows: _render_advanced_darvas_range(
                rows, prefix="gold_silver", brand="Gold and Silver", holdings_key="gold_silver_equity"),
            wrap_transactions=True,
        )


# ── GURU Bullish Candle Scanner ───────────────────────────────────────────────
# Bullish Harami / Bullish Engulfing / Piercing Line, evaluated on today's candle vs yesterday's (the Google Apps Script
# scanner, ported). Data: NSE MCP daily candles first, Yahoo only as a fallback (src/scrapers/candle_fetcher.py).

_BC = "bullish_candle"
_BC_PATTERNS = (("harami", "Bullish Harami"), ("engulfing", "Bullish Engulfing"), ("piercing", "Piercing Line"))
_BC_HOLDINGS = (("harami", "bullish_harami_equity"), ("engulfing", "bullish_engulfing_equity"),
                ("piercing", "piercing_line_equity"))

# GURU Heikein Ashi Candle Scanner: the user's Heikin-Ashi EMA Apps Script, ported (src/data/ha_ema.py). Same page layout
# as the Bullish Candle Scanner, so both pages share the functions below through these two configs.
_HA = "heikin_ashi"
_HA_PATTERNS = (("cross722", "EMA7 × EMA22 Cross"), ("crossall", "HA Close Above All EMAs"),
                ("nearema7", "Just Above / Near EMA7"))
_HA_HOLDINGS = (("cross722", "ha_ema722_equity"), ("crossall", "ha_all_ema_equity"), ("nearema7", "ha_ema7_equity"))
_HA_EMAS = (7, 10, 20, 22, 50, 100, 200)


def _bc_fetcher():
    from src.scrapers.candle_fetcher import BullishCandleFetcher
    return BullishCandleFetcher()


def _ha_fetcher():
    from src.scrapers.ha_fetcher import HeikinAshiFetcher
    return HeikinAshiFetcher()


_CANDLE_PAGES = {
    _BC: dict(
        prefix=_BC, kind="candle", icon="🕯️", label="GURU Bullish Candle Scanner", holdings_label="GURU Bullish Candle Holdings",
        patterns=_BC_PATTERNS, holdings=_BC_HOLDINGS, fetcher=_bc_fetcher, noun="pattern", scan_title="Candle Scan",
        spinner="bullish candle patterns", sample_name="sample_candle_scan.csv", csv_all="candle_scan_all.csv",
        intro=("Finds NSE stocks showing a <b>Bullish Harami</b>, <b>Bullish Engulfing</b> or <b>Piercing Line</b> on the "
               "latest completed session (today's candle against yesterday's). A green candle that swallows yesterday's whole body "
               "counts as a Bullish Engulfing after a red candle or after a doji. Enter symbols or upload your watchlist to scan."),
        feed_note="Candles come from the official NSE data feed.",
        holdings_intro=("Track your bullish-candle positions — one holdings book per pattern. Add BUY entries and record "
                        "SELL transactions based on the scanner's lists."),
        holdings_tabs=("🟢 Bullish Harami Holdings", "🟢 Bullish Engulfing Holdings", "🟢 Piercing Line Holdings")),
    _HA: dict(
        prefix=_HA, kind="ha", icon="📈", label="GURU Heikein Ashi Candle Scanner", holdings_label="GURU Heikein Ashi Candle Holdings",
        patterns=_HA_PATTERNS, holdings=_HA_HOLDINGS, fetcher=_ha_fetcher, noun="signal", scan_title="Heikin-Ashi Scan",
        spinner="Heikin-Ashi EMA signals", sample_name="sample_heikin_ashi_scan.csv", csv_all="heikin_ashi_scan_all.csv",
        intro=("Heikin-Ashi Close (open + high + low + close ÷ 4) with EMA 7 · 10 · 20 · 22 · 50 · 100 · 200 on the latest completed "
               "session. Lists the stocks where <b>EMA7 just crossed above EMA22</b>, where the <b>HA Close just crossed above ALL "
               "EMAs</b>, and where the <b>HA Close is just above (or nearly crossing) EMA7</b>. Enter symbols or upload your watchlist."),
        feed_note="About 15 months of official NSE daily candles are used for the EMAs.",
        holdings_intro=("Track your Heikin-Ashi positions — one holdings book per signal. Add BUY entries and record "
                        "SELL transactions based on the scanner's lists."),
        holdings_tabs=("🟢 EMA7 × EMA22 Holdings", "🟢 All-EMA Cross Holdings", "🟢 Near EMA7 Holdings")),
}


def _do_candle_fetch(cfg: dict, symbols: list, scan_name: str, ref_date=None) -> None:
    """Scan `symbols` for the page's three patterns / signals and store the results in session state."""
    px = cfg["prefix"]
    slot = st.empty()
    slot.markdown(_spinner_html(f"⏳ Scanning {len(symbols)} symbol(s) for {cfg['spinner']}… this can take up to a minute — please stay on this page"),
                  unsafe_allow_html=True)
    try:
        rows = cfg["fetcher"]().fetch_many(symbols, ref_date=ref_date)
    except Exception as exc:
        slot.empty()
        st.session_state[f"{px}_last_error"] = f"Scan failed: {exc}"       # stays on the page: a later click must not hide it
        st.error(f"Scan failed: {exc}")
        return
    slot.empty()
    st.session_state.pop(f"{px}_last_error", None)
    st.session_state[f"{px}_data"]              = rows
    st.session_state[f"{px}_last_fetched_at"]   = _now_ist()
    st.session_state[f"{px}_last_scan_symbols"] = [r["symbol"] for r in rows]
    st.session_state[f"{px}_active_scan_name"]  = scan_name


def _bc_patterns_text(r: dict, patterns=_BC_PATTERNS) -> str:
    if r.get("error"):
        return "NO DATA"
    found = [name for key, name in patterns if r.get(key)]
    return " + ".join(found) if found else "—"


def _bc_table(rows: list, gtt_amt: float, with_flags: bool = False, cfg: dict | None = None) -> "pd.DataFrame":
    """The scanner's table: the NIFTY50 Strategy columns with the SAME calculations (% from 52W Low, % from Prev Wk High,
    Prev Wk High ₹↑, GTT Amt, Units = GTT / Prev Wk High ₹↑), sorted the same way (most recent 52-week low first),
    followed by the candle columns (Open / High / Low / Prev Open / Body × / Trading Day / Source)."""
    import math
    cfg = cfg or _CANDLE_PAGES[_BC]
    patterns, ha = cfg["patterns"], cfg["kind"] == "ha"
    out = []
    for d in rows:
        pwh_r = d.get("prev_week_high_rounded")
        units = math.ceil(gtt_amt / pwh_r) if (pwh_r and pwh_r > 0 and gtt_amt and gtt_amt > 0) else None
        cp, lw, pwh = d.get("today_close"), d.get("week52_low"), d.get("prev_week_high")
        pct52 = round((cp - lw) / lw * 100, 2) if cp and lw and lw > 0 else None
        pct_pwh = round((cp - pwh) / pwh * 100, 2) if cp and pwh and pwh > 0 else None
        row = {
            "#": 0, "Symbol": d.get("symbol", ""), "Company": d.get("company_name", ""),
            **({("Signals" if ha else "Patterns"): _bc_patterns_text(d, patterns)} if with_flags else {}),
            "Current Price (₹)": cp, "Prev Close (₹)": d.get("prev_close"), "% Chg": d.get("pct_change"),
            "52W Low (₹)": lw, "52W Low Date": d.get("week52_low_date") or "—", "% from 52W Low": pct52,
            "52W High (₹)": d.get("week52_high"), "52W High Date": d.get("week52_high_date") or "—",
            "Zone": d.get("zone", "—"),
            "Prev Wk High (₹)": pwh, "Prev Wk High Date": d.get("prev_week_high_date") or "—",
            "% from Prev Wk High": pct_pwh, "Prev Wk High ₹↑": pwh_r,
            "GTT Amt (₹)": round(gtt_amt, 2) if gtt_amt else None, "Units": units,
            **({"HA Close (₹)": d.get("ha_close"), **{f"EMA{p} (₹)": d.get(f"ema{p}") for p in _HA_EMAS},
                "EMA7 vs EMA22": d.get("sig_7_22"), "HA Close vs All EMAs": d.get("sig_all"),
                "HA Close vs EMA7": d.get("sig_e7"), "HA vs EMA7 Gap %": d.get("gap_e7")} if ha else
               {"Open (₹)": d.get("today_open"), "High (₹)": d.get("today_high"), "Low (₹)": d.get("today_low"),
                "Prev Open (₹)": d.get("prev_open"), "Body ×": d.get("body_ratio")}),
            "Trading Day": d.get("ref_date") or "—", "Source": d.get("data_source") or "—",
        }
        if with_flags:
            for key, name in patterns:
                row[name] = "✅" if d.get(key) else "—"
        out.append(row)
    df = pd.DataFrame(out)
    if df.empty:
        return df
    df["_sort_ld"] = pd.to_datetime(df["52W Low Date"], errors="coerce")          # same order as the NIFTY50 table
    df = (df.sort_values("_sort_ld", ascending=False, na_position="last", kind="mergesort")
            .drop(columns="_sort_ld").reset_index(drop=True))
    df["#"] = range(1, len(df) + 1)
    return df


def _bc_show(df: "pd.DataFrame", key: str, csv_name: str, dark: bool = False) -> None:
    """One results table, formatted and coloured like the NIFTY50 table. Rows are selectable (chart links)."""
    def _zone(val):
        if "Green" in str(val):
            return "background-color:#166534;color:#bbf7d0;" if dark else "background-color:#dcfce7;color:#14532d;"
        if "Red" in str(val):
            return "background-color:#7f1d1d;color:#fecaca;" if dark else "background-color:#fee2e2;color:#991b1b;"
        return ""

    def _pct52(_):
        return "background-color:#78350f;color:#fef08a;" if dark else "background-color:#fef9c3;color:#713f12;"

    def _clr(v):
        try:
            v = float(v)
            return "color:#0a8a3a" if v > 0 else ("color:#c62828" if v < 0 else "")
        except (TypeError, ValueError):
            return ""
    fmt = {c: "{:.2f}" for c in ("Current Price (₹)", "Prev Close (₹)", "52W Low (₹)", "52W High (₹)", "Prev Wk High (₹)",
                                 "GTT Amt (₹)", "Open (₹)", "High (₹)", "Low (₹)", "Prev Open (₹)", "HA Close (₹)",
                                 *[f"EMA{p} (₹)" for p in _HA_EMAS])}
    fmt.update({"% Chg": "{:+.2f}%", "% from 52W Low": "{:.2f}%", "% from Prev Wk High": "{:+.2f}%", "Body ×": "{:.2f}×",
                "HA vs EMA7 Gap %": "{:+.2f}%"})
    df = df.copy()
    for c in ("52W Low Date", "52W High Date", "Prev Wk High Date"):
        if c in df.columns:
            df[c] = pd.to_datetime(df[c], errors="coerce")
            fmt[c] = "{:%d-%b-%Y}"
    styled = df.style.format({k: v for k, v in fmt.items() if k in df.columns}, na_rep="—")
    for func, cols in ((_zone, ["Zone"]), (_pct52, ["% from 52W Low"]),
                       (_clr, ["% Chg", "% from Prev Wk High", "HA vs EMA7 Gap %"])):
        cols = [c for c in cols if c in df.columns]
        if not cols:
            continue
        try:
            styled = styled.map(func, subset=cols)
        except AttributeError:
            styled = styled.applymap(func, subset=cols)
    st.dataframe(styled, hide_index=True, use_container_width=True, key=key)
    st.download_button("📥 CSV", df.to_csv(index=False).encode(), csv_name, "text/csv", key=f"{key}_csv")


def _render_candle_scanner(cfg: dict) -> None:
    """Scanner tab: Reference Date, Investment Calculator, symbol entry / upload, and the three result lists."""
    prefix, label, patterns, noun = cfg["prefix"], cfg["label"], cfg["patterns"], cfg["noun"]
    dark     = st.session_state.get("dark_mode", False)
    card_bg  = "#1e293b" if dark else "#f8fafc"
    card_bdr = "#334155" if dark else "#e2e8f0"
    lbl_c    = "#94a3b8" if dark else "#64748b"
    val_c    = "#f1f5f9" if dark else "#0f172a"

    for k, v in (("data", []), ("last_fetched_at", None), ("last_scan_symbols", []), ("do_refresh", False),
                 ("active_scan_name", None), ("ref_date", None)):
        st.session_state.setdefault(f"{prefix}_{k}", v)
    _auto_restore_scan(f"{prefix}_data", lambda s: _load_darvas_session(s, prefix), prefix)
    # A scan saved while NSE was erroring (or before a column existed) can have blanks: complete it once, straight away,
    # so the user never has to press Refresh to see the 52-week / previous-week columns.
    if st.session_state.get(f"_restored_on_{prefix}_data") and not st.session_state.get(f"{prefix}_healed"):
        st.session_state[f"{prefix}_healed"] = True
        if any(not r.get("error") and (r.get("week52_low") is None or r.get("prev_week_high") is None
                                       or not r.get("company_name")) for r in st.session_state.get(f"{prefix}_data") or []):
            st.session_state[f"{prefix}_do_refresh"] = True

    st.markdown(
        f"<p style='color:{lbl_c};font-size:0.9rem;margin-bottom:0.5rem;'>{cfg['intro']}</p>",
        unsafe_allow_html=True,
    )

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop(f"_live_pending_{prefix}", False):
        st.session_state[f"{prefix}_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default(f"{prefix}_ref_date", f"{prefix}_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date", value=saved_date, max_value=today, key=f"{prefix}_date_picker",
            help="The scan uses the latest completed session on or before this date as 'today' and the session before it "
                 "as 'yesterday'. Weekends / market holidays automatically fall back to the previous trading day.")
        st.session_state[f"{prefix}_ref_date"] = ref_date_val
    with dcol2:
        st.markdown(
            "<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>"
            "If the selected date falls on a weekend or NSE holiday, the previous available trading day is used automatically.</p>",
            unsafe_allow_html=True,
        )

    st.markdown("---")

    # ── Investment Calculator (same as NIFTY50 Strategy: Save / Delete plan, per user) ──
    st.markdown("### 💰 Investment Calculator")
    _tf_seed_state(prefix)
    inv_col, _c2, _c3, _c4 = st.columns(4)
    with inv_col:
        _amt = st.number_input("💰 Amount to Invest (₹)", min_value=0.0, value=None, step=1000.0, format="%.2f",
                               key=_tf_keys(prefix)["amount"])
    invest_amt = float(_amt or 0.0)
    st.session_state[f"{prefix}_plan_vals"] = {"amount": _amt}
    _tf_controls(prefix)
    gtt_amt = invest_amt / 10 if invest_amt else 0.0
    crd1, crd2 = st.columns(2)
    with crd1:
        st.markdown(
            f"""<div style="background:{card_bg};border:1px solid {card_bdr};border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:{lbl_c};font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">💰 Amount to Invest</div>
              <div style="font-size:1.3rem;font-weight:800;color:{val_c};">₹{invest_amt:,.2f}</div>
            </div>""", unsafe_allow_html=True)
    with crd2:
        st.markdown(
            f"""<div style="background:#1d4ed8;border:1px solid #3b82f6;border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:#bfdbfe;font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">🎯 GTT Amount (÷10)</div>
              <div style="font-size:1.3rem;font-weight:800;color:#ffffff;">₹{gtt_amt:,.2f}</div>
            </div>""", unsafe_allow_html=True)

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter Symbols", "📁 Upload File"])
    symbols: list = []
    with tab_manual:
        txt = st.text_area("Stock symbols", placeholder="Single stock:  RELIANCE\nMultiple:  RELIANCE, INFY, TCS\nOne per line also works",
                           height=100, label_visibility="collapsed", key=f"{prefix}_manual_input")
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key=f"{prefix}_scan_m")
        with c2:
            st.caption(f"Use NSE symbols (stocks or ETFs). {cfg['feed_note']}")
        if scan_btn and txt.strip():
            st.session_state[f"_{prefix}_pending_scan_name"] = f"{cfg['scan_title']} — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)
    with tab_file:
        up = st.file_uploader("Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
                              label_visibility="collapsed", key=f"{prefix}_file_uploader")
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key=f"{prefix}_scan_f",
                               help="Scan the uploaded file again (a newly uploaded file is scanned automatically)")
        with c2:
            _samp = pd.DataFrame({"symbol": ["RELIANCE", "INFY", "TCS", "HDFCBANK", "WIPRO"]})
            st.download_button("📥 Sample", _samp.to_csv(index=False).encode(), cfg["sample_name"], "text/csv",
                               key=f"{prefix}_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line. "
                       "Uploading a file scans it automatically.")
        # A newly uploaded file is scanned straight away (once per distinct file); removing it re-arms the upload.
        sig_key = f"{prefix}_uploaded_sig"
        sig = (up.name, up.size) if up is not None else None
        new_upload = sig is not None and st.session_state.get(sig_key) != sig
        if sig is None:
            st.session_state.pop(sig_key, None)
        if up is not None and (scan_f or new_upload):
            st.session_state[sig_key] = sig
            st.session_state[f"_{prefix}_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    if symbols:
        scan_name = st.session_state.pop(f"_{prefix}_pending_scan_name", label)
        st.markdown(f"**Scanning {len(symbols)} symbol(s):** {', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}")
        _do_candle_fetch(cfg, symbols, scan_name, ref_date=ref_date_val)

    if st.session_state.get(f"{prefix}_do_refresh"):
        st.session_state[f"{prefix}_do_refresh"] = False
        syms = st.session_state.get(f"{prefix}_last_scan_symbols") or [d["symbol"] for d in st.session_state.get(f"{prefix}_data", [])]
        if syms:
            _do_candle_fetch(cfg, syms, st.session_state.get(f"{prefix}_active_scan_name") or label, ref_date=ref_date_val)

    # ── Results: no collapsible section; the pattern tabs are always there ───────
    if st.session_state.get(f"{prefix}_last_error"):
        st.error(st.session_state[f"{prefix}_last_error"] + " — press Refresh or upload the file again.")
    data = st.session_state.get(f"{prefix}_data", [])
    fetched_at = st.session_state.get(f"{prefix}_last_fetched_at")
    valid      = [d for d in data if not d.get("error")]
    errors     = [d for d in data if d.get("error")]
    hits       = {key: [d for d in valid if d.get(key)] for key, _ in patterns}
    n_found    = len({d["symbol"] for rows in hits.values() for d in rows})
    _dsn       = st.session_state.get(f"{prefix}_active_scan_name", "") or ""
    _d_dates   = [d.get("ref_date") for d in valid if d.get("ref_date")]
    if _d_dates:
        from collections import Counter as _Ctr
        _trading_day = _Ctr(_d_dates).most_common(1)[0][0]
    else:
        _trading_day = "—"

    if data:
        _dsn_display = _dsn.rsplit(".", 1)[0] if "." in _dsn else _dsn
        if _dsn_display:
            _dsc1, _ = st.columns([1, 2])
            _dsc1.metric("📁 Data Source", _dsn_display)
        mc1, mc2, mc3, mc4, mc5 = st.columns(5)
        mc1.metric("Symbols Scanned", len(data))
        mc2.metric("Trading Day", _trading_day, help=f"Latest completed session used as 'today': {_trading_day}")
        mc3.metric("Loaded OK", len(valid))
        mc4.metric(f"{noun.title()}s Found", n_found, help=f"Distinct symbols with at least one {noun}")
        if fetched_at:
            mc5.metric("Last Fetched", _fmt_ts(fetched_at))

        rb1, rb2, rb3, rb4, rb5 = st.columns([1, 1, 1, 1, 3])
        with rb1:
            if st.button("💾 Save", use_container_width=True, key=f"{prefix}_save_btn", help="Save current results to your account"):
                if st.session_state.get("user"):
                    _save_scan(st.session_state.user["phone_number"], _dsn or label, data, scan_type=prefix)
                    st.toast("✅ Saved! Data will auto-load on your next login.", icon="💾")
        with rb2:
            if st.button("🔄 Refresh", use_container_width=True, key=f"{prefix}_refresh_btn"):
                st.session_state[f"{prefix}_do_refresh"] = True
                st.rerun()
        with rb3:
            _live_btn(prefix, f"{prefix}_do_refresh", f"{prefix}_live_btn")
        with rb4:
            if st.button("🗑️ Clear", use_container_width=True, key=f"{prefix}_clear_btn"):
                _clear_results(f"{prefix}_data")
                st.rerun()
        with rb5:
            if _is_market_open():
                st.warning(f"🟡 **MARKET OPEN** — today's candle is still forming. Scan after the 3:30 PM close for final {noun}s.")
            else:
                st.info(f"⏸ Market closed ({datetime.now(IST).strftime('%d %b %Y, %I:%M %p IST')}). "
                        "Candles are the official NSE end-of-day data.")

    yahoo = [d for d in data if d.get("data_source") == "Yahoo Finance"]
    if yahoo:
        why = next((d["note"] for d in yahoo if d.get("note")), "")
        st.caption(f"ℹ️ {len(yahoo)} symbol(s) used Yahoo Finance candles" + (f" — {why}" if why else "") +
                   ". NSE's own data is used whenever it answers; press Refresh to retry.")

    waiting = "Enter symbols or upload a file above — the results appear here (an uploaded file is scanned automatically)."
    tabs = st.tabs([f"🟢 {name} ({len(hits[key])})" for key, name in patterns] + [f"📋 All Scanned ({len(data)})"])
    for (key, name), tab in zip(patterns, tabs[:3]):
        with tab:
            if hits[key]:
                _bc_show(_bc_table(hits[key], gtt_amt, cfg=cfg), f"{prefix}_tbl_{key}", f"{key}_final_list.csv", dark)
            else:
                st.info(f"No {name} {noun}s on {_trading_day}." if data else waiting)
    with tabs[3]:
        if data:
            _bc_show(_bc_table(data, gtt_amt, with_flags=True, cfg=cfg), f"{prefix}_tbl_all", cfg["csv_all"], dark)
        else:
            st.info(waiting)
    if errors:
        st.caption("⚠️ Could not be scanned: " + " · ".join(f"**{d['symbol']}** ({d['error'].split('.')[0]})" for d in errors))


def _render_candle_page(cfg: dict) -> None:
    """A candle-scanner page: the scanner, and one holdings book per pattern / signal."""
    st.markdown(f"## {cfg['icon']} {cfg['label']}")
    tab_scan, tab_hold = st.tabs([f"{cfg['icon']} {cfg['label']}", f"📂 {cfg['holdings_label']}"])
    with tab_scan:
        _render_candle_scanner(cfg)
    with tab_hold:
        st.markdown(f"<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>{cfg['holdings_intro']}</p>",
                    unsafe_allow_html=True)
        for (key, asset), tab in zip(cfg["holdings"], st.tabs(list(cfg["holdings_tabs"]))):
            with tab:
                _render_holdings_tab(asset, wrap_transactions=True)


def render_bullish_candle() -> None:
    """GURU Bullish Candle Scanner page."""
    _render_candle_page(_CANDLE_PAGES[_BC])


def render_heikin_ashi() -> None:
    """GURU Heikein Ashi Candle Scanner page."""
    _render_candle_page(_CANDLE_PAGES[_HA])


# ── GURU ETF SHOP ─────────────────────────────────────────────────────────────
# The user's ETF sheet as a page: per ETF the CMP, 20 DMA, 124 DMA, 52-week high/low, zone, SRTV and the three
# "Today Buy" lists (src/data/etf_shop.py). Data: NSE MCP + NSE quote API in parallel, Yahoo only as a fallback
# (src/scrapers/etf_shop_fetcher.py). Same formulas as the 20DMA ETF tab and ETF magic SIP, so the tabs always agree.

_ES = "etf_shop"
_ES_LABEL = "GURU ETF SHOP"


def _do_etf_shop_fetch(symbols: list, scan_name: str, ref_date=None) -> None:
    """Scan `symbols` for the GURU ETF SHOP table and store the results in session state."""
    from src.scrapers.etf_shop_fetcher import ETFShopFetcher
    slot = st.empty()
    slot.markdown(_spinner_html(f"⏳ Loading {len(symbols)} ETF(s) from NSE — prices, 20 / 124 DMA and 52-week range…"),
                  unsafe_allow_html=True)
    try:
        live = ref_date is None or ref_date >= _today_ist()          # a past Reference Date keeps that day's close
        rows = ETFShopFetcher().fetch_many(
            symbols, ref_date=ref_date, price_provider=_fetch_nse_live_prices_bulk if live else None,
            market_open=_is_market_open())
    except Exception as exc:
        slot.empty()
        st.session_state[f"{_ES}_last_error"] = f"Scan failed: {exc}"
        st.error(f"Scan failed: {exc}")
        return
    slot.empty()
    st.session_state.pop(f"{_ES}_last_error", None)
    st.session_state[f"{_ES}_data"]              = rows
    st.session_state[f"{_ES}_last_fetched_at"]   = _now_ist()
    st.session_state[f"{_ES}_last_scan_symbols"] = [r["symbol"] for r in rows]
    st.session_state[f"{_ES}_active_scan_name"]  = scan_name


def _es_rows(rows: list, gtt_amt: float) -> list:
    """Stored records + the sheet's calculated columns + the GTT amount / units of the Investment Calculator."""
    from src.data import etf_shop as _E
    out = _E.with_derived(rows)
    for r in out:
        r["gtt_amt"] = round(gtt_amt, 2) if gtt_amt else None
        r["units"] = _E.units_for(gtt_amt, r.get("cmp"))
    return out


def _es_table(rows: list, gtt_amt: float) -> "pd.DataFrame":
    """The sheet's table, column for column (names and order as in the user's sheet), then GTT Amt / Units / Trading Day."""
    out = []
    for i, d in enumerate(_es_rows(rows, gtt_amt), start=1):
        out.append({
            "#": i, "ETF NSE Code": d.get("nse_code") or f"NSE:{d.get('symbol', '')}",
            "Underlying Asset": d.get("underlying") or "",
            "CMP": d.get("cmp"), "20 DMA": d.get("dma20"), "CMP-20 DMA": d.get("cmp_minus_dma20"),
            "% Change 20 DMA Vs CMP": d.get("pct_vs_dma20"),
            "52 WEEK HIGH": d.get("week52_high"), "52 WEEK HIGH DATE": d.get("week52_high_date") or "—",
            "52 WEEK LOW": d.get("week52_low"), "52 WEEK LOW DATE": d.get("week52_low_date") or "—",
            "Zone": d.get("gtt_output") if not d.get("error") else "NO DATA",
            "124 DMA": d.get("dma124"), "SRTV": d.get("srtv"), "124 DMA Sessions": d.get("dma124_sessions") or None,
            "CMP - 52 WEEK LOW": d.get("cmp_minus_low"), "% Change 52 Week Low Vs CMP": d.get("pct_vs_low"),
            "GTT Amt (₹)": d.get("gtt_amt"), "Units": d.get("units"),
            "Trading Day": d.get("ref_date") or "—", "Source": d.get("price_source") or d.get("data_source") or "—",
        })
    return pd.DataFrame(out)


def _es_show(df: "pd.DataFrame", key: str, csv_name: str, dark: bool = False) -> None:
    from src.data.etf_magic_sip import srtv_text_style

    def _zone(val):
        if "green" in str(val):
            return "background-color:#14532d;color:#bbf7d0;" if dark else "background-color:#dff3e7;color:#1e6b3a;font-weight:600;"
        if "red" in str(val):
            return "background-color:#5f1d1d;color:#fecaca;" if dark else "background-color:#fbe0e0;color:#a12b2b;font-weight:600;"
        return ""

    def _clr(v):
        try:
            v = float(v)
            return "color:#0a8a3a" if v > 0 else ("color:#c62828" if v < 0 else "")
        except (TypeError, ValueError):
            return ""
    fmt = {c: "{:.2f}" for c in ("CMP", "20 DMA", "CMP-20 DMA", "52 WEEK HIGH", "52 WEEK LOW", "124 DMA", "CMP - 52 WEEK LOW",
                                 "GTT Amt (₹)")}
    fmt.update({"% Change 20 DMA Vs CMP": "{:+.2f}%", "% Change 52 Week Low Vs CMP": "{:.2f}%", "SRTV": "{:.4f}"})
    df = df.copy()
    for c in ("52 WEEK HIGH DATE", "52 WEEK LOW DATE"):
        df[c] = pd.to_datetime(df[c], errors="coerce")
        fmt[c] = "{:%d-%b-%Y}"
    styled = df.style.format({k: v for k, v in fmt.items() if k in df.columns}, na_rep="—")
    for func, cols in ((_zone, ["Zone"]), (_clr, ["% Change 20 DMA Vs CMP", "CMP-20 DMA"]),
                       (lambda v: srtv_text_style(v), ["SRTV"])):
        try:
            styled = styled.map(func, subset=cols)
        except AttributeError:
            styled = styled.applymap(func, subset=cols)
    st.dataframe(styled, hide_index=True, use_container_width=True, key=key)
    st.download_button("📥 CSV", df.to_csv(index=False).encode(), csv_name, "text/csv", key=f"{key}_csv")


def _es_cards(rows: list, gtt_amt: float, dark: bool) -> None:
    """The sheet's three 'Today Buy' lists, one below the other. Every list shows the ETF's Zone, so the user sees whether a
    cheap ETF is in the green or the red zone BEFORE buying. Soft colours: mild green / mild red, not the sheet's neon."""
    from src.data import etf_shop as _E
    lists = _E.top_lists(_es_rows([r for r in rows if not r.get("error")], gtt_amt))
    if dark:
        bg, txt, cell_bdr, head_bg, head_txt, title_bg = "#1e293b", "#e2e8f0", "#334155", "#1f3b2c", "#bbf7d0", "#3b3a1c"
        zone_green, zone_red = "background:#14532d;color:#bbf7d0", "background:#5f1d1d;color:#fecaca"
    else:
        bg, txt, cell_bdr, head_bg, head_txt, title_bg = "#ffffff", "#1f2937", "#e5e7eb", "#e6f4ea", "#1f4d2b", "#fff6c9"
        zone_green, zone_red = "background:#dff3e7;color:#1e6b3a", "background:#fbe0e0;color:#a12b2b"

    def zone_cell(z: str) -> str:
        style = zone_green if "green" in z else (zone_red if "red" in z else "")
        return f"<td style='{style};font-weight:600;padding:5px 10px;border:1px solid {cell_bdr};'>{z}</td>"

    def card(title: str, title_c: str, border: str, metric_head: str, body: list) -> str:
        """body rows: (metric, ETF code, current price, zone text, units)."""
        heads = ["Rank", metric_head, "ETF Code", "Current Price", "Zone", "Units"]
        th = "".join(f"<th style='background:{head_bg};color:{head_txt};padding:5px 10px;border:1px solid {cell_bdr};"
                     f"text-align:left;font-weight:700;'>{h}</th>" for h in heads)
        trs = ""
        for rank, (metric, code, price, z, units) in enumerate(body, start=1):
            trs += (f"<tr><td style='padding:5px 10px;border:1px solid {cell_bdr};font-weight:700;'>#{rank}</td>"
                    f"<td style='padding:5px 10px;border:1px solid {cell_bdr};text-align:right;'>{metric}</td>"
                    f"<td style='padding:5px 10px;border:1px solid {cell_bdr};font-weight:600;'>{code}</td>"
                    f"<td style='padding:5px 10px;border:1px solid {cell_bdr};text-align:right;'>{price}</td>"
                    f"{zone_cell(z)}"
                    f"<td style='padding:5px 10px;border:1px solid {cell_bdr};text-align:right;'>{units if units is not None else '—'}</td></tr>")
        if not body:
            trs = f"<tr><td colspan='{len(heads)}' style='padding:8px 10px;color:gray;'>No data yet</td></tr>"
        return (f"<div style='background:{bg};color:{txt};border:1.5px solid {border};border-radius:8px;overflow:hidden;"
                f"font-size:0.9rem;margin-bottom:0.9rem;'>"
                f"<div style='background:{title_bg};color:{title_c};text-align:center;font-weight:800;padding:6px;'>{title}</div>"
                f"<table style='border-collapse:collapse;width:100%;'><tr>{th}</tr>{trs}</table></div>")

    code = lambda r: f"NSE:{r['symbol']}"
    price = lambda r: f"{r['cmp']:.2f}" if r.get("cmp") is not None else "—"
    zone = lambda r: r.get("gtt_output") or "—"
    st.markdown(card("🛒 Today Buy — most below the 20 DMA", "#b4232f", "#f1b4b4" if not dark else "#7f3b3b", "% from 20 DMA",
                     [(f"{r['pct_vs_dma20']:.2f}", code(r), price(r), zone(r), r.get("units")) for r in lists["by_dma20"]]),
                unsafe_allow_html=True)
    st.markdown(card("🛒 Today Buy — lowest SRTV (CMP ÷ 124 DMA)", "#b4232f", "#f1b4b4" if not dark else "#7f3b3b", "SRTV",
                     [(f"{r['srtv']:.4f}", code(r), price(r), zone(r), r.get("units")) for r in lists["by_srtv"]]),
                unsafe_allow_html=True)
    st.markdown(card("🛒 Today Buy — closest to the 52-week low", "#2e6b3d", "#a8d5b5" if not dark else "#2f6b43", "% from 52 Week Low",
                     [(f"{r['pct_vs_low']:.2f}", code(r), price(r), zone(r), r.get("units")) for r in lists["by_low52"]]),
                unsafe_allow_html=True)


def _render_etf_shop_scanner() -> None:
    """Scanner tab: Reference Date, Investment Calculator, ETF entry / upload, the three Today Buy lists and the full table."""
    from src.data import etf_shop as _E
    prefix, label = _ES, _ES_LABEL
    dark     = st.session_state.get("dark_mode", False)
    card_bg  = "#1e293b" if dark else "#f8fafc"
    card_bdr = "#334155" if dark else "#e2e8f0"
    lbl_c    = "#94a3b8" if dark else "#64748b"
    val_c    = "#f1f5f9" if dark else "#0f172a"

    for k, v in (("data", []), ("last_fetched_at", None), ("last_scan_symbols", []), ("do_refresh", False),
                 ("active_scan_name", None), ("ref_date", None)):
        st.session_state.setdefault(f"{prefix}_{k}", v)
    _auto_restore_scan(f"{prefix}_data", lambda s: _load_darvas_session(s, prefix), prefix)
    # A scan saved while NSE was erroring can have blanks: complete it once, straight away, so Refresh is never needed.
    if st.session_state.get(f"_restored_on_{prefix}_data") and not st.session_state.get(f"{prefix}_healed"):
        st.session_state[f"{prefix}_healed"] = True
        if any(not r.get("error") and (None in (r.get("cmp"), r.get("dma20"), r.get("week52_low"))
                                       or "dma124_sessions" not in r)           # saved before young ETFs got a 124 DMA
               for r in st.session_state.get(f"{prefix}_data") or []):
            st.session_state[f"{prefix}_do_refresh"] = True

    st.markdown(
        f"<p style='color:{lbl_c};font-size:0.9rem;margin-bottom:0.5rem;'>Which ETF to buy today: price against its "
        "<b>20 DMA</b>, its <b>124 DMA</b> (SRTV = CMP ÷ 124 DMA) and its <b>52-week low</b>, with the green / red zone. "
        "The three <b>Today Buy</b> lists rank the cheapest ETFs on each measure. Prices, DMAs and the 52-week range come "
        "from NSE (MCP + quote API); the numbers match the 20DMA ETF and ETF magic SIP tabs.</p>",
        unsafe_allow_html=True)

    # ── Reference date ────────────────────────────────────────────────────────
    today = _today_ist()
    if st.session_state.pop(f"_live_pending_{prefix}", False):
        st.session_state[f"{prefix}_date_picker"] = today
    dcol1, dcol2 = st.columns([2, 5])
    with dcol1:
        saved_date   = _ref_date_default(f"{prefix}_ref_date", f"{prefix}_date_picker", today)
        ref_date_val = st.date_input(
            "Reference Date", value=saved_date, max_value=today, key=f"{prefix}_date_picker",
            help="The DMAs and the 52-week range are calculated as of this date. Weekends / market holidays automatically "
                 "fall back to the previous trading day.")
        st.session_state[f"{prefix}_ref_date"] = ref_date_val
    with dcol2:
        st.markdown("<p style='color:gray;font-size:0.85rem;margin-top:1.9rem;'>If the selected date falls on a weekend or NSE "
                    "holiday, the previous available trading day is used automatically.</p>", unsafe_allow_html=True)

    st.markdown("---")

    # ── Investment Calculator (same as NIFTY50 Strategy: Save / Delete plan, per user) ──
    st.markdown("### 💰 Investment Calculator")
    _tf_seed_state(prefix)
    inv_col, _c2, _c3, _c4 = st.columns(4)
    with inv_col:
        _amt = st.number_input("💰 Amount to Invest (₹)", min_value=0.0, value=None, step=1000.0, format="%.2f",
                               key=_tf_keys(prefix)["amount"])
    invest_amt = float(_amt or 0.0)
    st.session_state[f"{prefix}_plan_vals"] = {"amount": _amt}
    _tf_controls(prefix)
    gtt_amt = invest_amt / 10 if invest_amt else 0.0
    crd1, crd2 = st.columns(2)
    with crd1:
        st.markdown(
            f"""<div style="background:{card_bg};border:1px solid {card_bdr};border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:{lbl_c};font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">💰 Amount to Invest</div>
              <div style="font-size:1.3rem;font-weight:800;color:{val_c};">₹{invest_amt:,.2f}</div>
            </div>""", unsafe_allow_html=True)
    with crd2:
        st.markdown(
            f"""<div style="background:#1d4ed8;border:1px solid #3b82f6;border-radius:10px;
                padding:0.65rem 1rem;text-align:center;">
              <div style="font-size:0.75rem;color:#bfdbfe;font-weight:600;text-transform:uppercase;
                letter-spacing:0.05em;margin-bottom:0.1rem;">🎯 GTT Amount (÷10)</div>
              <div style="font-size:1.3rem;font-weight:800;color:#ffffff;">₹{gtt_amt:,.2f}</div>
            </div>""", unsafe_allow_html=True)

    st.markdown("---")

    # ── Input tabs ────────────────────────────────────────────────────────────
    tab_manual, tab_file = st.tabs(["📝 Enter ETFs", "📁 Upload File"])
    symbols: list = []
    with tab_manual:
        txt = st.text_area("ETF symbols", placeholder="Single ETF:  NIFTYBEES\nMultiple:  NIFTYBEES, BANKBEES, GOLDBEES\nOne per line also works",
                           height=100, label_visibility="collapsed", key=f"{prefix}_manual_input")
        c1, c2 = st.columns([1, 5])
        with c1:
            scan_btn = st.button("🔍 Scan", type="primary", use_container_width=True, key=f"{prefix}_scan_m")
        with c2:
            st.caption("Use NSE ETF symbols (NSE:NIFTYBEES also works). The sheet's 30 ETFs load by default.")
        if scan_btn and txt.strip():
            st.session_state[f"_{prefix}_pending_scan_name"] = f"ETF SHOP — {_now_ist().strftime('%d %b %H:%M')}"
            symbols = _parser.parse_text_input(txt)
    with tab_file:
        up = st.file_uploader("Upload CSV / Excel / TXT", type=["csv", "xlsx", "xls", "txt"],
                              label_visibility="collapsed", key=f"{prefix}_file_uploader")
        c1, c2, c3 = st.columns([1, 1, 4])
        with c1:
            scan_f = st.button("🔍 Scan File", type="primary", use_container_width=True, key=f"{prefix}_scan_f",
                               help="Scan the uploaded file again (a newly uploaded file is scanned automatically)")
        with c2:
            _samp = pd.DataFrame({"symbol": _E.DEFAULT_SYMBOLS[:8]})
            st.download_button("📥 Sample", _samp.to_csv(index=False).encode(), "sample_etf_shop.csv", "text/csv",
                               key=f"{prefix}_sample_dl")
        with c3:
            st.caption("CSV/Excel: 'symbol' column or first column. TXT: one per line. Uploading a file scans it automatically.")
        sig_key = f"{prefix}_uploaded_sig"
        sig = (up.name, up.size) if up is not None else None
        new_upload = sig is not None and st.session_state.get(sig_key) != sig
        if sig is None:
            st.session_state.pop(sig_key, None)
        if up is not None and (scan_f or new_upload):
            st.session_state[sig_key] = sig
            st.session_state[f"_{prefix}_pending_scan_name"] = up.name
            symbols = _parser.parse_file(up)
            if not symbols:
                st.warning("⚠️ No valid symbols found in file.")

    # First visit with nothing saved: load the sheet's ETFs straight away (Clear keeps it empty)
    if (not symbols and not st.session_state.get(f"{prefix}_data") and not st.session_state.get(f"_skip_restore_{prefix}_data")
            and not st.session_state.get(f"{prefix}_default_done")):
        st.session_state[f"{prefix}_default_done"] = True
        symbols = list(_E.DEFAULT_SYMBOLS)
        st.session_state[f"_{prefix}_pending_scan_name"] = label
    if symbols:
        scan_name = st.session_state.pop(f"_{prefix}_pending_scan_name", label)
        st.markdown(f"**Scanning {len(symbols)} ETF(s):** {', '.join(symbols[:15])}{'…' if len(symbols) > 15 else ''}")
        _do_etf_shop_fetch(symbols, scan_name, ref_date=ref_date_val)
    if st.session_state.get(f"{prefix}_do_refresh"):
        st.session_state[f"{prefix}_do_refresh"] = False
        syms = st.session_state.get(f"{prefix}_last_scan_symbols") or [d["symbol"] for d in st.session_state.get(f"{prefix}_data", [])]
        if syms:
            _do_etf_shop_fetch(syms, st.session_state.get(f"{prefix}_active_scan_name") or label, ref_date=ref_date_val)

    # ── Results ─────────────────────────────────────────────────────────────────
    if st.session_state.get(f"{prefix}_last_error"):
        st.error(st.session_state[f"{prefix}_last_error"] + " — press Refresh or scan again.")
    data       = st.session_state.get(f"{prefix}_data", [])
    fetched_at = st.session_state.get(f"{prefix}_last_fetched_at")
    valid      = [d for d in data if not d.get("error")]
    errors     = [d for d in data if d.get("error")]
    _dsn       = st.session_state.get(f"{prefix}_active_scan_name", "") or ""
    _d_dates   = [d.get("ref_date") for d in valid if d.get("ref_date")]
    if _d_dates:
        from collections import Counter as _Ctr
        _trading_day = _Ctr(_d_dates).most_common(1)[0][0]
    else:
        _trading_day = "—"

    if data:
        _dsn_display = _dsn.rsplit(".", 1)[0] if "." in _dsn else _dsn
        if _dsn_display:
            _dsc1, _ = st.columns([1, 2])
            _dsc1.metric("📁 Data Source", _dsn_display)
        mc1, mc2, mc3, mc4 = st.columns(4)
        mc1.metric("ETFs Scanned", len(data))
        mc2.metric("Trading Day", _trading_day, help=f"Latest completed session used: {_trading_day}")
        mc3.metric("Loaded OK", len(valid))
        if fetched_at:
            mc4.metric("Last Fetched", _fmt_ts(fetched_at))
        rb1, rb2, rb3, rb4, rb5 = st.columns([1, 1, 1, 1, 3])
        with rb1:
            if st.button("💾 Save", use_container_width=True, key=f"{prefix}_save_btn", help="Save current results to your account"):
                if st.session_state.get("user"):
                    _save_scan(st.session_state.user["phone_number"], _dsn or label, data, scan_type=prefix)
                    st.toast("✅ Saved! Data will auto-load on your next login.", icon="💾")
        with rb2:
            if st.button("🔄 Refresh", use_container_width=True, key=f"{prefix}_refresh_btn"):
                st.session_state[f"{prefix}_do_refresh"] = True
                st.rerun()
        with rb3:
            _live_btn(prefix, f"{prefix}_do_refresh", f"{prefix}_live_btn")
        with rb4:
            if st.button("🗑️ Clear", use_container_width=True, key=f"{prefix}_clear_btn"):
                _clear_results(f"{prefix}_data")
                st.rerun()
        with rb5:
            if _is_market_open():
                st.warning("🟡 **MARKET OPEN** — CMP is the live NSE price; the DMAs use the closes up to the last session.")
            else:
                st.info(f"⏸ Market closed ({datetime.now(IST).strftime('%d %b %Y, %I:%M %p IST')}). Prices are the official NSE close.")

    young = [d for d in valid if d.get("dma124") is not None and 0 < (d.get("dma124_sessions") or 0) < 124]
    if young:
        st.caption(f"ℹ️ {len(young)} ETF(s) have fewer than 124 trading sessions ("
                   + ", ".join(f"{d['symbol']} {d['dma124_sessions']}" for d in young[:8]) + ("…" if len(young) > 8 else "") +
                   "): their 124 DMA — and so SRTV — is the average of all the sessions they have, as in the Google Sheet formula. "
                   "See the '124 DMA Sessions' column.")
    nodma = [d for d in valid if d.get("dma124") is None]
    if nodma:
        st.caption(f"⚠️ {len(nodma)} ETF(s) have no 124 DMA / SRTV because fewer than 20 sessions of NSE history could be loaded: "
                   + ", ".join(d["symbol"] for d in nodma[:8]) + ("…" if len(nodma) > 8 else "") + ". Press Refresh to retry.")
    yahoo = [d for d in data if d.get("data_source") == "Yahoo Finance"]
    if yahoo:
        why = next((d["note"] for d in yahoo if d.get("note")), "")
        st.caption(f"ℹ️ {len(yahoo)} ETF(s) used Yahoo Finance history" + (f" — {why}" if why else "") +
                   ". NSE's own data is used whenever it answers; press Refresh to retry.")

    st.markdown("#### 🛒 Today Buy")
    if data:
        _es_cards(data, gtt_amt, dark)
    else:
        st.info("The ETFs load here automatically — or enter symbols / upload a file above.")

    n_green = sum(1 for d in _es_rows(valid, gtt_amt) if "green" in d.get("gtt_output", ""))
    n_red   = sum(1 for d in _es_rows(valid, gtt_amt) if "red" in d.get("gtt_output", ""))
    tabs = st.tabs([f"📋 All ETFs ({len(data)})", f"🟢 Green zone ({n_green})", f"🔴 Red zone ({n_red})"])
    full = _es_table(data, gtt_amt)
    with tabs[0]:
        if data:
            _es_show(full, f"{prefix}_tbl_all", "etf_shop_all.csv", dark)
        else:
            st.info("No ETFs loaded yet.")
    for tab, word, key in ((tabs[1], "green", "green"), (tabs[2], "red", "red")):
        with tab:
            part = full[full["Zone"].astype(str).str.contains(word)] if not full.empty else full
            if len(part):
                part = part.copy()
                part["#"] = range(1, len(part) + 1)
                _es_show(part, f"{prefix}_tbl_{key}", f"etf_shop_{key}_zone.csv", dark)
            else:
                st.info(f"No ETFs in the {word} zone." if data else "No ETFs loaded yet.")
    if errors:
        st.caption("⚠️ Could not be loaded: " + " · ".join(f"**{d['symbol']}** ({d['error'].split('.')[0]})" for d in errors))


def render_etf_shop() -> None:
    """GURU ETF SHOP page: the scanner and its holdings book."""
    st.markdown("## 🛍️ GURU ETF SHOP")
    tab_scan, tab_hold = st.tabs(["🛍️ GURU ETF SHOP", "📂 GURU ETF SHOP Holdings"])
    with tab_scan:
        _render_etf_shop_scanner()
    with tab_hold:
        st.markdown("<p style='color:gray;font-size:0.85rem;margin-bottom:0.5rem;'>Track your GURU ETF SHOP positions — add BUY "
                    "entries and record SELL transactions. Live NSE prices are fetched automatically for open positions.</p>",
                    unsafe_allow_html=True)
        _render_holdings_tab("etf_shop_equity", wrap_transactions=True)


# ── REIT & InvIT Reference Tracker (pure bhavcopy, exact reference logic) ────

def render_reit_reference(auto_fetch: bool = True):
    """
    Standalone REIT & InvIT Reference Tracker.
    Replicates the reference app exactly: pure NSE bhavcopy, no equity_history,
    5 parallel workers, All / REITs / InvITs / Green zone / Red zone / Help tabs.

    auto_fetch=False is used when this sits inside a tab group: Streamlit runs every tab's code on
    every rerun, so an automatic ~30 s NSE download would block the page for a tab nobody opened.
    The data then loads when the user clicks Refresh Data.
    """
    from src.data import reit_reference_tracker as _rrt

    st.markdown("## 🏠 REIT & InvIT Reference Tracker")
    st.caption(
        "🟢 **GREEN** – 52-week low date is more recent than the 52-week high.   "
        "🔴 **RED** – 52-week high date is more recent than the 52-week low.   "
        "All data sourced exclusively from **NSE bhavcopy** (official NSE end-of-day prices)."
    )

    # ── Session state ─────────────────────────────────────────────────────────
    st.session_state.setdefault("rr_df",         None)
    st.session_state.setdefault("rr_raw_df",     None)
    st.session_state.setdefault("rr_failed",     [])
    st.session_state.setdefault("rr_info",       "")
    st.session_state.setdefault("rr_fetched_at", "")
    st.session_state.setdefault("rr_want_fetch", False)
    if auto_fetch and not st.session_state.get("rr_auto_tried"):
        st.session_state["rr_auto_tried"] = True        # one automatic load per session, never a retry loop
        if st.session_state.rr_df is None:
            st.session_state.rr_want_fetch = True
    st.session_state.setdefault("rr_use_demo",   False)

    # ── Controls row ──────────────────────────────────────────────────────────
    _c1, _c2, _c3, _c4 = st.columns([1, 1, 2, 2])
    with _c1:
        if st.button("🔄 Refresh Data", key="rr_refresh", type="primary", use_container_width=True):
            _rrt.load_nse_year_ref.clear()
            st.session_state.rr_want_fetch = True
            st.rerun()
    with _c2:
        demo_val = st.checkbox("Demo mode", key="rr_demo", value=st.session_state.rr_use_demo)
        if demo_val != st.session_state.rr_use_demo:
            st.session_state.rr_use_demo   = demo_val
            st.session_state.rr_want_fetch = True
            st.rerun()
    with _c3:
        rr_search = st.text_input("🔍 Search symbol / company", placeholder="e.g. Embassy, REIT…", key="rr_search")
    with _c4:
        rr_sort = st.selectbox(
            "Sort by",
            [
                "52W Low Date (newest first)",
                "52W High Date (oldest first)",
                "Zone",
                "Symbol",
                "% Change (high to low)",
                "% Change (low to high)",
            ],
            key="rr_sort",
        )

    # ── Fetch ─────────────────────────────────────────────────────────────────
    if st.session_state.rr_want_fetch:
        _bar = st.progress(0.0, text="Connecting to NSE archives…")
        try:
            _df_new, _failed, _info = _rrt.fetch_all_ref(
                st.session_state.rr_use_demo,
                lambda frac, txt: _bar.progress(min(frac, 1.0), text=txt),
            )
            st.session_state.rr_df         = _df_new
            st.session_state.rr_failed     = _failed
            st.session_state.rr_info       = _info
            st.session_state.rr_fetched_at = datetime.now().strftime("%d-%b-%Y %H:%M:%S")
            st.session_state.rr_raw_df     = None if st.session_state.rr_use_demo else _rrt.load_nse_year_ref()
        except Exception as _exc:
            st.session_state.rr_info = f"Fetch error: {_exc}"
        finally:
            st.session_state.rr_want_fetch = False
            _bar.empty()

    _df_all   = st.session_state.rr_df
    _has_data = _df_all is not None and not _df_all.empty

    if st.session_state.rr_fetched_at:
        st.caption(
            f"⏱ Last fetched: {st.session_state.rr_fetched_at}"
            f"   •   {st.session_state.rr_info}"
        )
    if st.session_state.rr_failed:
        st.warning("Could not fetch: " + ", ".join(st.session_state.rr_failed))
    if not _has_data:
        st.info("No data yet — click **Refresh Data** above.")
        return

    # ── Search & sort ─────────────────────────────────────────────────────────
    _view = _rrt.prepare(_df_all)
    if rr_search:
        _q    = rr_search.strip()
        _mask = (
            _view["Symbol"].str.contains(_q, case=False, na=False) |
            _view["Company Name"].str.contains(_q, case=False, na=False)
        )
        _view = _view[_mask]

    if rr_sort == "52W Low Date (newest first)":
        _view = _view.sort_values("52W Low Date", ascending=False, na_position="last")
    elif rr_sort == "52W High Date (oldest first)":
        _view = _view.sort_values("52W High Date", ascending=True, na_position="last")
    elif rr_sort == "% Change (high to low)":
        _view = _view.sort_values("% Change", ascending=False)
    elif rr_sort == "% Change (low to high)":
        _view = _view.sort_values("% Change", ascending=True)
    elif rr_sort == "Zone":
        _zo = {"GREEN": 0, "RED": 1, "NEUTRAL": 2, "N/A": 3}
        _view = (
            _view.assign(_zr=_view["Zone"].map(_zo))
                 .sort_values(["_zr", "Symbol"])
                 .drop(columns="_zr")
        )
    else:
        _view = _view.sort_values("Symbol")

    # ── Download buttons ──────────────────────────────────────────────────────
    _stamp = datetime.now().strftime("%Y%m%d_%H%M")
    _dl1, _dl2, _dl3, _ = st.columns([1, 1, 1, 3])
    with _dl1:
        st.download_button(
            "⬇ CSV",
            data=_view.to_csv(index=False).encode("utf-8"),
            file_name=f"reit_invit_ref_{_stamp}.csv",
            mime="text/csv",
            use_container_width=True,
        )
    with _dl2:
        st.download_button(
            "⬇ Excel",
            data=_rrt.to_excel_bytes(_view),
            file_name=f"reit_invit_ref_{_stamp}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
    _raw_df = st.session_state.get("rr_raw_df")
    if _raw_df is not None and not _raw_df.empty:
        with _dl3:
            st.download_button(
                "⬇ Raw Bhavcopy",
                data=_rrt.raw_to_csv_bytes(_raw_df),
                file_name=f"bhavcopy_raw_{_stamp}.csv",
                mime="text/csv",
                use_container_width=True,
                help="Complete bhavcopy for all 11 symbols — one row per symbol per trading day.",
            )

    # ── Tabs ──────────────────────────────────────────────────────────────────
    _n_all   = len(_view)
    _n_reit  = int((_view["Type"] == "REIT").sum())
    _n_invit = int((_view["Type"] == "InvIT").sum())
    _n_green = int((_view["Zone"] == "GREEN").sum())
    _n_red   = int((_view["Zone"] == "RED").sum())

    _t_all, _t_reit, _t_invit, _t_green, _t_red, _t_help = st.tabs([
        f"📊 All ({_n_all})",
        f"🏢 REITs ({_n_reit})",
        f"⚡ InvITs ({_n_invit})",
        f"🟢 Green zone ({_n_green})",
        f"🔴 Red zone ({_n_red})",
        "ℹ Help",
    ])

    with _t_all:
        _rrt.show_table(_view, "No data yet.", key_prefix="rr_all")
    with _t_reit:
        _rrt.show_table(_view[_view["Type"] == "REIT"], "No REITs to show.", key_prefix="rr_reit")
    with _t_invit:
        _rrt.show_table(_view[_view["Type"] == "InvIT"], "No InvITs to show.", key_prefix="rr_invit")
    with _t_green:
        _rrt.show_table(_view[_view["Zone"] == "GREEN"], "No instruments in the green zone.", key_prefix="rr_green")
    with _t_red:
        _rrt.show_table(_view[_view["Zone"] == "RED"], "No instruments in the red zone.", key_prefix="rr_red")
    with _t_help:
        st.markdown("""
**Data source**

All prices and 52-week metrics come exclusively from the
**NSE bhavcopy** (official NSE end-of-day market data), downloaded from:
`nsearchives.nseindia.com`

The app downloads ~260 daily files (the past year of trading days) in
parallel on first load, then caches the result for 20 hours. Click
**Refresh Data** to force a fresh download.

**Instruments tracked (all from NSE bhavcopy)**

| Symbol | Company | Series |
|--------|---------|--------|
| EMBASSY | Embassy Office Parks REIT | RR |
| KRT | Knowledge Realty Trust | RR |
| BIRET | Brookfield India Real Estate Trust | RR |
| NXST | Nexus Select Trust | RR |
| MINDSPACE | Mindspace Business Parks REIT | RR |
| BAGMANE | Bagmane Prime Office REIT | RR |
| INDIGRID | IndiGrid Infrastructure Trust | IV |
| CUBEINVIT | Cube Highways Trust | IV |
| IRBINVIT | IRB InvIT Fund | IV |
| PGINVIT | PowerGrid Infrastructure Investment Trust | IV |
| NHIT | National Highways Infra Trust | IV |

**Price columns**
- **Open / Previous Close / Current Price** — from the most recent trading day's bhavcopy
- **52W Low / High** — min/max of daily high–low prices over the past 365 days
- **52W Low Date / High Date** — the exact trading day those extremes occurred

**Zone rule**
- 52-week low date more recent than 52-week high date → 🟢 GREEN
- 52-week high date more recent than 52-week low date → 🔴 RED

*For information only. Not investment advice.*
""")


# ── Page banner ───────────────────────────────────────────────────────────────

_SECTION_INFO = {
    "fundamentals":        ("📊 Fundamentals Scanner",        "Fundamental analysis from Screener.in",                     ["Screener.in", "NSE", "BSE"]),
    "ltha":                ("📈 Long Term Holding Stocks Analysis", "Fundamental analysis via Screener.in — LTVI ranking", ["Screener.in", "Long Term"]),
    "valuation_stocks":    ("📊 Valuation Stocks Analysis",   "Valuation-based stock analysis via Screener.in",            ["Screener.in", "Valuation"]),
    "technicals":          ("📈 Technical Analysis",          "DMA · EMA · GURU BUY · SMC Premium/Discount · ETF",        ["DMA", "EMA", "SMC", "ETF"]),
    "guru_smart_business": ("🏪 GURU Smart Business",         "Smart money concepts and business screening",               ["SMC", "Live NSE"]),
    "etf_strategy":        ("📊 GURU ETF Strategy",            "NSE listed ETF live data and analysis",                     ["NSE Live", "ETF"]),
    "rsi_screener":        ("📉 RSI Screener",                "Relative Strength Index based stock screening",             ["RSI", "Momentum"]),
    "base_price_screener": ("📐 Post RD Screener",            "Base price screener for stocks post RD events",             ["Base Price"]),
    "turtle_trading":      ("🐢 Turtle Trading",              "Turtle trading strategy breakout screening",                ["Breakout", "Turtle"]),
    "general_strategy":    ("🧭 General Strategy Screener",   "Guru Magic and general market strategy screening",          ["Guru Magic", "Pattern"]),
    "my_holdings":         ("💼 My Holdings",                 "Portfolio holdings and P&L overview",                       ["Portfolio", "P&L"]),
    "firstok_holdings":    ("🟢 Firstok Holdings",            "Firstok brokerage portfolio and P&L",                       ["Firstok", "Portfolio"]),
    "definedge_holdings":  ("📊 Definedge Holdings",          "Definedge brokerage portfolio and P&L",                    ["Definedge", "Portfolio"]),
    "dhan_holdings":       ("💫 Dhan Holdings",               "Dhan brokerage portfolio and P&L",                          ["Dhan", "Portfolio"]),
    "zerodha_holdings":    ("🟡 Zerodha Holdings",            "Zerodha brokerage portfolio and P&L",                       ["Zerodha", "Portfolio"]),
    "paiso_ka_jungle":     ("🌳 Firstock Paiso Ka Jungle",    "Firstock brokerage portfolio overview",                     ["Firstock", "Portfolio"]),
    "admin":               ("⚙️ Admin Panel",                 "User management and system administration",                 ["Admin"]),
    "nicolas_darvas":      ("📦 GURU Magic BOX Strategy", "GURU Magic BOX screener + NSE REIT & InvIT tracker", ["GURU Magic BOX", "REIT", "InvIT"]),
    "khazana":             ("📦 GURU Peace Of Mind Strategy", "GURU Peace Of Mind and Gold and Silver screeners with their own holdings books", ["GURU Peace Of Mind", "NIFTY50"]),
    "bullish_candle":      ("🕯️ GURU Bullish Candle Scanner", "Bullish Harami · Bullish Engulfing · Piercing Line scanner with investment calculator and holdings", ["Harami", "Engulfing", "Piercing"]),
    "heikin_ashi":         ("📈 GURU Heikein Ashi Candle Scanner", "Heikin-Ashi EMA7 × EMA22 cross · HA Close above all EMAs · near EMA7 scanner with investment calculator and holdings", ["EMA7×EMA22", "All EMAs", "Near EMA7"]),
    "etf_shop":            ("🛍️ GURU ETF SHOP", "Which ETF to buy today: price vs 20 DMA, 124 DMA (SRTV) and 52-week low, with green / red zone and the Today Buy lists", ["20 DMA", "SRTV", "52W Low"]),
    "reverse_db":          ("🔁 GURU Reverse BOX Strategy", "20-Day Moving Average ETF scan and holdings (GURU Reverse BOX)", ["GURU Reverse BOX", "ETF"]),
    "reit_reference":      ("🏠 REIT & InvIT Reference",      "Pure NSE bhavcopy REIT/InvIT tracker — reference implementation", ["Bhavcopy", "REIT", "InvIT"]),
}


def _render_page_banner():
    section = st.session_state.get("section", "nicolas_darvas")
    title, desc, badges = _SECTION_INFO.get(section, ("📊 GURU Scanner", "", []))
    badges_html = "".join(f'<span class="guru-banner-badge">{b}</span>' for b in badges)
    st.markdown(f"""
<div class="guru-page-banner">
    <div class="guru-banner-left">
        <span class="banner-breadcrumb">GURU Scanner /</span>
        <span class="banner-title">&nbsp;{title}</span>
    </div>
    <div class="guru-banner-right">{badges_html}</div>
</div>
""", unsafe_allow_html=True)


# ── Entry point ───────────────────────────────────────────────────────────────

_init()
_start_midnight_scheduler()   # start background refresh daemon (no-op after first call)
st.markdown(get_theme_css(st.session_state.dark_mode), unsafe_allow_html=True)

if not st.session_state.authenticated:
    render_login()
else:
    render_sidebar()
    _render_page_banner()
    section = st.session_state.section
    if section == "fundamentals":
        render_dashboard()
    elif section == "ltha":
        render_ltha()
    elif section == "valuation_stocks":
        render_valuation_stocks()
    elif section == "technicals":
        render_technicals()
    elif section == "general_strategy":
        render_general_strategy_screener()
    elif section == "guru_smart_business":
        render_guru_smart_business()
    elif section == "rsi_screener":
        render_rsi_screener()
    elif section == "base_price_screener":
        render_base_price_screener()
    elif section == "turtle_trading":
        render_turtle_trading()
    elif section == "etf_strategy":
        render_etf_strategy()
    elif section == "my_holdings":
        render_my_holdings()
    elif section in ("firstok_holdings", "definedge_holdings", "dhan_holdings", "zerodha_holdings"):
        render_broker_holdings(section)
    elif section == "paiso_ka_jungle":
        render_paiso_ka_jungle()
    elif section == "nicolas_darvas":
        render_nicolas_darvas()
    elif section == "khazana":
        render_khazana()
    elif section == "reverse_db":
        render_reverse_db()
    elif section == "bullish_candle":
        render_bullish_candle()
    elif section == "heikin_ashi":
        render_heikin_ashi()
    elif section == "etf_shop":
        render_etf_shop()
    elif section == "reit_reference":
        render_reit_reference()
    elif section == "admin" and st.session_state.user and st.session_state.user.get("is_admin"):
        render_admin()
