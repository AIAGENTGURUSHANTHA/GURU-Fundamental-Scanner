#!/usr/bin/env python3
"""
Midnight background refresh for GURU Fundamental Scanner.

Runs at 05:30 AM IST every day to pre-fetch and save fresh data to DB.
When users open the app next morning, _auto_restore_scan() loads fresh data.

Can also be run standalone:
    venv/bin/python scripts/midnight_refresh.py

Sections refreshed (all scan types):
  LTHA          ltha / ltha_top20   ScreenerScraper + NSE/yfinance/RSI
  Fundamentals  fundamentals        DataAggregator (NSE + Screener.in)
  Valuation     valuation           ScreenerScraper
  DMA           dma                 DMAFetcher
  EMA           ema                 EMAFetcher
  GURU Buy      guru_buy            GURUBuyFetcher
  SMC           smc                 SMCFetcher
  Daily Dukaan  daily_dukaan        DailyDukaanFetcher
  Life Long ETF ll_etf              LLETFFetcher
  EFF           eff                 EFFFetcher
  ETF DMA       etf_dma             DailyDukaanFetcher
  ETF Magic SIP etf_magic_sip       ETFMagicSIPFetcher
  RSI Stock     rsi_stock           RSIFetcher
  RSI ETF       rsi_etf             RSIFetcher
  Turtle Trade  turtle_trading      yfinance (inline)
  Darvas        darvas              yfinance (inline)
"""

import sys
import os
import json
import logging
import threading
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import time as _time

# NSE runs on IST; cloud servers run UTC, which made date.today() a day behind until
# 05:30 IST. Pin the process clock so every naive date/datetime call is IST.
if hasattr(_time, "tzset"):
    os.environ["TZ"] = "Asia/Kolkata"
    _time.tzset()

import pytz

from src.data.weeks import scan_week_bounds

REFRESH_HOUR    = 5     # daily refresh time, IST
REFRESH_MINUTE  = 30

IST             = pytz.timezone("Asia/Kolkata")
_LOGS_DIR       = os.path.join(_ROOT, "logs")
_TS_FILE        = os.path.join(_ROOT, ".last_midnight_refresh")
_MANUAL_TS_FILE = os.path.join(_ROOT, ".last_manual_refresh")
_LAST_DATA_REFRESH_KEY = "last_data_refresh_at"   # system_settings key, IST isoformat


# ── Logging ───────────────────────────────────────────────────────────────────

def _get_logger() -> logging.Logger:
    os.makedirs(_LOGS_DIR, exist_ok=True)
    log = logging.getLogger("midnight_refresh")
    if not log.handlers:
        log.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                                datefmt="%Y-%m-%d %H:%M:%S")
        fh = logging.FileHandler(os.path.join(_LOGS_DIR, "midnight_refresh.log"))
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(fh)
        log.addHandler(sh)
    return log


# ── Reference date ────────────────────────────────────────────────────────────

def _get_ref_date() -> date:
    """Last completed NSE session date, computed in IST (never the server's UTC clock).

    A weekday run after the close (16:30 IST or later) counts today; any earlier
    run, or a weekend run, uses the previous weekday. Fetchers also roll back to
    the last available trading day, so a holiday needs no special handling.
    """
    now = datetime.now(IST)
    d = now.date()
    if d.weekday() >= 5 or (now.hour, now.minute) < (16, 30):
        d -= timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
    return d


# ── Shared-default mirroring ──────────────────────────────────────────────────

class _SharedMirrorDB:
    """Wraps the DB so every scan saved for the admin is also written to the shared
    default (what users without their own scan are shown). Without this the nightly
    refresh updated only the admin's copy and everyone else kept seeing stale data."""

    def __init__(self, db, admin_phone: str) -> None:
        self._db, self._admin = db, admin_phone

    def __getattr__(self, name):
        return getattr(self._db, name)

    @staticmethod
    def _key(row):
        return row.get("symbol") or row.get("Symbol") if isinstance(row, dict) else None

    @staticmethod
    def _is_good(row) -> bool:
        """A usable row: no error, and (for price rows) a price present."""
        if not isinstance(row, dict) or row.get("error"):
            return False
        return not ("current_price" in row and row["current_price"] is None)

    def _keep_last_good(self, user_phone, scan_name, results_dicts, scan_type):
        """A symbol that failed tonight keeps its previous good row, and symbols absent
        from tonight's results are carried over, so one bad run can never shrink a scan
        or replace good data with errors."""
        try:
            prev = next((s for s in self._db.get_scan_sessions(user_phone, limit=50, scan_type=scan_type)
                         if s["scan_name"] == scan_name), None)
            if not prev:
                return results_dicts
            old = {self._key(r): r for r in json.loads(prev["results_json"]) if self._key(r)}
        except Exception:
            return results_dicts
        out, seen = [], set()
        for r in results_dicts:
            k = self._key(r)
            seen.add(k)
            out.append(old[k] if (k in old and not self._is_good(r) and self._is_good(old[k])) else r)
        out.extend(r for k, r in old.items() if k not in seen)
        return out

    def save_scan_session(self, user_phone, scan_name, results_dicts, scan_type="fundamentals"):
        if user_phone == self._admin:
            results_dicts = self._keep_last_good(user_phone, scan_name, results_dicts, scan_type)
        rid = self._db.save_scan_session(user_phone, scan_name, results_dicts, scan_type=scan_type)
        if user_phone == self._admin:
            from src.database.db_manager import SHARED_PHONE, SHARED_SCAN_NAME
            self._db.save_scan_session(SHARED_PHONE, SHARED_SCAN_NAME, results_dicts, scan_type=scan_type)
        return rid


# ── Generic fetcher helper ────────────────────────────────────────────────────

def _layout_regressed(old_rows, new_rows) -> list:
    """Fields every good OLD row had that the good NEW rows lack. A refresh that loses fields has changed the saved layout (the
    ETF magic SIP job once saved raw fetcher output: no price, no SRTV), and would overwrite a working scan with a broken one."""
    old_ok = [r for r in old_rows or [] if isinstance(r, dict) and not r.get("error")]
    new_ok = [r for r in new_rows or [] if isinstance(r, dict) and not r.get("error")]
    if not old_ok or not new_ok:
        return []
    return sorted(set.intersection(*(set(r) for r in old_ok)) - set.intersection(*(set(r) for r in new_ok)))


def _refresh_simple_fetcher(db, user_phone: str, scan_type: str,
                             fetch_fn, log, label: str,
                             workers: int = 10) -> None:
    """
    Load last saved scan, re-run fetch_fn(symbol, date) for each symbol, save back.
    Works for any fetcher that returns a pydantic model (model_dump()) or a plain dict.
    """
    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type=scan_type)
    if not sessions:
        log.info(f"[{label}] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol")]
    if not symbols:
        log.info(f"[{label}] No valid symbols in saved scan — skipping")
        return

    log.info(f"[{label}] Refreshing {len(symbols)} symbols...")

    results = [None] * len(symbols)
    lock    = threading.Lock()

    def _fetch(args):
        idx, sym = args
        try:
            r = fetch_fn(sym, _get_ref_date())
            if hasattr(r, "model_dump"):
                d = r.model_dump()
            elif isinstance(r, dict):
                d = r
            else:
                d = {"symbol": sym, "error": "unknown format"}
        except Exception as e:
            d = {"symbol": sym, "error": str(e)[:200]}
        with lock:
            results[idx] = d

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(_fetch, enumerate(symbols)))

    final = [r for r in results if r is not None]
    lost = _layout_regressed(old_results, final)
    if lost:
        log.error(f"[{label}] NOT saved: the refreshed rows lack fields the saved scan has ({lost}) - keeping the saved scan")
        return
    db.save_scan_session(user_phone, scan_name, final, scan_type=scan_type)
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[{label}] Saved {ok}/{len(final)} symbols OK")
    _log_freshness(log, label, final)


