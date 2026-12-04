import io
import unittest

import pandas as pd

from src.data.etf_magic_sip import (
    calculate_dma124,
    calculate_srtv,
    parse_etf_magic_sip_upload,
    sort_etf_magic_sip_rows,
    srtv_text_style,
)


class UploadedFile:
    name = "etfs.csv"

    def __init__(self, content: bytes):
        self._content = content

    def getvalue(self) -> bytes:
        return self._content


class ETFMagicSIPTests(unittest.TestCase):
    def test_parser_keeps_number_and_company_code(self):
        upload = UploadedFile(
            b"Number,Symbol,Company Code\n1,NIFTYBEES,INF204KB14I2\n2,BANKBEES,INF0\n"
        )

        rows = parse_etf_magic_sip_upload(upload)

        self.assertEqual(rows[0]["number"], "1")
        self.assertEqual(rows[0]["symbol"], "NIFTYBEES")
        self.assertEqual(rows[0]["company_code"], "INF204KB14I2")

    def test_excel_upload_keeps_input_number_and_company_code(self):
        output = io.BytesIO()
        pd.DataFrame({
            "Sr. No": [7],
            "Symbol": ["NIFTYBEES.NS"],
            "Company Code": ["INF204KB14I2"],
        }).to_excel(output, index=False)
        upload = UploadedFile(output.getvalue())
        upload.name = "etfs.xlsx"

        rows = parse_etf_magic_sip_upload(upload)

        self.assertEqual(rows, [{
            "number": "7",
            "symbol": "NIFTYBEES",
            "company_code": "INF204KB14I2",
            "monthly_investment": 0.0,
        }])

    def test_srtv_is_rounded_and_rows_sort_with_missing_values_last(self):
        self.assertEqual(calculate_srtv(99.9, 100), 1.0)
        self.assertIsNone(calculate_srtv(100, 0))

        rows = sort_etf_magic_sip_rows([
            {"symbol": "B", "srtv": None},
            {"symbol": "C", "srtv": 0.95},
            {"symbol": "A", "srtv": 1.2},
        ])

        self.assertEqual([row["symbol"] for row in rows], ["C", "A", "B"])

    def test_dma_uses_only_the_latest_124_closes(self):
        self.assertEqual(calculate_dma124(range(1, 126)), 63.5)
        self.assertIsNone(calculate_dma124(range(1, 124)))

    def test_srtv_colors_use_strict_thresholds(self):
        self.assertIn("#15803d", srtv_text_style(0.99))
        self.assertEqual(srtv_text_style(1.0), "")
        self.assertEqual(srtv_text_style(1.2), "")
        self.assertIn("#dc2626", srtv_text_style(1.21))


if __name__ == "__main__":
    unittest.main()
