"""tests/test_export_docx.py — Unit tests for on-demand A4 .docx, clean CMS text & .zip bundles."""

from __future__ import annotations

import io
import unittest
import zipfile

import docx

from pipeline.export_docx import (
    BANGLA_FONT,
    CAUTION_BOX_TITLE,
    LATIN_FONT,
    build_clean_cms_text,
    build_newsroom_docx_bytes,
    build_story_zip_bytes,
)
from pipeline.utils import save_blob
from tests.harness import DeskHarness, make_png_bytes


class ExportDocxTests(unittest.TestCase):
    def _story(self) -> dict:
        return {
            "id": "PR-20261209-001",
            "seq_num": 1,
            "headline": "Apex Green Bank signs Tk5,000 crore solar pact",
            "subhead": "Facility targets 120 export factories",
            "body_paragraphs": [
                "DHAKA — Apex Green Bank signed a Tk5,000 crore rooftop solar agreement on Wednesday, said a press release.",
                "The programme aims to cut factory energy costs by 9 per cent over three years.",
            ],
            "statistics": ["Tk5,000 crore total financing", "9 per cent energy cost reduction"],
            "flags": ["Verify spelling: Md Shafiqul Islam (মোঃ শফিকুল ইসলাম), Joint Secretary"],
            "email_body_note": "Photo caption: Managing Director speaking at the signing.",
        }

    def test_clean_cms_text_excludes_stats_and_flags(self) -> None:
        clean = build_clean_cms_text(self._story())
        self.assertIn("Apex Green Bank signs Tk5,000 crore solar pact", clean)
        self.assertIn("Facility targets 120 export factories", clean)
        self.assertIn("DHAKA — Apex Green Bank", clean)
        self.assertNotIn("KEY STATISTICS", clean)
        self.assertNotIn("TO CHECK", clean)
        self.assertNotIn("শফিকুল", clean)

    def test_docx_includes_caution_box_and_dual_script_fonts(self) -> None:
        related = [
            {
                "id": "PR-20261209-002",
                "primary_filename": "B_SolarGrid.docx",
                "sender": "agency@pr.example",
                "quarantine_reason": "Same-event anchor overlap 78%",
            }
        ]
        raw_docx = build_newsroom_docx_bytes(self._story(), related_stories=related)
        doc = docx.Document(io.BytesIO(raw_docx))

        # 3 callout tables: CAUTION (top), KEY STATISTICS, TO CHECK
        self.assertEqual(len(doc.tables), 3)
        self.assertIn(CAUTION_BOX_TITLE, doc.tables[0].cell(0, 0).text)
        self.assertIn("B_SolarGrid.docx", doc.tables[0].cell(0, 0).text)
        self.assertIn("KEY STATISTICS", doc.tables[1].cell(0, 0).text)
        self.assertIn("TO CHECK", doc.tables[2].cell(0, 0).text)

        # Verify Bengali span uses Nirmala UI and Latin uses Times New Roman
        flags_cell = doc.tables[2].cell(0, 0)
        fonts_seen = {(r.text.strip(), r.font.name) for p in flags_cell.paragraphs for r in p.runs if r.text.strip()}
        self.assertTrue(any("শফিকুল" in txt and fn == BANGLA_FONT for txt, fn in fonts_seen))
        self.assertTrue(any("Verify spelling" in txt and fn == LATIN_FONT for txt, fn in fonts_seen))

    def test_zip_bundle_contains_docx_clean_txt_note_and_photos(self) -> None:
        with DeskHarness():
            png = make_png_bytes(400, 300)
            sha, _ = save_blob(png, ".png")
            attachments = [
                {"id": 1, "role": "photo", "original_filename": "signing.png", "sha256": sha}
            ]
            raw_zip = build_story_zip_bytes(self._story(), attachments)
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                names = zf.namelist()
                self.assertTrue(any(n.endswith(".docx") for n in names))
                self.assertTrue(any(n.endswith("_clean.txt") for n in names))
                self.assertTrue(any(n.endswith("00_EMAIL_BODY_NOTE.txt") for n in names))
                self.assertTrue(any(n.endswith("source/00_EMAIL_CONTEXT.txt") for n in names))
                self.assertTrue(any(n.endswith("photos/signing.png") for n in names))

    def test_stray_markdown_stripped_in_cms_text_and_rendered_in_docx(self) -> None:
        story = self._story()
        story["headline"] = "## **Apex Green Bank** signs *Tk5,000 crore* pact"
        story["body_paragraphs"] = [
            "DHAKA — **Apex Green Bank** signed a *landmark* `Tk5,000 crore` agreement on Wednesday, said a press release."
        ]
        clean = build_clean_cms_text(story)
        self.assertNotIn("**", clean)
        self.assertNotIn("##", clean)
        self.assertNotIn("`", clean)
        self.assertIn("Apex Green Bank signs Tk5,000 crore pact", clean)

        doc = docx.Document(io.BytesIO(build_newsroom_docx_bytes(story)))
        body_runs = doc.paragraphs[2].runs
        self.assertTrue(any(r.text == "Apex Green Bank" and r.bold for r in body_runs))
        self.assertTrue(any(r.text == "landmark" and r.italic for r in body_runs))
        self.assertFalse(any("**" in r.text or "`" in r.text for r in body_runs))


if __name__ == "__main__":
    unittest.main()
