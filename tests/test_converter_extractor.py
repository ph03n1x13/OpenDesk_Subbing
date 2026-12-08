"""
tests/test_converter_extractor.py — Focused Unit Tests for `pipeline/converter_extractor.py`
============================================================================================
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import docx
from docx.enum.style import WD_STYLE_TYPE
try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.converter_extractor import (
    convert_legacy_to_docx,
    extract_and_select_primary,
    extract_docx_text,
    extract_pdf_text,
    extract_txt_file,
    html_to_plain_text,
)
from pipeline.utils import ensure_workspace_Skeleton, use_workspace_root
from tests.harness import make_pdf_bytes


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

    def test_ascii_heavy_bijoy_font_docx_is_quarantined_and_english_pdf_selected(self) -> None:
        bijoy_docx = self.root / "bijoy_ascii.docx"
        doc = docx.Document()
        p = doc.add_paragraph()
        run = p.add_run(
            "Avwg evsjv‡`k ব্যাংক খাতে নতুন প্রকল্প ও বিনিয়োগের ঘোষণা নিয়ে আজ সংবাদ সম্মেলনে বক্তব্য রাখছি।"
        )
        # Replace Bengali part with purely ASCII-heavy Bijoy string (> 92% ASCII)
        run.text = (
            "Avwg evsjv‡`k ব্যাংক".replace("ব্যাংক", "RbMY AvR নতুন".replace("নতুন", "bZzb"))
            + " "
            + " ".join(["Avwg evsjv‡`k bZzb cÖKí"] * 6)
        )
        # Ensure pure ASCII Bijoy payload (100% ASCII chars, passes char ratio without font check)
        run.text = " ".join(["Avwg evsjv`k bZzb cÖKí"] * 6).replace("Ö", "O").replace("í", "i")
        run.font.name = "SutonnyMJ"
        doc.save(str(bijoy_docx))

        en_pdf = self.root / "valid_en.pdf"
        en_pdf.write_bytes(
            make_pdf_bytes(
                "Prime Bank PLC launched a regional credit guarantee programme in Dhaka on "
                "12 May 2026 to finance 300 export-oriented small enterprises across seven districts."
            )
        )

        outcome = extract_and_select_primary([bijoy_docx, en_pdf])
        self.assertIsNotNone(outcome.selected)
        assert outcome.selected is not None
        self.assertEqual(outcome.selected.original_name, "valid_en.pdf")
        self.assertTrue(any("SutonnyMJ" in reason for _, reason in outcome.rejected_reasons))

    def test_unused_bijoy_style_and_unicode_bangla_not_falsely_quarantined(self) -> None:
        unused_style_docx = self.root / "unused_style.docx"
        doc = docx.Document()
        st = doc.styles.add_style("LegacyUnused", WD_STYLE_TYPE.CHARACTER)
        st.font.name = "SutonnyMJ"
        p = doc.add_paragraph()
        r = p.add_run(
            "National Agricultural Bank announced a Tk 400 crore green credit line in Dhaka today "
            "for cold storage facilities."
        )
        r.font.name = "Calibri"
        doc.save(str(unused_style_docx))

        bn_utf8_docx = self.root / "utf8_bn.docx"
        bn_doc = docx.Document()
        bp = bn_doc.add_paragraph()
        br = bp.add_run(
            "বাংলাদেশ ব্যাংক আজ ঢাকায় রপ্তানি খাতে ৪০০ কোটি টাকার নতুন সবুজ অর্থায়ন কর্মসূচি ঘোষণা করেছে।"
        )
        br.font.name = "SutonnyMJ"
        bn_doc.save(str(bn_utf8_docx))

        out_en = extract_and_select_primary([unused_style_docx])
        self.assertIsNotNone(out_en.selected)
        self.assertEqual(out_en.selected.original_name, "unused_style.docx")

        out_bn = extract_and_select_primary([bn_utf8_docx])
        self.assertIsNotNone(out_bn.selected)
        self.assertEqual(out_bn.selected.language, "bn")

    def test_bijoy_pdf_font_quarantined_even_with_ascii_text(self) -> None:
        pdf_path = self.root / "bijoy_pdf.pdf"
        pdf_path.write_bytes(
            make_pdf_bytes(
                "Avwg evsjv`k bZzb cÖKí ঘোষণা".replace("ঘোষণা", "cÖKí")
                + " "
                + " ".join(["Avwg evsjv`k bZzb cÖKí"] * 6).replace("Ö", "O").replace("í", "i")
            )
        )
        fake_page = type(
            "_FakePage",
            (),
            {
                "get_text": lambda self, *a, **kw: " ".join(["Avwg evsjv`k bZzb cOKi"] * 6),
                "get_fonts": lambda self, full=True: [(1, "ttf", "TrueType", "ABCDEE+SutonnyMJ", "F1", "WinAnsi")],
            },
        )()

        class _FakePDF:
            needs_pass = False

            def __enter__(self) -> _FakePDF:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def __iter__(self):
                return iter([fake_page])

        with patch("pipeline.converter_extractor.pymupdf.open", return_value=_FakePDF()):
            outcome = extract_and_select_primary([pdf_path])
        self.assertIsNone(outcome.selected)
        self.assertTrue(any("SutonnyMJ" in r for _, r in outcome.rejected_reasons))

    def test_convert_legacy_to_docx_isolates_dirs_and_reports_stderr_and_timeout(self) -> None:
        legacy_doc = self.root / "sample.doc"
        legacy_doc.write_bytes(b"dummy legacy doc")
        seen_cmds: list[list[str]] = []

        def _fake_fail(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="broken filter")

        with (
            patch("pipeline.converter_extractor.find_libreoffice", return_value="/usr/bin/soffice"),
            patch("pipeline.converter_extractor.subprocess.run", side_effect=_fake_fail),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                convert_legacy_to_docx(legacy_doc)

        self.assertIn("exit 1", str(ctx.exception))
        self.assertIn("broken filter", str(ctx.exception))
        cmd = seen_cmds[0]
        user_inst = next(c for c in cmd if c.startswith("-env:UserInstallation="))
        out_arg = cmd[cmd.index("--outdir") + 1]
        self.assertTrue(user_inst.endswith("/profile"))
        self.assertTrue(out_arg.endswith("/out"))

        with (
            patch("pipeline.converter_extractor.find_libreoffice", return_value="/usr/bin/soffice"),
            patch(
                "pipeline.converter_extractor.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="soffice", timeout=120),
            ),
        ):
            with self.assertRaises(RuntimeError) as ctx2:
                convert_legacy_to_docx(legacy_doc)
        self.assertIn("timed out", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
