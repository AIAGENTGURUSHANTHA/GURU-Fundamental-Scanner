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
