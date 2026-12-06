#!/usr/bin/env python3
"""
Midnight background refresh for GURU Fundamental Scanner.

Runs at 12:05 AM IST every night to pre-fetch and save fresh data to DB.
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
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pytz

IST             = pytz.timezone("Asia/Kolkata")
_LOGS_DIR       = os.path.join(_ROOT, "logs")
_TS_FILE        = os.path.join(_ROOT, ".last_midnight_refresh")
_MANUAL_TS_FILE = os.path.join(_ROOT, ".last_manual_refresh")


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
    """Most recently completed trading weekday.

    NSE equity_history (bhavcopy) returns wrong or incomplete data when the
    end_date falls on a Saturday or Sunday.  Always pass the last weekday so
    the endpoint returns the correct Friday (or Monday-Thursday) close.

    Saturday refresh  → yesterday = Friday  → return Friday  ✓
    Sunday  refresh   → yesterday = Saturday → walk back → Friday ✓
    Monday  midnight  → yesterday = Sunday   → walk back → Friday ✓
    Tuesday midnight  → yesterday = Monday   → return Monday ✓
    """
    d = date.today() - timedelta(days=1)   # start from yesterday
    while d.weekday() >= 5:                # 5=Sat, 6=Sun — walk back
        d -= timedelta(days=1)
    return d


# ── Generic fetcher helper ────────────────────────────────────────────────────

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
                   if r.get("symbol") and not r.get("error")]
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
    db.save_scan_session(user_phone, scan_name, final, scan_type=scan_type)
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[{label}] Saved {ok}/{len(final)} symbols OK")


# ── Entry point ───────────────────────────────────────────────────────────────

def run_refresh(admin_phone: str = "", screener_user: str = "",
                screener_pass: str = "") -> None:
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

    # ── Phase 3: All NSE / yfinance sections in parallel (max 5 at a time) ──
    _d, _p, _lg = db, phone, log
    nse_tasks = [
        lambda: _refresh_rsi_scan(_d, _p, "rsi_stock", _lg),
        lambda: _refresh_rsi_scan(_d, _p, "rsi_etf",   _lg),
        lambda: _refresh_eff(_d, _p, _lg),
        lambda: _refresh_ll_etf(_d, _p, _lg),
        lambda: _refresh_daily_dukaan(_d, _p, _lg),
        lambda: _refresh_etf_dma(_d, _p, _lg),
        lambda: _refresh_etf_magic_sip(_d, _p, _lg),
        lambda: _refresh_dma(_d, _p, _lg),
        lambda: _refresh_ema(_d, _p, _lg),
        lambda: _refresh_guru_buy(_d, _p, _lg),
        lambda: _refresh_smc(_d, _p, _lg),
        lambda: _refresh_turtle_trading(_d, _p, _lg),
        lambda: _refresh_darvas(_d, _p, _lg),
    ]
    log.info(f"Phase 3: running {len(nse_tasks)} NSE/yfinance sections in parallel...")
    _run_group(nse_tasks, workers=5)

    # Save auto-refresh timestamp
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
                screener_pass=screener_pass)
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
                   if r.get("symbol") and not r.get("error")]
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
                   if r.get("symbol") and not r.get("error")]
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
                   if r.get("symbol") and not r.get("error")]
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


def _refresh_etf_dma(db, user_phone: str, log) -> None:
    from src.scrapers.daily_dukaan_fetcher import DailyDukaanFetcher
    _refresh_simple_fetcher(db, user_phone, "etf_dma",
                             DailyDukaanFetcher().fetch, log, "ETF-DMA", workers=10)


def _refresh_etf_magic_sip(db, user_phone: str, log) -> None:
    from src.scrapers.etf_magic_sip_fetcher import ETFMagicSIPFetcher
    _refresh_simple_fetcher(db, user_phone, "etf_magic_sip",
                             ETFMagicSIPFetcher().fetch, log, "ETF-Magic-SIP", workers=10)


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
                   if r.get("symbol") and not r.get("error")]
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

def _refresh_darvas(db, user_phone: str, log) -> None:
    import math
    import yfinance as yf

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="darvas")
    if not sessions:
        log.info("[Darvas] No saved scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = [r.get("symbol") for r in old_results
                   if r.get("symbol") and not r.get("error")]
    if not symbols:
        log.info("[Darvas] No valid symbols — skipping")
        return

    log.info(f"[Darvas] Refreshing {len(symbols)} symbols...")

    results = [None] * len(symbols)
    lock    = threading.Lock()
    today   = date.today()

    def _fetch_darvas(args):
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
            _t    = yf.Ticker(f"{sym}.NS")
            _hist = _t.history(period="1y", interval="1d", auto_adjust=True)
            if _hist is None or _hist.empty:
                rec["error"] = "No data from NSE/Yahoo Finance"
            else:
                if _hist.index.tz is not None:
                    _hist.index = _hist.index.tz_localize(None)
                _hist = _hist.sort_index()
                if len(_hist) >= 1:
                    rec["ref_date"] = str(_hist.index[-1].date())
                # Price
                _fi = _t.fast_info
                _cp, _pc = None, None
                try:
                    _cp = float(getattr(_fi, "last_price",     None) or 0) or None
                    _pc = float(getattr(_fi, "previous_close", None) or 0) or None
                except Exception:
                    pass
                if not _cp and len(_hist) >= 1:
                    _cp = float(_hist["Close"].iloc[-1])
                if not _pc and len(_hist) >= 2:
                    _pc = float(_hist["Close"].iloc[-2])
                rec["current_price"] = round(_cp, 2) if _cp else None
                rec["prev_close"]    = round(_pc, 2) if _pc else None
                if rec["current_price"] and rec["prev_close"] and rec["prev_close"] > 0:
                    rec["pct_change"] = round(
                        (rec["current_price"] - rec["prev_close"]) / rec["prev_close"] * 100, 2
                    )
                # 52W high/low
                rec["week52_high"]      = round(float(_hist["High"].max()), 2)
                rec["week52_low"]       = round(float(_hist["Low"].min()),  2)
                rec["week52_high_date"] = str(_hist["High"].idxmax().date())
                rec["week52_low_date"]  = str(_hist["Low"].idxmin().date())
                _hd = rec["week52_high_date"] or ""
                _ld = rec["week52_low_date"]  or ""
                if _hd and _ld:
                    rec["zone"] = "🟢 Green" if _ld > _hd else "🔴 Red"
                # Previous week high
                _this_mon = today - timedelta(days=today.weekday())
                _prev_mon = _this_mon - timedelta(weeks=1)
                _prev_sun = _this_mon - timedelta(days=1)
                _pw = _hist[
                    (_hist.index.date >= _prev_mon) & (_hist.index.date <= _prev_sun)
                ]
                if not _pw.empty:
                    _imax_dt = _pw["High"].idxmax()
                    rec["prev_week_high"]         = round(float(_pw.loc[_imax_dt, "High"]), 2)
                    rec["prev_week_high_date"]    = str(_imax_dt.date())
                    rec["prev_week_high_rounded"] = math.ceil(rec["prev_week_high"])
                # Company name + face value
                try:
                    _info = _t.info or {}
                    rec["company_name"] = (
                        _info.get("longName") or _info.get("shortName") or sym
                    )
                    rec["company_code"] = str(_info.get("isin") or "")
                    _fv = _info.get("faceValue")
                    if _fv is not None:
                        rec["face_value"] = round(float(str(_fv).replace(",", "")), 2)
                except Exception:
                    pass
        except Exception as e:
            rec["error"] = str(e)[:200]
        with lock:
            results[idx] = rec

    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(_fetch_darvas, enumerate(symbols)))

    final = [r for r in results if r is not None]
    db.save_scan_session(user_phone, scan_name, final, scan_type="darvas")
    ok = sum(1 for r in final if not r.get("error"))
    log.info(f"[Darvas] Saved {ok}/{len(final)} symbols OK")


# ── Timestamp helpers ─────────────────────────────────────────────────────────

def get_last_refresh_time() -> str:
    """Return human-readable last auto-refresh time, or '' if never run."""
    try:
        if os.path.exists(_TS_FILE):
            with open(_TS_FILE) as f:
                ts = datetime.fromisoformat(f.read().strip())
            return ts.strftime("%d %b %Y, %I:%M %p IST")
    except Exception:
        pass
    return ""


def get_last_manual_refresh_time() -> str:
    """Return human-readable last manual refresh time, or '' if never run."""
    try:
        if os.path.exists(_MANUAL_TS_FILE):
            with open(_MANUAL_TS_FILE) as f:
                ts = datetime.fromisoformat(f.read().strip())
            return ts.strftime("%d %b %Y, %I:%M %p IST")
    except Exception:
        pass
    return ""


# ── Standalone entry point ────────────────────────────────────────────────────

if __name__ == "__main__":
    run_refresh()
