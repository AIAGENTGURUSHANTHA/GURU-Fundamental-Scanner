import io
import re
from typing import Dict, List, Optional

import pandas as pd


class FileParser:
    """Parse uploaded files (CSV / Excel / TXT) into a list of NSE stock symbols."""

    SYMBOL_COL_NAMES = {"symbol", "ticker", "stock", "scrip", "code", "nse", "bse", "script"}
    SERIES_COL_NAMES = {"series", "type", "nse_series", "nse series"}
    VALID_SERIES     = {"RR", "IV", "IL", "EQ", "BE", "SM", "MF"}

    # ── Public ────────────────────────────────────────────────────────────────

    def parse_file(self, uploaded_file) -> List[str]:
        """Accept a Streamlit UploadedFile object. Return clean symbol list."""
        return list(self.parse_file_with_series(uploaded_file).keys())

    def parse_file_with_series(self, uploaded_file) -> Dict[str, Optional[str]]:
        """Return {symbol: series | None}. Reads 'Series' column when present."""
        name = uploaded_file.name.lower()
        raw  = uploaded_file.read()

        try:
            if name.endswith(".csv"):
                df = pd.read_csv(io.BytesIO(raw), dtype=str)
            elif name.endswith((".xlsx", ".xls")):
                df = pd.read_excel(io.BytesIO(raw), dtype=str)
            else:
                # TXT — no series column possible
                syms = self._parse_txt(raw.decode("utf-8", errors="ignore"))
                return {s: None for s in syms}
            return self._extract_sym_series(df)
        except Exception:
            return {}

    def parse_text_input(self, text: str) -> List[str]:
        """Split raw text (newlines / commas / spaces) into symbols."""
        parts = re.split(r"[,\n\r\t ]+", text)
        return [s for s in (self._clean_one(p) for p in parts) if s]

    # ── Core extractor ────────────────────────────────────────────────────────

    def _extract_sym_series(self, df: pd.DataFrame) -> Dict[str, Optional[str]]:
        """Extract symbol → series mapping from a DataFrame."""
        df.columns = [str(c).strip() for c in df.columns]
        col_lower  = {c.lower(): c for c in df.columns}

        # Find symbol column
        sym_col = None
        for name in self.SYMBOL_COL_NAMES:
            if name in col_lower:
                sym_col = col_lower[name]
                break
        if sym_col is None and len(df.columns) > 0:
            sym_col = df.columns[0]
        if sym_col is None:
            return {}

        # Find optional series column
        ser_col = None
        for name in self.SERIES_COL_NAMES:
            if name in col_lower:
                ser_col = col_lower[name]
                break

        result: Dict[str, Optional[str]] = {}
        for _, row in df.iterrows():
            sym = self._clean_one(str(row[sym_col]))
            if not sym or sym in result:
                continue
            ser = None
            if ser_col:
                raw_ser = str(row.get(ser_col, "")).strip().upper()
                if raw_ser in self.VALID_SERIES:
                    ser = raw_ser
            result[sym] = ser
        return result

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _parse_txt(self, text: str) -> List[str]:
        return [s for s in (self._clean_one(line) for line in text.splitlines()) if s]

    def _clean_one(self, s: str) -> str:
        raw = str(s).strip().lower()
        if not raw or raw in ("nan", "none", "null", "n/a", "#n/a", "na", "-"):
            return ""
        s = raw.upper()
        s = re.sub(r"^(NSE|BSE|NS)\s*:\s*", "", s)               # 'NSE:NIFTYBEES' (Google Finance / the user's sheet)
        s = re.sub(r"\.(NS|BO|NSE|BSE)$", "", s)
        s = re.sub(r"[^A-Z0-9\-&]", "", s)
        return s if 2 <= len(s) <= 20 else ""