def _log_freshness(log, label: str, rows: list) -> None:
    """Warn when the saved Trading Day is behind NSE's latest completed session."""
    try:
        from collections import Counter
        from src.data.last_session import latest_session_date
        days = Counter(str(r.get("ref_date"))[:10] for r in rows
                       if isinstance(r, dict) and not r.get("error") and r.get("ref_date"))
        latest = latest_session_date()
        if days and latest:
            day = days.most_common(1)[0][0]
            if day < latest.isoformat():
                log.warning(f"[{label}] STALE: Trading Day {day} is behind the latest NSE session {latest}")
            else:
                log.info(f"[{label}] Trading Day {day} is current")
    except Exception:
        pass


# ── Entry point ───────────────────────────────────────────────────────────────

def run_refresh(admin_phone: str = "", screener_user: str = "",
                screener_pass: str = "", _stamp_auto: bool = True) -> None:
    """Run the full midnight refresh across ALL sections.

    Execution is split into three phases to maximise parallelism while
    respecting rate limits:

    Phase 1  — LTHA (Screener.in, sequential; top-20 depends on its result)
    Phase 2  — LTHA top-20 (yfinance) + Valuation + Fundamentals in parallel
               max 2 concurrent to stay within Screener.in rate limits
    Phase 3  — All 13 NSE / yfinance sections in parallel (max 5 at a time)
    """
    from config import config
    config.bootstrap()
    from src.database.db_manager import db

    log = _get_logger()
    log.info("=" * 60)
    log.info(f"Midnight refresh started — {datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}")

    phone  = admin_phone or config.ADMIN_PHONE or os.getenv("ADMIN_PHONE", "")
    if not phone:
        log.error("ADMIN_PHONE not set — cannot determine which user's scans to refresh. Aborting.")
        return

    db = _SharedMirrorDB(db, phone)   # admin saves also refresh the shared default

    s_user = screener_user or os.getenv("SCREENER_USERNAME", "")
    s_pass = screener_pass or os.getenv("SCREENER_PASSWORD", "")

    _SECTION_TIMEOUT = 300  # 5 min cap per section

    def _run_group(tasks: list, workers: int) -> None:
        """Submit all tasks to a pool and wait; log but suppress section errors."""
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(task) for task in tasks]
            for f in futures:
                try:
                    f.result(timeout=_SECTION_TIMEOUT)
                except FuturesTimeoutError:
                    log.error("A section timed out after 5 min — moving on")
                except Exception as exc:
                    log.error(f"Section error: {exc}")

    # ── Phase 1: LTHA (Screener.in; must finish before top-20) ──────────────
    ltha_data = _refresh_ltha(db, phone, s_user, s_pass, log)

    # ── Phase 2: top-20 (yfinance) + Valuation + Fundamentals in parallel ───
    phase2 = []
    if ltha_data:
        _d, _p, _l, _lg = db, phone, ltha_data, log
        phase2.append(lambda: _refresh_ltha_top20(_d, _p, _l, _lg))
    _d, _p, _u, _pw, _lg = db, phone, s_user, s_pass, log
    phase2.append(lambda: _refresh_valuation(_d, _p, _u, _pw, _lg))
    _d2, _p2, _lg2 = db, phone, log
    phase2.append(lambda: _refresh_fundamentals(_d2, _p2, _lg2))
    log.info(f"Phase 2: running {len(phase2)} Screener.in/yfinance sections in parallel...")
    _run_group(phase2, workers=2)

    # ── Official last-session bars: ONE NSE MCP session for every symbol of every section ──
    # (corrects a stale Yahoo bar). Afterwards the helper is cache-only, so the 15 parallel
    # sections never open MCP sessions beside the Darvas scan's own.
    from src.data import last_session
    try:
        _syms = {"NIFTYBEES", "RELIANCE", "HDFCBANK"}
        for _st in ("etf_dma", "reverse_db", "daily_dukaan", "ll_etf", "eff", "etf_magic_sip", "dma", "ema",
                    "guru_buy", "smc", "rsi_stock", "rsi_etf", "turtle_trading"):
            _ss = db.get_scan_sessions(phone, limit=1, scan_type=_st)
            if _ss:
                _syms.update(str(r.get("symbol")).upper() for r in json.loads(_ss[0]["results_json"])
                             if isinstance(r, dict) and r.get("symbol"))
        from src.data.reit_invit_tracker import SYMBOL_REGISTRY as _reit_reg
        _syms.update(e["symbol"] for e in _reit_reg)          # the REIT tab uses the official close too
        last_session.prefetch(_syms, ttl=7200)
        _got = sum(1 for s in _syms if last_session.get_bar(s))
        log.info(f"Official last-session bars: {_got}/{len(_syms)} symbols"
                 + (f" (latest session {last_session.latest_session_date()})" if _got else " — MCP unavailable"))
    except Exception as exc:
        log.warning(f"Official last-session prefetch failed ({exc})")
    last_session.set_network(False)

    # ── Official 52-week figures for every Darvas scan, fetched ONCE and calmly ──
    # (four Darvas scans in parallel used to hammer NSE's quote API; throttled, a scan got 0/50 answers
    # and fell back to self-computed 52-week values that fail the verification)
    from src.data import nse_quote
    try:
        _dsyms = []
        for _st in ("darvas", "darvas_nn50", "khazana", "pom_banknifty", "gold_silver"):
            _ss = db.get_scan_sessions(phone, limit=1, scan_type=_st)
            if _ss:
                _dsyms += [r.get("symbol") for r in json.loads(_ss[0]["results_json"]) if isinstance(r, dict)]
        _dsyms = [s for s in dict.fromkeys(_dsyms) if s]
        _n = nse_quote.preload(_dsyms)
        log.info(f"Official NSE 52-week figures preloaded: {_n}/{len(_dsyms)} symbols")
        # ... and for the REIT / InvIT scan (their own NSE series): without this the REIT refresh asked the throttled quote API
        # on its own, five symbols failed, and the 52-week high fell back to history figures (KRT 129.0 vs NSE's 129.07)
        from src.data.reit_invit_tracker import SYMBOL_REGISTRY as _rg
        _rsyms = [e["symbol"] for e in _rg]
        _rn = nse_quote.preload_reit(_rsyms)
        log.info(f"Official NSE REIT / InvIT 52-week figures preloaded: {_rn}/{len(_rsyms)} symbols")
    except Exception as exc:
        log.warning(f"Official 52-week preload failed ({exc})")

    # ── Phase 3: All NSE / yfinance sections in parallel (max 5 at a time) ──
    _d, _p, _lg = db, phone, log
    nse_tasks = [
        lambda: _refresh_rsi_scan(_d, _p, "rsi_stock", _lg),
        lambda: _refresh_rsi_scan(_d, _p, "rsi_etf",   _lg),
        lambda: _refresh_eff(_d, _p, _lg),
        lambda: _refresh_ll_etf(_d, _p, _lg),
        lambda: _refresh_daily_dukaan(_d, _p, _lg),
        lambda: _refresh_etf_dma(_d, _p, _lg),
        lambda: _refresh_etf_dma(_d, _p, _lg, "reverse_db", "Reverse-DB"),
        lambda: _refresh_etf_magic_sip(_d, _p, _lg),
        lambda: _refresh_dma(_d, _p, _lg),
        lambda: _refresh_ema(_d, _p, _lg),
        lambda: _refresh_guru_buy(_d, _p, _lg),
        lambda: _refresh_smc(_d, _p, _lg),
        lambda: _refresh_turtle_trading(_d, _p, _lg),
        lambda: _refresh_darvas(_d, _p, _lg),
        lambda: _refresh_darvas(_d, _p, _lg, "darvas_nn50"),
        lambda: _refresh_darvas(_d, _p, _lg, "khazana"),
        lambda: _refresh_darvas(_d, _p, _lg, "pom_banknifty"),
        lambda: _refresh_darvas(_d, _p, _lg, "gold_silver"),
        lambda: _refresh_bullish_candle(_d, _p, _lg),
        lambda: _refresh_heikin_ashi(_d, _p, _lg),
        lambda: _refresh_etf_shop(_d, _p, _lg),
        lambda: _refresh_reit(_d, _p, _lg),
    ]
    log.info(f"Phase 3: running {len(nse_tasks)} NSE/yfinance sections in parallel...")
    try:
        _run_group(nse_tasks, workers=5)
    finally:
        last_session.set_network(True)   # the in-app scheduler runs this inside the web server process
        nse_quote.clear_preload()

    # Persist "data refreshed today" in the DB (survives redeploys / app sleep) so a
    # missed night can be caught up; the file stamp is only for the sidebar label.
    try:
        db.set_system_setting(_LAST_DATA_REFRESH_KEY, datetime.now(IST).isoformat())
    except Exception as exc:
        log.warning(f"Could not store last-refresh marker: {exc}")
    if _stamp_auto:
        try:
            with open(_TS_FILE, "w") as f:
                f.write(datetime.now(IST).isoformat())
        except Exception:
            pass

    log.info("Midnight refresh completed.")
    log.info("=" * 60)


