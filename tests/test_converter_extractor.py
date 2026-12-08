"""
tests/test_converter_extractor.py — Focused Unit Tests for `pipeline/converter_extractor.py`
============================================================================================
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import docx
try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.converter_extractor import (
    extract_docx_text,
    extract_pdf_text,
    extract_txt_file,
    html_to_plain_text,
)
from pipeline.utils import ensure_workspace_Skeleton, use_workspace_root


class ConverterExtractorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._ws_ctx = use_workspace_root(self.root)
        self.paths = self._ws_ctx.__enter__()
        ensure_workspace_Skeleton()

    def tearDown(self) -> None:
        self._ws_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_extract_txt_file_cp1252_utf16_bom_and_utf8_bom(self) -> None:
        # Even-length cp1252 text with smart quotes previously decoded as UTF-16 CJK mojibake
        cp1252_text = "\u201cApex Bank grows 12%.\u201d"
        raw_cp1252 = cp1252_text.encode("cp1252")
        self.assertEqual(len(raw_cp1252) % 2, 0)
        p_cp = self.root / "cp1252.txt"
        p_cp.write_bytes(raw_cp1252)
        self.assertEqual(extract_txt_file(p_cp), cp1252_text)

        p_u16 = self.root / "u16.txt"
        p_u16.write_bytes(b"\xff\xfe" + "Dhaka Port upgrade".encode("utf-16-le"))
        self.assertEqual(extract_txt_file(p_u16), "Dhaka Port upgrade")

        p_u8 = self.root / "u8.txt"
        p_u8.write_bytes("Metro Rail phase 2".encode("utf-8-sig"))
        self.assertEqual(extract_txt_file(p_u8), "Metro Rail phase 2")

    def test_extract_pdf_text_preserves_multi_column_reading_order(self) -> None:
        pdf_path = self.root / "two_col.pdf"
        pdf = pymupdf.open()
        page = pdf.new_page()
        page.insert_textbox(
            pymupdf.Rect(40, 60, 260, 300),
            "LEFT ONE\nLEFT TWO\nLEFT THREE",
            fontsize=11,
        )
        page.insert_textbox(
            pymupdf.Rect(310, 60, 540, 300),
            "RIGHT ONE\nRIGHT TWO\nRIGHT THREE",
            fontsize=11,
        )
        pdf.save(str(pdf_path))
        pdf.close()

        extracted = extract_pdf_text(pdf_path)
        self.assertLess(extracted.index("LEFT THREE"), extracted.index("RIGHT ONE"))

    def test_extract_docx_text_includes_letterhead_header_tables(self) -> None:
        docx_path = self.root / "letterhead_table.docx"
        doc = docx.Document()
        tbl = doc.sections[0].header.add_table(rows=1, cols=2, width=docx.shared.Inches(6))
        tbl.cell(0, 0).text = "Bangladesh Power Board"
        tbl.cell(0, 1).text = "Ref: BPB-2026-09"
        doc.add_paragraph("Body paragraph describing the new grid substation.")
        doc.save(str(docx_path))

        extracted = extract_docx_text(docx_path)
        self.assertIn("[Letterhead / Header]", extracted)
        self.assertIn("Bangladesh Power Board | Ref: BPB-2026-09", extracted)

    def test_html_to_plain_text_separates_table_cells_and_closes_parser(self) -> None:
        html = (
            "<html><body><p>Summary:</p>"
            "<table><tr><th>Metric</th><th>Value</th></tr>"
            "<tr><td>Profit</td><td>Tk500 crore</td></tr></table>"
            "<p>End &amp;reg"
        )
        plain = html_to_plain_text(html)
        self.assertIn("Metric | Value", plain)
        self.assertIn("Profit | Tk500 crore", plain)
        self.assertIn("End &reg", plain)


if __name__ == "__main__":
    unittest.main()
