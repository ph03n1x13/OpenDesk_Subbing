"""
tests/test_export_docx.py — Focused Unit Tests for `pipeline/export_docx.py`
==============================================================================
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import docx
from docx.oxml.ns import qn

from pipeline.export_docx import (
    build_newsroom_docx,
    format_clean_cms_text,
    parse_edited_txt,
    write_story_outputs,
)


class ExportDocxTests(unittest.TestCase):
    def test_parse_edited_txt_with_subhead_stats_and_wrapped_flags(self) -> None:
        raw = (
            "# Central bank trims policy rate by 50 basis points\n"
            "First easing move since 2024 targets SME liquidity\n\n"
            "DHAKA — Bangladesh Bank lowered its benchmark repo rate to 9.5 per cent on "
            "Wednesday, citing moderating food inflation.\n\n"
            "Commercial lenders welcomed the decision.\n\n"
            "<statistics>\n"
            "- Policy repo rate: 9.5 per cent, down 50 bps (Source: Bangladesh Bank)\n"
            "- SME credit target: Tk12,000 crore\n"
            "  for FY2026-27\n"
            "</statistics>\n\n"
            "---\n"
            "TO CHECK / MISSING DATA & FLAGS:\n"
            "- Verify spelling: Md Shafiqul Islam (মোঃ শফিকুল ইসলাম),\n"
            "  Executive Director\n"
        )
        story = parse_edited_txt(raw)
        self.assertEqual(story.headline, "Central bank trims policy rate by 50 basis points")
        self.assertEqual(story.subhead, "First easing move since 2024 targets SME liquidity")
        self.assertEqual(len(story.paragraphs), 2)
        self.assertEqual(len(story.statistics), 2)
        self.assertIn("for FY2026-27", story.statistics[1])
        self.assertEqual(len(story.flags), 1)
        self.assertIn("মোঃ শফিকুল ইসলাম", story.flags[0])

        clean_txt = format_clean_cms_text(story)
        self.assertIn("Central bank trims policy rate", clean_txt)
        self.assertNotIn("KEY STATISTICS", clean_txt)
        self.assertNotIn("<statistics>", clean_txt)
        self.assertNotIn("TO CHECK", clean_txt)

    def test_build_newsroom_docx_orders_caution_first_and_sets_dual_script_fonts(self) -> None:
        raw = (
            "Port authority upgrades cargo scanner\n\n"
            "CHATTOGRAM — Chattogram Port Authority installed two container scanners on "
            "Tuesday, said a press release.\n\n"
            "---\n"
            "TO CHECK / MISSING DATA & FLAGS:\n"
            "- Verify name: Kamrul Hasan (কামরুল হাসান)\n"
        )
        story = parse_edited_txt(raw)
        caution = [
            {
                "related_filename": "Partner_PR.docx",
                "sender": "desk@newsroom.org",
                "needs_check_rel_path": "workspace/needs_check/2026-12-08/RELATED_TO_001_Partner",
            }
        ]
        doc = build_newsroom_docx(story, caution_notes=caution, clean=False)

        # First block element in document body must be the CAUTION table (before headline paragraph)
        body_children = [el.tag.split("}")[-1] for el in doc.element.body if el.tag.endswith(("p", "tbl"))]
        self.assertEqual(body_children[0], "tbl")
        self.assertIn("CAUTION", doc.tables[0].cell(0, 0).text)
        self.assertIn("Partner_PR.docx", doc.tables[0].cell(0, 0).text)

        # Verify Bengali script run uses `Nirmala UI` in the bottom TO CHECK table
        flags_cell = doc.tables[-1].cell(0, 0)
        bn_fonts = [
            run._r.find(qn("w:rPr")).find(qn("w:rFonts")).get(qn("w:ascii"))
            for para in flags_cell.paragraphs
            for run in para.runs
            if "কামরুল" in run.text
        ]
        self.assertEqual(bn_fonts, ["Nirmala UI"])

    def test_write_story_outputs_writes_docx_and_clean_txt(self) -> None:
        raw = (
            "Textile exporters report 11 per cent order growth\n\n"
            "DHAKA — Knitwear exporters recorded 11 per cent order growth in November, "
            "said a press release.\n\n"
            "---\n"
            "TO CHECK / MISSING DATA & FLAGS:\n"
            "- None: all facts consistent.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx_path = root / "story.docx"
            clean_path = root / "story_clean.txt"
            write_story_outputs(raw, docx_path=docx_path, clean_txt_path=clean_path)

            self.assertTrue(docx_path.is_file())
            self.assertTrue(clean_path.is_file())
            self.assertNotIn("TO CHECK", clean_path.read_text(encoding="utf-8"))
            loaded = docx.Document(str(docx_path))
            self.assertEqual(loaded.paragraphs[0].text, "Textile exporters report 11 per cent order growth")


if __name__ == "__main__":
    unittest.main()