def run_manual_refresh(admin_phone: str = "", screener_user: str = "",
                       screener_pass: str = "") -> None:
    """Same as run_refresh but also writes the manual refresh timestamp."""
    run_refresh(admin_phone=admin_phone,
                screener_user=screener_user,
                screener_pass=screener_pass,
                _stamp_auto=False)   # a manual run must not be labelled "Auto-refresh"
    try:
        with open(_MANUAL_TS_FILE, "w") as f:
            f.write(datetime.now(IST).isoformat())
    except Exception:
        pass


# ── LTHA — Screener.in fundamental data ──────────────────────────────────────

def _refresh_ltha(db, user_phone: str, screener_user: str,
                  screener_pass: str, log) -> list:
    from src.scrapers.screener_scraper import ScreenerScraper

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="ltha")
    if not sessions:
        log.info("[LTHA] No saved scan found — skipping")
        return []

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol")]
    if not symbols:
        log.info("[LTHA] No valid symbols in saved scan — skipping")
        return []

    log.info(f"[LTHA] Refreshing {len(symbols)} symbols for scan '{scan_name}'...")

    scraper = ScreenerScraper()
    try:
        scraper._ensure_session(
            username=screener_user or None,
            password=screener_pass or None,
        )
    except Exception as e:
        log.error(f"[LTHA] Screener.in login failed: {e}")
        return []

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
            "ref_date": str(_get_ref_date()), "error": None,
        }
        try:
            data = scraper.fetch_company_data(sym)
            if data is None:
                rec["error"] = f"No data for {sym}"
            else:
                rec["company_name"]         = data.get("company_name") or sym
                rec["sector"]               = data.get("sector")
                rec["current_price"]        = data.get("current_price")
                rec["market_cap_cr"]        = data.get("market_cap_cr")
                rec["book_value"]           = data.get("book_value")
                rec["roe"]                  = data.get("roe")
                rec["ronw"]                 = data.get("ronw") or data.get("roe")
                rec["pledged_pct"]          = data.get("pledged_pct")
                rec["eps"]                  = data.get("eps") or data.get("eps_ttm")
                rec["enterprise_value_cr"]  = data.get("enterprise_value_cr")
                rec["revenue_cr"]           = data.get("revenue_cr")
                rec["nsps"]                 = data.get("nsps")
                rec["pb_ratio"]             = data.get("pb_ratio")
                rec["stock_pe"]             = data.get("stock_pe")
                rec["pronw"]                = data.get("pronw")
                rec["pnsps"]                = data.get("pnsps")
                _pb = rec["pb_ratio"] or 0
                _pe = rec["stock_pe"] or 0
                _pr = rec["pronw"]    or 0
                _ps = rec["pnsps"]    or 0
                if any([rec["pb_ratio"], rec["stock_pe"], rec["pronw"], rec["pnsps"]]):
                    rec["ltvi"] = round(_pb + _pe + _pr + _ps, 2)
        except Exception as e:
            rec["error"] = str(e)
        with lock:
            results[idx] = rec

    with ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(_fetch_one, enumerate(symbols)))

    final = [r for r in results if r is not None]
    db.save_scan_session(user_phone, scan_name, final, scan_type="ltha")
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[LTHA] Saved {ok}/{len(final)} symbols OK")
    return final


# ── LTHA Top 20 — NSE + yfinance + RSI ───────────────────────────────────────

