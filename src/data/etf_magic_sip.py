"""Input parsing and ranking helpers for the ETF Magic SIP strategy."""

import io
import math
import re
from typing import Any

import pandas as pd


_NUMBER_HEADERS = {"number", "no", "sno", "srno", "serialno", "slno"}
_SYMBOL_HEADERS = {"symbol", "ticker", "nse", "nsesymbol", "etfsymbol", "scrip"}
_COMPANY_CODE_HEADERS = {
    "companycode",
    "companycodeisin",
    "code",
    "isin",
    "isincode",
    "securitycode",
    "companyid",
}


def _header_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).strip().lower())


def _clean_symbol(value: Any) -> str:
    symbol = str(value or "").strip().upper()
    symbol = re.sub(r"\.(NS|BO|NSE|BSE)$", "", symbol)
    return re.sub(r"[^A-Z0-9&-]", "", symbol)


def parse_etf_magic_sip_upload(uploaded_file: Any) -> list[dict[str, Any]]:
    """Parse CSV, Excel, or text input while retaining number and company code."""
    name = str(getattr(uploaded_file, "name", "")).lower()
    raw = uploaded_file.getvalue() if hasattr(uploaded_file, "getvalue") else uploaded_file.read()

    try:
        if name.endswith((".xlsx", ".xls")):
            frame = pd.read_excel(io.BytesIO(raw), dtype=str).fillna("")
        elif name.endswith(".csv"):
            frame = pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)
        elif name.endswith(".txt"):
            text = raw.decode("utf-8", errors="ignore")
            frame = pd.DataFrame({"symbol": text.splitlines()})
        else:
            raise ValueError("Upload an Excel, CSV, or TXT file.")
    except (ValueError, ImportError) as exc:
        raise ValueError(f"Could not read the uploaded file: {exc}") from exc
    except Exception as exc:
        raise ValueError(f"Could not read the uploaded file: {exc}") from exc

    if frame.empty or not len(frame.columns):
        raise ValueError("The uploaded file has no rows to scan.")

    symbol_column = next(
        (column for column in frame.columns if _header_key(column) in _SYMBOL_HEADERS),
        None,
    )
    number_column = next(
        (column for column in frame.columns if _header_key(column) in _NUMBER_HEADERS),
        None,
    )
    company_code_column = next(
        (
            column
            for column in frame.columns
            if _header_key(column) in _COMPANY_CODE_HEADERS
        ),
        None,
    )

    if symbol_column is None:
        excluded = _NUMBER_HEADERS | _COMPANY_CODE_HEADERS
        symbol_column = next(
            (column for column in frame.columns if _header_key(column) not in excluded),
            None,
        )
    if symbol_column is None:
        raise ValueError("Could not find an ETF symbol column.")

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row_number, (_, row) in enumerate(frame.iterrows(), start=1):
        symbol = _clean_symbol(row.get(symbol_column, ""))
        if len(symbol) < 2 or len(symbol) > 20 or symbol in seen:
            continue
        seen.add(symbol)

        number = str(row.get(number_column, "")).strip() if number_column else ""
        company_code = (
            str(row.get(company_code_column, "")).strip()
            if company_code_column
            else ""
        )
        rows.append({
            "number": number or row_number,
            "symbol": symbol,
            "company_code": company_code,
            "monthly_investment": 0.0,
        })

    if not rows:
        raise ValueError("No valid ETF symbols were found in the uploaded file.")
    return rows


def make_etf_magic_sip_rows(symbols: list[str]) -> list[dict[str, Any]]:
    """Build the same input shape for manually entered symbols."""
    return [
        {
            "number": index,
            "symbol": symbol,
            "company_code": "",
            "monthly_investment": 0.0,
        }
        for index, symbol in enumerate(symbols, start=1)
    ]


def calculate_srtv(current_price: Any, dma124: Any) -> float | None:
    """Return rounded current-price-to-124-DMA ratio, if both prices are usable."""
    try:
        current = float(current_price)
        average = float(dma124)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(current) or not math.isfinite(average):
        return None
    if current <= 0 or average <= 0:
        return None
    return round(current / average, 2)


def calculate_dma124(closes: Any) -> float | None:
    """Return the mean of the latest 124 valid closing prices."""
    values = pd.to_numeric(pd.Series(closes), errors="coerce").dropna()
    if len(values) < 124:
        return None
    return round(float(values.tail(124).mean()), 2)


def sort_etf_magic_sip_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort ascending by SRTV and place rows without a ratio at the end."""
    return sorted(
        rows,
        key=lambda row: (
            row.get("srtv") is None,
            row.get("srtv") if row.get("srtv") is not None else 0,
        ),
    )


def srtv_text_style(value: Any) -> str:
    """Return the requested text color for an SRTV value."""
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return ""
    if ratio < 1:
        return "color: #15803d; font-weight: 700"
    if ratio > 1.20:
        return "color: #dc2626; font-weight: 700"
    return ""


def build_result_rows(symbols: list[str], source_rows: dict[str, dict[str, Any]], histories: dict[str, dict[str, Any]],
                      quotes: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The ETF magic SIP table's rows - ONE implementation for the page and the nightly refresh.

    source_rows[symbol]  what the user gave (number, company_code, monthly_investment)
    histories[symbol]    ETFMagicSIPFetcher.fetch() output (dma124, history_close, ...)
    quotes[symbol]       NSE price record {"price", "prev_close", "time"} or {} (the history close is used then)
    """
    results: list[dict[str, Any]] = []
    for symbol in symbols:
        source_row = source_rows.get(symbol) or {}
        history_row = histories.get(symbol) or {}
        quote = quotes.get(symbol) or {}

        def _price(value: Any) -> float | None:
            try:
                x = float(value)
            except (TypeError, ValueError):
                return None
            return round(x, 2) if math.isfinite(x) and x > 0 else None
        nse_price = _price(quote.get("price"))
        current_price = _price(nse_price or history_row.get("history_close"))
        prev_close = _price(quote.get("prev_close") or history_row.get("history_prev_close"))
        errors = []
        if history_row.get("error"):
            errors.append(history_row["error"])
        if current_price is None:
            errors.append("No current NSE price or historical close is available.")
        pct_change = (round((current_price - prev_close) / prev_close * 100, 2)
                      if current_price is not None and prev_close is not None else None)
        results.append({
            "number": source_row.get("number") or len(results) + 1,
            "symbol": symbol,
            "company_code": (str(source_row.get("company_code") or "").strip() or history_row.get("company_code", "")),
            "current_price": current_price,
            "prev_close": prev_close,
            "pct_prev_close_change": pct_change,
            "dma124": history_row.get("dma124"),
            "srtv": calculate_srtv(current_price, history_row.get("dma124")),
            "monthly_investment": float(source_row.get("monthly_investment") or 0),
            "ref_date": history_row.get("ref_date", ""),
            "history_source": history_row.get("history_source", ""),
            "price_source": "NSE quote" if nse_price is not None else history_row.get("history_source", "Unavailable"),
            "nse_live_time": quote.get("time", ""),
            "error": "; ".join(errors) or None,
        })
    return sort_etf_magic_sip_rows(results)
