#!/usr/bin/env python3
"""
Midnight background refresh for GURU Fundamental Scanner.

Runs at 12:05 AM IST every night to pre-fetch and save fresh data to DB.
When users open the app next morning, _auto_restore_scan() loads the fresh data
directly — no manual scan needed.

Can also be run standalone:
    venv/bin/python scripts/midnight_refresh.py

Sections refreshed:
  1. LTHA       — Screener.in fundamental data for all symbols in last saved scan
  2. LTHA Top20 — NSE live prices, 52W High/Low, RSI-14 for top 20 LTHA stocks
  3. RSI Stocks — Daily/Weekly/Monthly RSI for all symbols in last saved RSI scan
"""

import sys
import os
import json
import logging
import threading
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

# Allow running as a standalone script from anywhere
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pytz

IST = pytz.timezone("Asia/Kolkata")
_LOGS_DIR       = os.path.join(_ROOT, "logs")
_TS_FILE        = os.path.join(_ROOT, ".last_midnight_refresh")
_MANUAL_TS_FILE = os.path.join(_ROOT, ".last_manual_refresh")


# ── Logging ──────────────────────────────────────────────────────────────────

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


# ── Entry point ───────────────────────────────────────────────────────────────

def run_refresh(admin_phone: str = "", screener_user: str = "", screener_pass: str = "") -> None:
    """Run the full midnight refresh. Called by the scheduler or directly."""
    from config import config
    config.bootstrap()
    from src.database.db_manager import db

    log = _get_logger()
    log.info("=" * 60)
    log.info(f"Midnight refresh started — {datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}")

    phone = admin_phone or config.ADMIN_PHONE or os.getenv("ADMIN_PHONE", "")
    if not phone:
        log.error("ADMIN_PHONE not set — cannot determine which user's scans to refresh. Aborting.")
        return

    s_user = screener_user or os.getenv("SCREENER_USERNAME", "")
    s_pass = screener_pass or os.getenv("SCREENER_PASSWORD", "")

    # 1. LTHA — Screener.in fundamental data
    ltha_data = _refresh_ltha(db, phone, s_user, s_pass, log)

    # 2. LTHA Top 20 — NSE + yfinance + RSI
    if ltha_data:
        _refresh_ltha_top20(db, phone, ltha_data, log)

    # 3. RSI Screener stocks
    _refresh_rsi_stocks(db, phone, log)

    # Save timestamp
    try:
        with open(_TS_FILE, "w") as f:
            f.write(datetime.now(IST).isoformat())
    except Exception:
        pass

    log.info("Midnight refresh completed.")
    log.info("=" * 60)


# ── LTHA — Screener.in fundamental data ──────────────────────────────────────

def _refresh_ltha(db, user_phone: str, screener_user: str, screener_pass: str, log) -> list:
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
            "ref_date": str(date.today()), "error": None,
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
    sorted_ = sorted(valid, key=lambda x: (x.get("ltvi") is None, x.get("ltvi") or float("inf")))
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

    # 1. NSE GetQuoteApi
    try:
        sess = _get_nse_session()

        def _fetch_nse(sym: str) -> None:
            last_err = None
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
                    else:
                        last_err = f"HTTP {r.status_code}"
                except Exception as e:
                    last_err = str(e)[:80]

        with ThreadPoolExecutor(max_workers=20) as ex:
            list(ex.map(_fetch_nse, syms))
    except Exception as e:
        log.warning(f"[Top20] NSE fetch error: {e}")

    # 2. yfinance fallback for 52W + prev_close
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

    # 3. RSI-14 for all 20 symbols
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

    # 4. Screener fallback for current_price & pct_change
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

    # 5. Build rows and save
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


# ── RSI Screener stocks ───────────────────────────────────────────────────────

def _refresh_rsi_stocks(db, user_phone: str, log) -> None:
    from src.scrapers.rsi_fetcher import RSIFetcher

    sessions = db.get_scan_sessions(user_phone, limit=1, scan_type="rsi_stock")
    if not sessions:
        log.info("[RSI] No saved RSI stock scan — skipping")
        return

    scan_name   = sessions[0]["scan_name"]
    old_results = json.loads(sessions[0]["results_json"])
    symbols     = list({r.get("symbol") for r in old_results if r.get("symbol")})
    if not symbols:
        log.info("[RSI] No symbols in saved RSI scan")
        return

    log.info(f"[RSI] Refreshing RSI for {len(symbols)} symbols...")

    fetcher = RSIFetcher()
    results: dict = {}
    lock    = threading.Lock()

    def _fetch_one(sym: str) -> None:
        try:
            r = fetcher.fetch(sym, date.today())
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
        elif hasattr(r, "__dict__"):
            dicts.append(vars(r))
        else:
            dicts.append({"symbol": sym, "error": "unknown format"})

    db.save_scan_session(user_phone, scan_name, dicts, scan_type="rsi_stock")
    ok = sum(1 for d in dicts if not d.get("error"))
    log.info(f"[RSI] Saved {ok}/{len(dicts)} symbols OK")


# ── Last refresh timestamp helpers ───────────────────────────────────────────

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


def run_manual_refresh(admin_phone: str = "", screener_user: str = "", screener_pass: str = "") -> None:
    """Same as run_refresh but writes a separate manual refresh timestamp."""
    run_refresh(admin_phone=admin_phone, screener_user=screener_user, screener_pass=screener_pass)
    try:
        with open(_MANUAL_TS_FILE, "w") as f:
            f.write(datetime.now(IST).isoformat())
    except Exception:
        pass


# ── Standalone entry point ────────────────────────────────────────────────────

if __name__ == "__main__":
    run_refresh()