def _refresh_ltha_top20(db, user_phone: str, ltha_data: list, log) -> None:
    import yfinance as yf
    from nsepython.rahu import _get_nse_session, headers as _nse_h

    valid   = [d for d in ltha_data if not d.get("error") and d.get("ltvi") is not None]
    if not valid:
        log.info("[Top20] No valid LTHA results — skipping")
        return
    sorted_ = sorted(valid, key=lambda x: (x.get("ltvi") is None,
                                            x.get("ltvi") or float("inf")))
    top20   = sorted_[:20]
    syms    = [d["symbol"] for d in top20]

    log.info(f"[Top20] Fetching NSE + yfinance + RSI for {len(syms)} symbols...")

    combined: dict = {}
    lock = threading.Lock()

    def _sf(v):
        try:
            return round(float(str(v).replace(",", "")), 2) if v is not None else None
        except Exception:
            return None

    def _parse_dt(raw):
        if not raw:
            return None
        try:
            s = str(raw).strip().split(" ")[0]
            for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d"):
                try:
                    return datetime.strptime(s.title(), fmt).strftime("%Y-%m-%d")
                except ValueError:
                    pass
        except Exception:
            pass
        return None

    # NSE GetQuoteApi
    try:
        sess = _get_nse_session()

        def _fetch_nse(sym: str) -> None:
            for url in (
                "https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
                f"?functionName=getSymbolData&marketType=N&series=EQ&symbol={sym}",
                "https://www.nseindia.com/api/NextApi/apiClient/GetQuoteApi"
                f"?functionName=getSymbolData&marketType=N&symbol={sym}",
            ):
                try:
                    r = sess.get(url, headers=_nse_h, timeout=8)
                    if r.status_code == 200:
                        j    = r.json()
                        eq   = j.get("equityResponse") or [{}]
                        row  = eq[0] if eq else {}
                        pi   = row.get("priceInfo")  or {}
                        meta = row.get("metaData")   or {}
                        ord_ = row.get("orderBook")  or {}
                        trd  = row.get("tradeInfo")  or {}
                        cp   = _sf(ord_.get("lastPrice") or trd.get("lastPrice") or meta.get("closePrice"))
                        pc   = _sf(meta.get("previousClose") or trd.get("previousPrice"))
                        pct  = _sf(meta.get("pChange"))
                        if pct is None and cp and pc and pc > 0:
                            pct = round((cp - pc) / pc * 100, 2)
                        with lock:
                            combined[sym] = {
                                "current_price":    cp,  "prev_close":       pc,
                                "pct_change":       pct,
                                "week52_high":      _sf(pi.get("yearHigh")),
                                "week52_low":       _sf(pi.get("yearLow")),
                                "week52_high_date": _parse_dt(pi.get("yearHightDt")),
                                "week52_low_date":  _parse_dt(pi.get("yearLowDt")),
                            }
                        return
                except Exception:
                    pass

        with ThreadPoolExecutor(max_workers=20) as ex:
            list(ex.map(_fetch_nse, syms))
    except Exception as e:
        log.warning(f"[Top20] NSE fetch error: {e}")

    # yfinance fallback for 52W + prev_close
    yf_missing = [s for s in syms if not combined.get(s, {}).get("week52_high")]
    if yf_missing:
        def _fetch_yf(sym: str) -> None:
            try:
                hist   = yf.Ticker(f"{sym}.NS").history(period="52wk", auto_adjust=True)
                if not hist.empty:
                    close  = hist["Close"].dropna()
                    yh     = round(float(close.max()), 2)
                    yl     = round(float(close.min()), 2)
                    yhdt   = close.idxmax()
                    yldt   = close.idxmin()
                    ypc    = round(float(close.iloc[-1]), 2)
                    with lock:
                        ex_d = combined.setdefault(sym, {})
                        ex_d.update({
                            "week52_high":      yh,  "week52_low":       yl,
                            "week52_high_date": str(yhdt.date()) if yh else None,
                            "week52_low_date":  str(yldt.date()) if yl else None,
                        })
                        if not ex_d.get("prev_close"):
                            ex_d["prev_close"] = ypc
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=10) as ex:
            list(ex.map(_fetch_yf, yf_missing))

    # RSI-14 for all 20 symbols
    def _fetch_rsi(sym: str) -> None:
        try:
            hist = yf.Ticker(f"{sym}.NS").history(period="1y", auto_adjust=True)
            if not hist.empty:
                rc = hist["Close"].dropna()
                if len(rc) >= 15:
                    rd    = rc.diff().dropna()
                    avg_g = rd.clip(lower=0).ewm(com=13, adjust=False).mean()
                    avg_l = (-rd.clip(upper=0)).ewm(com=13, adjust=False).mean()
                    lv    = avg_l.iloc[-1]
                    rsi   = round(100 - 100 / (1 + avg_g.iloc[-1] / lv), 2) if lv > 0 else 100.0
                    with lock:
                        combined.setdefault(sym, {})["rsi"] = rsi
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(_fetch_rsi, syms))

    # Screener fallback for current_price & pct_change
    for d in top20:
        sym = d["symbol"]
        combined.setdefault(sym, {})
        if not combined[sym].get("current_price") and d.get("current_price"):
            combined[sym]["current_price"] = d["current_price"]
    for sym in syms:
        d = combined.get(sym, {})
        if d.get("pct_change") is None and d.get("current_price") and d.get("prev_close"):
            pc = d["prev_close"]
            cp = d["current_price"]
            if pc > 0:
                d["pct_change"] = round((cp - pc) / pc * 100, 2)

    # Build rows and save
    lt20_rows = []
    for i, d in enumerate(top20, 1):
        sym  = d["symbol"]
        w    = combined.get(sym, {})
        wh   = w.get("week52_high")
        wl   = w.get("week52_low")
        whd  = w.get("week52_high_date") or "—"
        wld  = w.get("week52_low_date")  or "—"
        cp   = w.get("current_price") or d.get("current_price")
        pc   = w.get("prev_close")
        pct  = w.get("pct_change")
        pfl  = round((cp - wl) / wl * 100, 2) if cp and wl and wl > 0 else None
        zone = ("🟢 Green" if (wld != "—" and whd != "—" and wld >= whd)
                else ("🔴 Red" if (wld != "—" and whd != "—") else "—"))
        lt20_rows.append({
            "Rank": i, "Symbol": sym,
            "Company Name":    d.get("company_name") or sym,
            "Current Price":   cp,  "Prev Close":      pc,
            "% Day Change":    pct,
            "52W Low (₹)":     wl,  "52W Low Date":    wld,
            "52W High (₹)":    wh,  "52W High Date":   whd,
            "% Above 52W Low": pfl, "Zone":             zone,
            "RSI":             w.get("rsi"),
        })

    db.save_scan_session(user_phone, "ltha_top20_snapshot", lt20_rows, scan_type="ltha_top20")
    ok = sum(1 for r in lt20_rows if r.get("Current Price") is not None)
    log.info(f"[Top20] Saved {ok}/{len(lt20_rows)} rows with price data")


# ── Valuation — Screener.in (raw dict format) ─────────────────────────────────

def _refresh_valuation(db, user_phone: str, screener_user: str,
                       screener_pass: str, log) -> None:
    from src.scrapers.screener_scraper import ScreenerScraper

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="valuation")
    if not sessions:
        log.info("[Valuation] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol")]
    if not symbols:
        log.info("[Valuation] No valid symbols — skipping")
        return

    log.info(f"[Valuation] Refreshing {len(symbols)} symbols...")

    scraper = ScreenerScraper()
    try:
        scraper._ensure_session(
            username=screener_user or None,
            password=screener_pass or None,
        )
    except Exception as e:
        log.error(f"[Valuation] Screener.in login failed: {e}")
        return

    results = [None] * len(symbols)
    lock    = threading.Lock()

    def _fetch_one(args):
        idx, sym = args
        rec = {"number": idx + 1, "symbol": sym, "error": None}
        try:
            data = scraper.fetch_company_data(sym)
            if data is None:
                rec["error"] = f"No data for {sym}"
            else:
                rec.update(data)
                rec["number"] = idx + 1
        except Exception as e:
            rec["error"] = str(e)
        with lock:
            results[idx] = rec

    with ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(_fetch_one, enumerate(symbols)))

    final = [r for r in results if r is not None]
    db.save_scan_session(user_phone, scan_name, final, scan_type="valuation")
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[Valuation] Saved {ok}/{len(final)} symbols OK")


# ── Fundamentals — DataAggregator (NSE + Screener.in) ────────────────────────

