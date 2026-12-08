"""
tests/test_export_docx.py — Focused Unit Tests for `pipeline/export_docx.py`
==============================================================================
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import docx
from docx.oxml.ns import qn

from pipeline.export_docx import (
    build_newsroom_docx,
    format_clean_cms_text,
    parse_edited_txt,
    upsert_caution_box_in_docx,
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

    def test_upsert_caution_box_preserves_human_edits_and_replaces_in_place(self) -> None:
        raw = (
            "Port authority expands night shifts\n\n"
            "CHATTOGRAM — Chattogram Port Authority expanded night gate shifts on Tuesday, "
            "said a press release.\n\n"
            "---\n"
            "TO CHECK / MISSING DATA & FLAGS:\n"
            "- None: all facts consistent.\n"
        )
        note1 = {
            "related_filename": "B1.docx",
            "sender": "desk@newsroom.org",
            "needs_check_rel_path": "workspace/needs_check/2026-12-08/RELATED_TO_001_B1",
        }
        note2 = {
            "related_filename": "B2.docx",
            "sender": "editor@newsroom.org",
            "needs_check_rel_path": "workspace/needs_check/2026-12-08/RELATED_TO_001_B2",
        }
        with tempfile.TemporaryDirectory() as tmp:
            docx_path = Path(tmp) / "story.docx"
            write_story_outputs(raw, docx_path=docx_path)

            # Simulate human sub-editor editing headline & adding a paragraph
            edited_doc = docx.Document(str(docx_path))
            edited_doc.paragraphs[0].text = "Human-edited headline: Port expands shifts"
            edited_doc.add_paragraph("Human sub-editor added quote.")
            edited_doc.save(str(docx_path))

            upsert_caution_box_in_docx(docx_path, [note1])
            after1 = docx.Document(str(docx_path))
            children1 = [el.tag.split("}")[-1] for el in after1.element.body if el.tag.endswith(("p", "tbl"))]
            self.assertEqual(children1[0], "tbl")
            self.assertIn("B1.docx", after1.tables[0].cell(0, 0).text)
            para_texts1 = [p.text for p in after1.paragraphs]
            self.assertIn("Human-edited headline: Port expands shifts", para_texts1)
            self.assertIn("Human sub-editor added quote.", para_texts1)

            # Second update replaces the top CAUTION table cleanly without duplicating boxes or spacers
            upsert_caution_box_in_docx(docx_path, [note1, note2])
            after2 = docx.Document(str(docx_path))
            children2 = [el.tag.split("}")[-1] for el in after2.element.body if el.tag.endswith(("p", "tbl"))]
            self.assertEqual(children2[:2], ["tbl", "p"])
            caution_tables = [t for t in after2.tables if "CAUTION" in t.cell(0, 0).text]
            self.assertEqual(len(caution_tables), 1)
            self.assertIn("B1.docx", caution_tables[0].cell(0, 0).text)
            self.assertIn("B2.docx", caution_tables[0].cell(0, 0).text)
            para_texts2 = [p.text for p in after2.paragraphs]
            self.assertIn("Human-edited headline: Port expands shifts", para_texts2)
            self.assertIn("Human sub-editor added quote.", para_texts2)
            self.assertEqual(para_texts2.count(""), para_texts1.count(""))

    def test_failed_replace_cleans_up_part_file(self) -> None:
        raw = (
            "Airline adds cargo route\n\n"
            "DHAKA — Biman added a weekly cargo flight on Monday, said a press release.\n\n"
            "---\n"
            "TO CHECK / MISSING DATA & FLAGS:\n"
            "- None: all facts consistent.\n"
        )
        note = {
            "related_filename": "B1.docx",
            "sender": "desk@newsroom.org",
            "needs_check_rel_path": "workspace/needs_check/2026-12-08/RELATED_TO_001_B1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx_path = root / "story.docx"
            write_story_outputs(raw, docx_path=docx_path)

            with patch.object(Path, "replace", side_effect=PermissionError("locked by Word")):
                with self.assertRaises(PermissionError):
                    write_story_outputs(raw, docx_path=docx_path)
                self.assertEqual(list(root.glob("*.part")), [])

                with self.assertRaises(PermissionError):
                    upsert_caution_box_in_docx(docx_path, [note])
                self.assertEqual(list(root.glob("*.part")), [])

    def test_markdown_to_check_headers_inline_italics_and_prose_not_truncated(self) -> None:
        raw = (
            "**Central bank trims `Tk5,000 crore` bond plan**\n"
            "The central bank cut its quarterly bond target on Wednesday.\n\n"
            "### Market reaction\n"
            "To check liquidity pressure, *treasury yields* fell by 15 basis points.\n\n"
            "---\n"
            "**TO CHECK / MISSING DATA & FLAGS:**\n"
            "- Verify yield figure (বাংলা)\n"
        )
        story = parse_edited_txt(raw)
        self.assertIsNone(story.subhead)
        self.assertEqual(len(story.paragraphs), 3)
        self.assertEqual(story.flags, ["Verify yield figure (বাংলা)"])

        clean_txt = format_clean_cms_text(story)
        self.assertNotIn("**", clean_txt)
        self.assertNotIn("*", clean_txt)
        self.assertNotIn("`", clean_txt)
        self.assertNotIn("###", clean_txt)
        self.assertNotIn("TO CHECK", clean_txt)
        self.assertIn("To check liquidity pressure, treasury yields fell by 15 basis points.", clean_txt)

        doc = build_newsroom_docx(story)
        body_para_text = "\n".join(p.text for p in doc.paragraphs)
        self.assertNotIn("*", body_para_text)
        self.assertNotIn("`", body_para_text)
        italic_runs = [
            r.text for p in doc.paragraphs for r in p.runs if r.italic and "treasury yields" in r.text
        ]
        self.assertEqual(italic_runs, ["treasury yields"])


if __name__ == "__main__":
    unittest.main()
