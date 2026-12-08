"""tests/test_extractor.py — Unit tests for document extraction, Bijoy detection & English priority."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pipeline.extractor import (
    extract_and_select_primary,
    extract_docx_text,
    extract_pdf_text,
    extract_txt_file,
    find_libreoffice,
)
from tests.harness import make_docx_bytes, make_pdf_bytes


class ExtractorTests(unittest.TestCase):
    def test_docx_preserves_paragraph_and_table_order(self) -> None:
        raw = make_docx_bytes(
            paragraphs=[
                "Apex Bank announced Tk5,000 crore solar financing for industrial parks across Bangladesh today.",
            ],
            tables=[[["Sector", "Allocation"], ["Solar", "Tk3,000 crore"], ["Wind", "Tk2,000 crore"]]],
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "release.docx"
            p.write_bytes(raw)
            text = extract_docx_text(p)
            self.assertIn("Apex Bank announced", text)
            self.assertIn("Solar | Tk3,000 crore", text)

    def test_english_first_priority_over_bengali_attachment(self) -> None:
        en_raw = make_docx_bytes(
            [
                "DHAKA: Prime Bank signed a Tk1,200 crore green energy agreement with SolarGrid Ltd at a Dhaka hotel on Wednesday to finance rooftop solar plants."
            ]
        )
        bn_raw = make_docx_bytes(
            [
                "ঢাকা: প্রাইম ব্যাংক ও সোলারগ্রিড লিমিটেড আজ ঢাকায় ১২০০ কোটি টাকার নবায়নযোগ্য জ্বালানি চুক্তি স্বাক্ষর করেছে বলে এক সংবাদ বিজ্ঞপ্তিতে জানানো হয়েছে।"
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            p_bn = Path(tmp) / "01_Bangla.docx"
            p_en = Path(tmp) / "02_English.docx"
            p_bn.write_bytes(bn_raw)
            p_en.write_bytes(en_raw)

            outcome = extract_and_select_primary([p_bn, p_en], prioritise_english=True)
            self.assertIsNotNone(outcome.selected)
            assert outcome.selected is not None
            self.assertEqual(outcome.selected.language, "en")
            self.assertEqual(outcome.selected.original_name, "02_English.docx")

    def test_scanned_pdf_and_bijoy_garbled_text_are_rejected(self) -> None:
        scanned_pdf = make_pdf_bytes([""])
        bijoy_docx = make_docx_bytes(
            ["†`‡ki A_©‰bwZK Dbœq‡b †K›`ªxq e¨vsK bZzb cÖKí Pvjy K‡i‡Q Ges e¨emvqxiv †mB cÖK‡í †hvM w`‡q‡Qb|"]
        )
        with tempfile.TemporaryDirectory() as tmp:
            p_pdf = Path(tmp) / "scan.pdf"
            p_bj = Path(tmp) / "legacy.docx"
            p_pdf.write_bytes(scanned_pdf)
            p_bj.write_bytes(bijoy_docx)

            out_pdf = extract_and_select_primary([p_pdf])
            self.assertIsNone(out_pdf.selected)
            self.assertTrue(out_pdf.rejected_reasons)

            out_bj = extract_and_select_primary([p_bj])
            self.assertIsNone(out_bj.selected)
            self.assertTrue(out_bj.rejected_reasons)

    def test_cp1252_txt_decoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "win.txt"
            p.write_bytes(b"DHAKA \x97 Apex Bank\x92s Tk500 crore programme launched today.")
            text = extract_txt_file(p)
            self.assertIn("Apex Bank", text)
            self.assertIn("Tk500 crore", text)

    def test_rtf_conversion_when_libreoffice_available(self) -> None:
        if not find_libreoffice():
            self.skipTest("LibreOffice (soffice) not installed")
        rtf = (
            r"{\rtf1\ansi\deff0 "
            r"DHAKA: Chattogram Port Authority inaugurated an automated Tk750 crore container scanner terminal on Tuesday to speed up export clearance across Bangladesh.}"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "release.rtf"
            p.write_text(rtf, encoding="ascii")
            outcome = extract_and_select_primary([p])
            self.assertIsNotNone(outcome.selected)
            assert outcome.selected is not None
            self.assertIn("Chattogram Port Authority", outcome.selected.extracted_text)


if __name__ == "__main__":
    unittest.main()