def _refresh_fundamentals(db, user_phone: str, log) -> None:
    try:
        from src.data.aggregator import DataAggregator
    except ImportError as e:
        log.warning(f"[Fundamentals] Cannot import DataAggregator: {e} — skipping")
        return

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="fundamentals")
    if not sessions:
        log.info("[Fundamentals] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol")]
    if not symbols:
        log.info("[Fundamentals] No valid symbols — skipping")
        return

    log.info(f"[Fundamentals] Refreshing {len(symbols)} symbols...")

    agg     = DataAggregator()
    results = [None] * len(symbols)
    lock    = threading.Lock()

    def _fetch_one(args):
        idx, sym = args
        try:
            r = agg.fetch_stock(sym)
            d = r.model_dump()
        except Exception as e:
            d = {"symbol": sym, "company_name": sym, "error": str(e)}
        with lock:
            results[idx] = d

    with ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(_fetch_one, enumerate(symbols)))

    final = [r for r in results if r is not None]
    db.save_scan_session(user_phone, scan_name, final, scan_type="fundamentals")
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[Fundamentals] Saved {ok}/{len(final)} symbols OK")


# ── RSI — both rsi_stock and rsi_etf ─────────────────────────────────────────

def _refresh_rsi_scan(db, user_phone: str, scan_type: str, log) -> None:
    from src.scrapers.rsi_fetcher import RSIFetcher

    label = "RSI-Stock" if scan_type == "rsi_stock" else "RSI-ETF"

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type=scan_type)
    if not sessions:
        log.info(f"[{label}] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = list({r.get("symbol") for r in old_results if r.get("symbol")})
    if not symbols:
        log.info(f"[{label}] No symbols in saved scan")
        return

    log.info(f"[{label}] Refreshing RSI for {len(symbols)} symbols...")

    fetcher = RSIFetcher()
    results: dict = {}
    lock    = threading.Lock()

    def _fetch_one(sym: str) -> None:
        try:
            r = fetcher.fetch(sym, _get_ref_date())
            with lock:
                results[sym] = r
        except Exception:
            with lock:
                results[sym] = None

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(_fetch_one, symbols))

    dicts = []
    for sym in symbols:
        r = results.get(sym)
        if r is None:
            dicts.append({"symbol": sym, "error": "fetch failed"})
        elif hasattr(r, "model_dump"):
            dicts.append(r.model_dump(mode="json"))
        else:
            dicts.append({"symbol": sym, "error": "unknown format"})

    db.save_scan_session(user_phone, scan_name, dicts, scan_type=scan_type)
    ok = sum(1 for d in dicts if not d.get("error"))
    log.info(f"[{label}] Saved {ok}/{len(dicts)} symbols OK")


# ── ETF sections ──────────────────────────────────────────────────────────────

def _refresh_eff(db, user_phone: str, log) -> None:
    from src.scrapers.eff_fetcher import EFFFetcher
    _refresh_simple_fetcher(db, user_phone, "eff",
                             EFFFetcher().fetch, log, "EFF", workers=5)


def _refresh_ll_etf(db, user_phone: str, log) -> None:
    from src.scrapers.ll_etf_fetcher import LLETFFetcher
    _refresh_simple_fetcher(db, user_phone, "ll_etf",
                             LLETFFetcher().fetch, log, "LL-ETF", workers=5)


def _refresh_daily_dukaan(db, user_phone: str, log) -> None:
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    _refresh_simple_fetcher(db, user_phone, "daily_dukaan",
                             DailyDukaanFetcher().fetch, log, "Daily-Dukaan", workers=10)


def _refresh_etf_dma(db, user_phone: str, log, scan_type: str = "etf_dma", label: str = "ETF-DMA") -> None:
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    _refresh_simple_fetcher(db, user_phone, scan_type,
                             DailyDukaanFetcher().fetch, log, label, workers=10)


def _refresh_etf_magic_sip(db, user_phone: str, log) -> None:
    """Re-scan the saved ETF magic SIP list and save it in the SAME row layout the page shows (number, current price, previous
    close, % change, 124 DMA, SRTV ...). The generic refresh used to save the fetcher's raw output (no price, no SRTV), so every
    night turned a good scan into a table full of "None" and an unadjusted 124 DMA (PSUBANK 197.75 instead of ~86)."""
    from src.data import last_session
    from src.data import nse_mcp
    from src.data.etf_magic_sip import build_result_rows
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="etf_magic_sip")
    if not sessions:
        log.info("[ETF-Magic-SIP] No saved scan — skipping")
        return
    scan_name = sessions[0]["scan_name"]
    old_rows = [r for r in json.loads(sessions[0]["results_json"]) if isinstance(r, dict) and r.get("symbol")]
    symbols = list(dict.fromkeys(str(r["symbol"]).strip().upper() for r in old_rows))
    if not symbols:
        log.info("[ETF-Magic-SIP] No valid symbols in saved scan — skipping")
        return
    sources = {str(r["symbol"]).strip().upper(): r for r in old_rows}        # keeps number, company code, monthly amounts
    ref = _get_ref_date()
    log.info(f"[ETF-Magic-SIP] Refreshing {len(symbols)} symbols...")

    try:                                                   # the official history of every ETF in ONE MCP session (as the page does)
        official = nse_mcp.fetch_history_ohlc(symbols, ref, days=300)
    except Exception:
        official = {}
    fetcher = ETFMagicSIPFetcher()
    histories: dict = {}

    def _one(sym: str) -> None:
        try:
            histories[sym] = fetcher.fetch(sym, ref, str(sources[sym].get("company_code") or ""), official.get(sym))
        except Exception as exc:
            histories[sym] = {"symbol": sym, "dma124": None, "error": f"History fetch failed: {str(exc)[:150]}"}

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(_one, symbols))

    quotes: dict = {}                                      # NSE's official last-session close, like the page's price layer
    try:
        last_session.prefetch(symbols)
        for sym in symbols:
            bar = last_session.get_bar(sym)
            if bar and bar.get("close"):
                quotes[sym] = {"price": bar["close"], "prev_close": bar.get("prev_close"),
                               "time": datetime.fromisoformat(str(bar["date"])[:10]).strftime("%d-%b-%Y") + " 15:30:00"}
    except Exception as exc:
        log.warning(f"[ETF-Magic-SIP] official closes unavailable ({exc}) - the history close is used")

    rows = build_result_rows(symbols, sources, histories, quotes)
    lost = _layout_regressed([r for r in old_rows if "srtv" in r], rows)           # an old-format scan has nothing to compare with
    if lost:
        log.error(f"[ETF-Magic-SIP] NOT saved: the refreshed rows lack fields the saved scan has ({lost}) - keeping the saved scan")
        return
    db.save_scan_session(user_phone, scan_name, rows, scan_type="etf_magic_sip")
    ok = sum(1 for r in rows if not r.get("error"))
    log.info(f"[ETF-Magic-SIP] Saved {ok}/{len(rows)} symbols OK")
    _log_freshness(log, "ETF-Magic-SIP", rows)


# ── Technical analysis sections ───────────────────────────────────────────────

def _refresh_dma(db, user_phone: str, log) -> None:
    from src.scrapers.dma_fetcher import DMAFetcher
    _refresh_simple_fetcher(db, user_phone, "dma",
                             DMAFetcher().fetch_dma, log, "DMA", workers=5)


def _refresh_ema(db, user_phone: str, log) -> None:
    from src.scrapers.ema_fetcher import EMAFetcher
    _refresh_simple_fetcher(db, user_phone, "ema",
                             EMAFetcher().fetch_ema, log, "EMA", workers=5)


def _refresh_guru_buy(db, user_phone: str, log) -> None:
    from src.scrapers.guru_buy_fetcher import GURUBuyFetcher
    _refresh_simple_fetcher(db, user_phone, "guru_buy",
                             GURUBuyFetcher().fetch, log, "GURU-Buy", workers=10)


def _refresh_smc(db, user_phone: str, log) -> None:
    from src.scrapers.smc_fetcher import SMCFetcher
    _refresh_simple_fetcher(db, user_phone, "smc",
                             SMCFetcher().fetch, log, "SMC", workers=5)


def _refresh_bullish_candle(db, user_phone: str, log) -> None:
    """Re-scan the saved GURU Bullish Candle Scanner symbols for the latest completed session (the Apps Script's
    nightly run). NSE MCP candles first, Yahoo only for what the MCP lacks."""
    from src.scrapers.candle_fetcher import BullishCandleFetcher

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="bullish_candle")
    if not sessions:
        log.info("[BullishCandle] No saved scan — skipping")
        return
    scan_name = sessions[0]["scan_name"]
    symbols   = [r.get("symbol") for r in json.loads(sessions[0]["results_json"]) if r.get("symbol")]
    if not symbols:
        log.info("[BullishCandle] No valid symbols — skipping")
        return
    log.info(f"[BullishCandle] Scanning {len(symbols)} symbols...")
    rows = BullishCandleFetcher().fetch_many(symbols, ref_date=_get_ref_date())
    db.save_scan_session(user_phone, scan_name, rows, scan_type="bullish_candle")
    ok = sum(1 for r in rows if not r.get("error"))
    found = sum(1 for r in rows if r.get("harami") or r.get("engulfing") or r.get("piercing"))
    log.info(f"[BullishCandle] Saved {ok}/{len(rows)} symbols OK — {found} with a bullish pattern")
    _log_freshness(log, "BullishCandle", rows)


def _refresh_heikin_ashi(db, user_phone: str, log) -> None:
    """Re-scan the saved GURU Heikein Ashi Candle Scanner symbols for the latest completed session (the Apps Script's
    10 PM trigger). NSE MCP history first, Yahoo only for what the MCP lacks."""
    from src.scrapers.ha_fetcher import HeikinAshiFetcher

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="heikin_ashi")
    if not sessions:
        log.info("[HeikinAshi] No saved scan — skipping")
        return
    scan_name = sessions[0]["scan_name"]
    symbols   = [r.get("symbol") for r in json.loads(sessions[0]["results_json"]) if r.get("symbol")]
    if not symbols:
        log.info("[HeikinAshi] No valid symbols — skipping")
        return
    log.info(f"[HeikinAshi] Scanning {len(symbols)} symbols...")
    rows = HeikinAshiFetcher().fetch_many(symbols, ref_date=_get_ref_date())
    db.save_scan_session(user_phone, scan_name, rows, scan_type="heikin_ashi")
    ok = sum(1 for r in rows if not r.get("error"))
    found = sum(1 for r in rows if r.get("cross722") or r.get("crossall") or r.get("nearema7"))
    log.info(f"[HeikinAshi] Saved {ok}/{len(rows)} symbols OK — {found} with a signal")
    _log_freshness(log, "HeikinAshi", rows)


def _refresh_etf_shop(db, user_phone: str, log) -> None:
    """Re-scan the saved GURU ETF SHOP list (the sheet's 30 ETFs when nothing is saved yet) for the latest completed session,
    so every user's page opens with the data already there. NSE MCP + NSE quote API first, Yahoo only for what they lack."""
    from src.data import etf_shop as _E
    from src.scrapers.etf_shop_fetcher import ETFShopFetcher

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="etf_shop")
    scan_name, symbols = "GURU ETF SHOP", list(_E.DEFAULT_SYMBOLS)
    if sessions:
        scan_name = sessions[0]["scan_name"]
        symbols = [r.get("symbol") for r in json.loads(sessions[0]["results_json"]) if r.get("symbol")] or symbols
    log.info(f"[ETFShop] Scanning {len(symbols)} ETFs...")
    rows = ETFShopFetcher().fetch_many(symbols, ref_date=_get_ref_date())
    db.save_scan_session(user_phone, scan_name, rows, scan_type="etf_shop")
    ok = sum(1 for r in rows if not r.get("error"))
    log.info(f"[ETFShop] Saved {ok}/{len(rows)} ETFs OK")
    _log_freshness(log, "ETFShop", rows)


# ── Turtle Trading (inline yfinance) ─────────────────────────────────────────

def _refresh_turtle_trading(db, user_phone: str, log) -> None:
    import yfinance as yf

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="turtle_trading")
    if not sessions:
        log.info("[TurtleTrade] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol")]
    if not symbols:
        log.info("[TurtleTrade] No valid symbols — skipping")
        return

    log.info(f"[TurtleTrade] Refreshing {len(symbols)} symbols...")

    results = [None] * len(symbols)
    lock    = threading.Lock()

    def _fetch_tt(args):
        idx, sym = args
        rec = {
            "symbol": sym, "company_name": sym,
            "current_price": None, "prev_close": None,
            "week52_low": None, "week52_low_date": None,
            "week52_high": None, "week52_high_date": None,
            "day55_high": None, "day55_high_date": None,
            "day20_low":  None, "day20_low_date":  None,
            "diff_pct": None, "gtt_trigger": None,
            "zone": None, "error": None,
        }
        try:
            t    = yf.Ticker(f"{sym}.NS")
            hist = t.history(period="1y", interval="1d", auto_adjust=True)
            if hist is None or hist.empty:
                rec["error"] = "No data from Yahoo Finance"
            else:
                if hist.index.tz is not None:
                    hist.index = hist.index.tz_localize(None)
                # Yahoo can lag a session or end with an all-NaN placeholder row
                from src.data import last_session as _ls
                hist = _ls.patch_history(sym, hist, _get_ref_date())
                hist = hist[hist["Close"].notna()]
                # Company name
                try:
                    fi = t.fast_info
                    for _a in ("long_name", "longName", "short_name", "shortName"):
                        v = getattr(fi, _a, None)
                        if v:
                            rec["company_name"] = str(v)
                            break
                    pc_raw = getattr(fi, "previous_close", None)
                    if pc_raw:
                        rec["prev_close"] = round(float(pc_raw), 2)
                except Exception:
                    pass
                rec["current_price"] = round(float(hist["Close"].iloc[-1]), 2)
                # 55D High
                h55 = hist.tail(55)
                if not h55.empty:
                    rec["day55_high"] = round(float(h55["High"].max()), 2)
                    try:
                        rec["day55_high_date"] = str(h55["High"].idxmax().date())
                    except Exception:
                        pass
                # 20D Low
                h20 = hist.tail(20)
                if not h20.empty:
                    rec["day20_low"] = round(float(h20["Low"].min()), 2)
                    try:
                        rec["day20_low_date"] = str(h20["Low"].idxmin().date())
                    except Exception:
                        pass
                # % diff vs 55D high
                cp  = rec["current_price"]
                h55v = rec["day55_high"]
                if cp and h55v:
                    rec["diff_pct"] = round((h55v - cp) / cp * 100, 2)
                    if rec["diff_pct"] > 10:
                        rec["gtt_trigger"] = h55v
                # 52W High / Low
                rec["week52_high"]      = round(float(hist["High"].max()), 2)
                rec["week52_low"]       = round(float(hist["Low"].min()),  2)
                try:
                    rec["week52_high_date"] = str(hist["High"].idxmax().date())
                    rec["week52_low_date"]  = str(hist["Low"].idxmin().date())
                except Exception:
                    pass
                _hd = rec.get("week52_high_date") or ""
                _ld = rec.get("week52_low_date")  or ""
                if _hd and _ld:
                    rec["zone"] = "Green" if _ld > _hd else "Red"
        except Exception as e:
            rec["error"] = str(e)[:200]
        with lock:
            results[idx] = rec

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(_fetch_tt, enumerate(symbols)))

    final = [r for r in results if r is not None]
    db.save_scan_session(user_phone, scan_name, final, scan_type="turtle_trading")
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[TurtleTrade] Saved {ok}/{len(final)} symbols OK")


# ── Darvas (inline yfinance) ──────────────────────────────────────────────────

def _bundle_with_retry(fetch_bundle, symbols: list, day, official: dict, log, label: str,
                       passes: int = 3, pause: float = 25.0) -> dict:
    """NSE MCP bundle for `symbols`, re-asking for the unresolved ones when a whole batch fails.

    The MCP answers "Server returned an error response" in bursts (one run resolved 0 of 50 on every Darvas
    scan, an hour after another resolved 50 of 50), which silently pushed every symbol onto the weaker
    fallback. A few symbols may legitimately be unknown to it (a new listing), so up to a tenth missing is
    accepted without waiting.
    """
    out = dict(fetch_bundle(symbols, day, official=official))
    for n in range(1, passes):
        missing = [s for s in symbols if s not in out]
        if len(missing) <= max(1, len(symbols) // 10):
            break
        log.info(f"[Darvas:{label}] NSE MCP resolved {len(out)}/{len(symbols)} - retrying {len(missing)} "
                 f"in {pause:.0f}s (pass {n + 1}/{passes})")
        _time.sleep(pause)
        out.update(fetch_bundle(missing, day, official=official))
    return out


def _refresh_darvas(db, user_phone: str, log, scan_type: str = "darvas") -> None:
    """Refresh Guru Magic scan.  Primary: NSE equity_history.  Fallback: yfinance."""
    import math
    import pandas as pd

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type=scan_type)
    if not sessions:
        log.info(f"[Darvas:{scan_type}] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol")]
    if not symbols:
        log.info("[Darvas] No valid symbols — skipping")
        return

    log.info(f"[Darvas] Refreshing {len(symbols)} symbols via NSE equity_history...")
    ref_date = _get_ref_date()
    start_d  = ref_date - timedelta(days=380)

    results = [None] * len(symbols)
    lock    = threading.Lock()

    # Primary: official NSE MCP (same source as the live Darvas scan). Symbols it
    # cannot fully resolve fall through to the nsepython / yfinance logic below.
    _mcp_data: dict = {}
    _official: dict = {}
    try:
        from src.data.nse_mcp import fetch_darvas_bundle, mcp_eligible, today_ist
        from src.data.nse_quote import fetch_official_52w
        if mcp_eligible(ref_date):
            _official = fetch_official_52w(symbols)          # NSE's own (adjusted) 52W figures
            _mcp_data = _bundle_with_retry(fetch_darvas_bundle, symbols, today_ist(), _official, log, scan_type)
        log.info(f"[Darvas:{scan_type}] official NSE 52W figures for {len(_official)}/{len(symbols)} symbols")
        from src.data import nse_mcp as _nm
        log.info(f"[Darvas:{scan_type}] NSE MCP resolved {len(_mcp_data)}/{len(symbols)} symbols"
                 + (f" — first error: {_nm.LAST_ERROR}" if _nm.LAST_ERROR and len(_mcp_data) < len(symbols) else ""))
    except Exception as exc:
        log.warning(f"[Darvas:{scan_type}] NSE MCP unavailable ({exc}) — using legacy fetch")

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
            nse_ok = False
            _m = _mcp_data.get(sym)
            if _m:
                rec.update(_m)
                rec["data_source"] = "NSE MCP"
                hd, ld = rec["week52_high_date"] or "", rec["week52_low_date"] or ""
                if hd and ld:
                    rec["zone"] = "🟢 Green" if ld > hd else "🔴 Red"
                nse_ok = True
            try:
                from nsepython import equity_history
                raw = None if nse_ok else equity_history(sym, "EQ",
                                     start_d.strftime("%d-%m-%Y"),
                                     ref_date.strftime("%d-%m-%Y"))
                if raw is not None and isinstance(raw, pd.DataFrame) and not raw.empty:
                    df = pd.DataFrame({
                        "_dt":  pd.to_datetime(raw["CH_TIMESTAMP"],           errors="coerce"),
                        "Close": pd.to_numeric(raw["CH_CLOSING_PRICE"],        errors="coerce"),
                        "Prev":  pd.to_numeric(raw["CH_PREVIOUS_CLS_PRICE"],   errors="coerce"),
                        "High":  pd.to_numeric(raw["CH_TRADE_HIGH_PRICE"],     errors="coerce"),
                        "Low":   pd.to_numeric(raw["CH_TRADE_LOW_PRICE"],      errors="coerce"),
                    }).dropna(subset=["_dt", "Close"]).sort_values("_dt")
                    df = df[df["_dt"].dt.date <= ref_date]
                    if not df.empty:
                        last = df.iloc[-1]
                        cp   = float(last["Close"])
                        pc   = float(last["Prev"]) if not pd.isna(last["Prev"]) else cp
                        rec["current_price"] = round(cp, 2)
                        rec["prev_close"]    = round(pc, 2)
                        rec["ref_date"]      = str(last["_dt"].date())
                        if pc and pc > 0:
                            rec["pct_change"] = round((cp - pc) / pc * 100, 2)

                        df_52w = df[df["_dt"].dt.date > ref_date - timedelta(days=365)]
                        if df_52w.empty:
                            df_52w = df
                        wh_idx = df_52w["High"].idxmax()
                        wl_idx = df_52w["Low"].idxmin()
                        rec["week52_high"]      = round(float(df_52w.loc[wh_idx, "High"]), 2)
                        rec["week52_low"]       = round(float(df_52w.loc[wl_idx, "Low"]),  2)
                        rec["week52_high_date"] = str(df_52w.loc[wh_idx, "_dt"].date())
                        rec["week52_low_date"]  = str(df_52w.loc[wl_idx, "_dt"].date())
                        hd = rec["week52_high_date"] or ""
                        ld = rec["week52_low_date"]  or ""
                        if hd and ld:
                            rec["zone"] = "🟢 Green" if ld > hd else "🔴 Red"

                        prev_mon, prev_fri = scan_week_bounds(ref_date)   # one shared week rule
                        pw = df[(df["_dt"].dt.date >= prev_mon) &
                                (df["_dt"].dt.date <= prev_fri)]
                        if not pw.empty:
                            imax = pw["High"].idxmax()
                            rec["prev_week_high"]         = round(float(pw.loc[imax, "High"]), 2)
                            rec["prev_week_high_date"]    = str(pw.loc[imax, "_dt"].date())
                            rec["prev_week_high_rounded"] = math.ceil(rec["prev_week_high"])
                        nse_ok = True
            except Exception as _e:
                log.warning(f"[Darvas] NSE eq_hist failed for {sym}: {_e}")

            if not nse_ok:
                import yfinance as yf
                t    = yf.Ticker(f"{sym}.NS")
                hist = t.history(start=str(start_d),
                                 end=str(ref_date + timedelta(days=1)),
                                 interval="1d", auto_adjust=True)
                if hist is None or hist.empty:
                    rec["error"] = "No data from NSE/yfinance"
                else:
                    if hist.index.tz is not None:
                        hist.index = hist.index.tz_localize(None)
                    hist = hist.sort_index()
                    hist = hist[hist.index.date <= ref_date]
                    if not hist.empty:
                        rec["ref_date"]      = str(hist.index[-1].date())
                        cp = float(hist["Close"].iloc[-1])
                        pc = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else cp
                        rec["current_price"] = round(cp, 2)
                        rec["prev_close"]    = round(pc, 2)
                        if pc and pc > 0:
                            rec["pct_change"] = round((cp - pc) / pc * 100, 2)
                        h52 = hist[hist.index.date > ref_date - timedelta(days=365)]
                        if h52.empty:
                            h52 = hist
                        rec["week52_high"]      = round(float(h52["High"].max()), 2)
                        rec["week52_low"]       = round(float(h52["Low"].min()),  2)
                        rec["week52_high_date"] = str(h52["High"].idxmax().date())
                        rec["week52_low_date"]  = str(h52["Low"].idxmin().date())
                        hd = rec["week52_high_date"] or ""
                        ld = rec["week52_low_date"]  or ""
                        if hd and ld:
                            rec["zone"] = "🟢 Green" if ld > hd else "🔴 Red"
                        prev_mon, prev_fri = scan_week_bounds(ref_date)   # one shared week rule
                        pw = hist[(hist.index.date >= prev_mon) &
                                  (hist.index.date <= prev_fri)]
                        if not pw.empty:
                            imax_dt = pw["High"].idxmax()
                            rec["prev_week_high"]         = round(float(pw.loc[imax_dt, "High"]), 2)
                            rec["prev_week_high_date"]    = str(imax_dt.date())
                            rec["prev_week_high_rounded"] = math.ceil(rec["prev_week_high"])

            try:
                import yfinance as yf2
                info = yf2.Ticker(f"{sym}.NS").info or {}
                rec["company_name"] = info.get("longName") or info.get("shortName") or sym
                rec["company_code"] = str(info.get("isin") or "")
            except Exception:
                pass
        except Exception as e:
            rec["error"] = str(e)[:200]
        try:   # whatever source filled the row, NSE's official 52-week figures win
            from src.data.nse_quote import apply_official
            apply_official(rec, _official.get(sym.upper()))
        except Exception:
            pass
        if not rec["error"] and rec["current_price"] is None:
            rec["error"] = "no price data"
        with lock:
            results[idx] = rec

    with ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(_fetch_one, enumerate(symbols)))

    final = [r for r in results if r is not None]
    db.save_scan_session(user_phone, scan_name, final, scan_type=scan_type)
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[Darvas] Saved {ok}/{len(final)} symbols OK")


def _prefer_nse_row(fresh, old):
    """Which REIT row to save for one symbol.

    A fresh row normally wins. But when NSE is unreachable the scan falls back to Yahoo Finance; such a row
    must not replace an earlier NSE-sourced row of the same (or a later) session -- that would silently
    downgrade good data (a throttled night turned 7 NSE rows into Yahoo rows)."""
    if not fresh:
        return old
    if (old and str(fresh.get("Source", "")).startswith("Yahoo") and str(old.get("Source", "")).startswith("NSE")
            and str(old.get("Current Date"))[:10] >= str(fresh.get("Current Date"))[:10]):
        return old
    return fresh


def _refresh_reit(db, user_phone: str, log) -> None:
    """Refresh REIT & InvIT scan using bhavcopy (52W/prev-week) + equity_history (current price)."""
    from src.data import reit_invit_tracker as rit

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="reit")
    if not sessions:
        log.info("[REIT] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("Symbol") for r in old_results if r.get("Symbol")]
    if not symbols:
        log.info("[REIT] No valid symbols in saved scan — skipping")
        return
    # Always cover every supported REIT/InvIT, plus any extra symbols already in the
    # scan — a scan that shrank earlier (failed fetches) heals itself on the next run.
    symbols = list(dict.fromkeys(symbols + [e["symbol"] for e in rit.SYMBOL_REGISTRY]))

    log.info(f"[REIT] Refreshing {len(symbols)} symbols via NSE quote API / NSE MCP...")
    ref_date = _get_ref_date()
    rows, failed, info = rit.fetch_symbols(symbols, ref_date=ref_date)
    for pause in (20, 45):                        # NSE errors in bursts: ask again for the symbols that failed
        if not failed:
            break
        log.info(f"[REIT] {len(failed)} symbol(s) failed ({failed}) - retrying in {pause}s")
        _time.sleep(pause)
        more, failed, _i = rit.fetch_symbols(failed, ref_date=ref_date)
        rows = rows + more
    if failed:
        log.warning(f"[REIT] Failed to fetch: {failed}")
        for _s in failed:
            log.warning(f"[REIT]   {_s}: {rit.FAIL_REASONS.get(_s, 'unknown')}")
    # A symbol that failed tonight keeps its previous row instead of vanishing —
    # saving only the survivors used to shrink the scan permanently.
    old_by_sym = {r.get("Symbol"): r for r in old_results if r.get("Symbol")}
    got        = {r.get("Symbol"): r for r in rows}
    final, kept = [], 0
    for s in symbols:
        row = _prefer_nse_row(got.get(s), old_by_sym.get(s))
        if row is None:
            continue
        final.append(row)
        kept += row is not got.get(s)             # an earlier row was kept instead of tonight's
    db.save_scan_session(user_phone, scan_name, final, scan_type="reit")
    log.info(f"[REIT] Saved {len(final)}/{len(symbols)} symbols "
             f"({len(rows)} fresh, {kept} kept from previous run) — {info}")


# ── Timestamp helpers ─────────────────────────────────────────────────────────

def refresh_due(now_ist: datetime, last_refresh_iso: str,
                run_hour: int = REFRESH_HOUR, run_minute: int = REFRESH_MINUTE) -> bool:
    """True when today's scheduled refresh (IST) has already passed but no
    refresh has been recorded since then."""
    scheduled = now_ist.replace(hour=run_hour, minute=run_minute, second=0, microsecond=0)
    if now_ist < scheduled:
        return False
    try:
        last = datetime.fromisoformat(last_refresh_iso)
        if last.tzinfo is None:
            last = IST.localize(last)
    except Exception:
        return True
    return last < scheduled


# ── Standalone entry point ────────────────────────────────────────────────────

if __name__ == "__main__":
    run_refresh()
