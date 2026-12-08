"""
tests/test_e2e_cujs.py — End-to-End Newsroom Critical User Journey (CUJ) Tests
=============================================================================
Exercises the full inbox -> extraction -> deduplication -> batch scheduling ->
LLM failover -> .docx/_clean.txt packaging pipeline via `PipelineHarness` and
`run_pipeline.execute_single_cycle()`.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import docx
from docx.oxml.ns import qn

from pipeline.ledger import ArchiveLedger
from tests.harness import (
    PipelineHarness,
    _default_story_responder,
    make_docx_bytes,
    make_pdf_bytes,
    make_png_bytes,
)


class NewsroomE2ECUJTests(unittest.TestCase):
    def test_cuj_01_multi_attachment_agency_pr_english_first_and_photo_pairing(self) -> None:
        """Agency email with BN+EN+PDF+logo+photo selects EN.docx, drops logo, pairs photo & note."""
        en_text = (
            "National Maritime Logistics PLC announced on 10 March 2026 in Dhaka an investment "
            "of Tk1,800 crore to expand cold-chain port warehouses across four coastal hubs."
        )
        bn_text = (
            "ন্যাশনাল মেরিটাইম লজিস্টিকস পিএলসি ঢাকায় ১০ মার্চ ২০২৬ তারিখে চারটি উপকূলীয় "
            "বন্দরে শীতাতপ নিয়ন্ত্রিত গুদাম নির্মাণে ১,৮০০ কোটি টাকা বিনিয়োগের ঘোষণা দিয়েছে।"
        )

        with PipelineHarness() as h:
            h.receive_email(
                sender="editor@newsroom.org",
                subject="National Maritime announces Tk1,800cr cold-chain expansion",
                body=(
                    "Please publish for tomorrow's business page. Photo shows Managing Director "
                    "briefing reporters at the Dhaka terminal."
                ),
                attachments=[
                    ("Release_BN.docx", make_docx_bytes([bn_text]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document"),
                    ("Release_EN.pdf", make_pdf_bytes(en_text), "application", "pdf"),
                    ("Release_EN.docx", make_docx_bytes([en_text]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document"),
                    ("company_logo.png", make_png_bytes(64, 64, (10, 20, 30)), "image", "png"),
                    ("terminal_briefing.png", make_png_bytes(600, 400, (40, 120, 70)), "image", "png"),
                ],
                message_id="<cuj01@newsroom.org>",
            )

            rc = h.run_cycle(force_flush=True)
            self.assertEqual(rc, 0)
            self.assertEqual(h.mailbox.selected_readonly, [True])
            self.assertEqual(len(h.llm.calls), 1)
            self.assertIn("National Maritime Logistics PLC", h.llm.calls[0]["batch_prompt"])
            self.assertNotIn("ন্যাশনাল মেরিটাইম", h.llm.calls[0]["batch_prompt"])

            stories = h.ready_stories()
            self.assertEqual(len(stories), 1)
            story_dir = stories[0]
            self.assertEqual(len(list(story_dir.glob("*.docx"))), 1)
            clean_txts = list(story_dir.glob("*_clean.txt"))
            self.assertEqual(len(clean_txts), 1)
            self.assertNotIn("TO CHECK", clean_txts[0].read_text(encoding="utf-8"))
            self.assertEqual(len(list(story_dir.glob("*.png"))), 1)
            self.assertTrue((story_dir / "00_EMAIL_BODY_NOTE.txt").is_file())
            self.assertTrue((story_dir / "source" / "00_EMAIL_CONTEXT.txt").is_file())
            self.assertTrue((story_dir / "source" / "Release_BN.docx").is_file())
            self.assertTrue((story_dir / "source" / "Release_EN.pdf").is_file())

    def test_cuj_02_sender_whitelist_and_blacklist_including_forwarded_spam(self) -> None:
        """Unwhitelisted, blocked-subject, and forwarded-blacklist emails are rejected cleanly."""
        valid_body = (
            "Bangladesh Agricultural Research Institute released a drought-tolerant paddy "
            "variety on 15 April 2026 in Gazipur capable of raising Barind tract yields by 22 per cent."
        )
        with PipelineHarness() as h:
            h.update_config(
                lambda c: c["filtering"]["blocked_domains"].append("promo-blast.org")
            )
            # 1. Stranger not in allowed_senders
            h.receive_email(
                sender="stranger@external.org",
                subject="Unsolicited PR",
                attachments=[("stranger.docx", make_docx_bytes([valid_body]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            # 2. Blocked subject keyword ("rate card")
            h.receive_email(
                sender="editor@newsroom.org",
                subject="Updated Q2 advertising rate card",
                attachments=[("rates.docx", make_docx_bytes([valid_body]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            # 3. Whitelisted colleague forwarding a blocked domain (using space before email for current regex)
            h.receive_email(
                sender="desk@newsroom.org",
                subject="Fwd: Exclusive corporate webinar",
                body=(
                    "---------- Forwarded message ---------\n"
                    "From: marketing@promo-blast.org\n"
                    "Date: Tue, 08 Dec 2026 09:00:00 +0600\n\n"
                    "See attached."
                ),
                attachments=[("promo.docx", make_docx_bytes([valid_body]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            # 4. Legitimate whitelisted PR
            h.receive_email(
                sender="editor@newsroom.org",
                subject="BARI releases drought-tolerant paddy variety",
                attachments=[("bari_paddy.docx", make_docx_bytes([valid_body]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )

            h.run_cycle(force_flush=False)
            self.assertEqual(len(h.llm.calls), 0)
            self.assertEqual(len(h.unedited_dirs()), 1)
            self.assertEqual(h.status()["waiting_in_unedited"], 1)

    def test_cuj_03_dedup_photo_rescue_retroactive_caution_and_deletion_proof_archive(self) -> None:
        """Exact dup, cross-format C.pdf photo rescue, retroactive B.docx caution, and delete-safe ledger."""
        pr_a = (
            "Apex Green Bank PLC and SolarGrid Bangladesh Limited signed a memorandum of understanding "
            "on 26 November 2026 in Dhaka to disburse Tk5,000 crore in low-cost rooftop solar financing "
            "across 14 industrial zones at 7 per cent interest for 1,200 garment factories."
        )
        pr_b = (
            "SolarGrid Bangladesh Limited partnered with Apex Green Bank PLC in Dhaka on 26 November 2026 "
            "under a Tk5,000 crore green financing scheme across 14 industrial zones at 7 per cent interest "
            "to equip 1,200 factories, Chief Executive Farhana Rahman announced."
        )

        with PipelineHarness() as h:
            a_bytes = make_docx_bytes([pr_a])
            # 1. Original A.docx (no photos)
            h.receive_email(
                sender="editor@newsroom.org",
                subject="Apex Green Bank signs Tk5,000cr solar MoU",
                attachments=[("A_Apex.docx", a_bytes, "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                message_id="<cuj03-a1@newsroom.org>",
            )
            # 2. Exact binary re-forward (different Message-ID)
            h.receive_email(
                sender="desk@newsroom.org",
                subject="Fwd: Apex Green Bank signs Tk5,000cr solar MoU",
                attachments=[("A_Apex_Copy.docx", a_bytes, "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                message_id="<cuj03-a2@newsroom.org>",
            )
            # 3. Cross-format C.pdf with new high-res press photo
            h.receive_email(
                sender="desk@newsroom.org",
                subject="Apex Green Bank solar PDF + photo",
                attachments=[
                    ("C_Apex.pdf", make_pdf_bytes(f"PRESS RELEASE\n\n{pr_a}"), "application", "pdf"),
                    ("signing_hd.png", make_png_bytes(550, 380, (25, 130, 85)), "image", "png"),
                ],
                message_id="<cuj03-c@newsroom.org>",
            )

            h.run_cycle(force_flush=True)
            self.assertEqual(len(h.llm.calls), 1)
            stories = h.ready_stories()
            self.assertEqual(len(stories), 1)
            story_dir = stories[0]
            self.assertEqual(len(list(story_dir.glob("*.png"))), 1)
            clean_before = list(story_dir.glob("*_clean.txt"))[0].read_text(encoding="utf-8")

            # Simulate human sub-editor editing A's `.docx` before B.docx arrives
            docx_path = list(story_dir.glob("*.docx"))[0]
            human_doc = docx.Document(str(docx_path))
            human_doc.add_paragraph("Human editor verified figures with bank spokesperson.")
            human_doc.save(str(docx_path))

            # 4. Later, partner angle B.docx arrives -> parked in needs_check + retroactive CAUTION on A
            h.receive_email(
                sender="editor@newsroom.org",
                subject="SolarGrid partners with Apex Green Bank",
                attachments=[("B_SolarGrid.docx", make_docx_bytes([pr_b]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                message_id="<cuj03-b@newsroom.org>",
            )
            h.run_cycle(force_flush=False)
            self.assertEqual(len(h.llm.calls), 1)

            nc = h.needs_check_dirs()
            self.assertEqual(len(nc), 1)
            self.assertTrue(nc[0].name.startswith("RELATED_TO_001_"))
            self.assertTrue((story_dir / "00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt").is_file())
            self.assertEqual(
                list(story_dir.glob("*_clean.txt"))[0].read_text(encoding="utf-8"),
                clean_before,
            )

            rebuilt = docx.Document(str(docx_path))
            table_text = "\n".join(c.text for t in rebuilt.tables for r in t.rows for c in r.cells)
            para_text = "\n".join(p.text for p in rebuilt.paragraphs)
            self.assertIn("CAUTION", table_text)
            self.assertIn("B_SolarGrid.docx", table_text)
            self.assertIn("Human editor verified figures with bank spokesperson.", para_text)
            self.assertEqual(list(story_dir.glob("*.part")), [])

            # 4b. If `.docx` is locked by Word when a 3rd angle arrives, marker still drops and no `.part` remains
            pr_c2 = (
                "Apex Green Bank PLC and SolarGrid Bangladesh Limited jointly briefed textile exporters "
                "on 26 November 2026 in Dhaka regarding the Tk5,000 crore solar financing facility across "
                "14 industrial zones at 7 per cent interest for 1,200 factories."
            )
            h.receive_email(
                sender="desk@newsroom.org",
                subject="Exporters briefed on Apex solar scheme",
                attachments=[("B2_Exporters.docx", make_docx_bytes([pr_c2]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                message_id="<cuj03-b2@newsroom.org>",
            )
            orig_replace = Path.replace

            def _lock_docx_replace(self_path: Path, target: Path) -> Path:
                if Path(target) == docx_path:
                    raise PermissionError("locked by Word")
                return orig_replace(self_path, target)

            with patch.object(Path, "replace", autospec=True, side_effect=_lock_docx_replace):
                h.run_cycle(force_flush=False)
            self.assertEqual(list(story_dir.glob("*.part")), [])
            self.assertIn("B2_Exporters.docx", (story_dir / "00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt").read_text(encoding="utf-8"))

            # 5. Simulate editor moving/deleting finished folder from disk -> never re-downloaded
            shutil.rmtree(story_dir)
            h.run_cycle(force_flush=True)
            self.assertEqual(h.ready_stories(), [])
            self.assertEqual(len(h.llm.calls), 1)

    def test_cuj_04_quarantine_bijoy_and_scanned_pdf_and_accept_body_only_pr(self) -> None:
        """Bijoy & scanned PDFs quarantine with photos intact; plain body-only PR is edited."""
        garbled = " ".join(["Avwg evsjv‡`k †প্রস †‡ˆ‰Š‹ŒŽ™š›œžŸ¡¢¤¥¦§"] * 12)
        body_pr = (
            "Bangladesh Inland Water Transport Authority opened three modern river passenger "
            "terminals in Munshiganj on 04 May 2026 built at Tk310 crore to improve monsoon "
            "safety for 60,000 daily commuters across southern waterways."
        )

        with PipelineHarness() as h:
            # 1. Bijoy-garbled doc + photo
            h.receive_email(
                sender="editor@newsroom.org",
                subject="Legacy Bijoy PR",
                attachments=[
                    ("bijoy_pr.docx", make_docx_bytes([garbled]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document"),
                    ("legacy_event_photo.png", make_png_bytes(500, 350, (90, 60, 30)), "image", "png"),
                ],
            )
            # 2. Scanned/empty PDF + photo
            h.receive_email(
                sender="desk@newsroom.org",
                subject="Scanned image PDF PR",
                attachments=[
                    ("scan.pdf", make_pdf_bytes("PR"), "application", "pdf"),
                    ("scan_photo.png", make_png_bytes(500, 350, (30, 90, 120)), "image", "png"),
                ],
            )
            # 3. Body-only PR (no document attachments)
            h.receive_email(
                sender="editor@newsroom.org",
                subject="BIWTA opens three river terminals in Munshiganj",
                body=body_pr,
            )

            h.run_cycle(force_flush=True)
            nc = h.needs_check_dirs()
            self.assertEqual(len(nc), 2)
            for folder in nc:
                self.assertTrue((folder / "00_WHY_FLAGGED.txt").is_file())
                self.assertEqual(len(list(folder.glob("*.png"))), 1)

            self.assertEqual(len(h.llm.calls), 1)
            self.assertEqual(len(h.ready_stories()), 1)

    def test_cuj_05_batch_trigger_x5_and_gemini_429_failover_to_openrouter(self) -> None:
        """Waits below X=5, triggers at X=5, and fails over Gemini 429s to OpenRouter Free Tier."""
        topics = [
            ("Dhaka Water Authority", "Tk920 crore", "02 February"),
            ("Sylhet Tea Board", "Tk410 crore", "11 March"),
            ("Rajshahi Silk Mills", "Tk260 crore", "19 April"),
            ("Khulna Fisheries Corp", "Tk530 crore", "27 May"),
            ("Rangpur Solar Park", "Tk1,450 crore", "08 June"),
        ]

        with PipelineHarness() as h:
            for idx in range(3):
                org, amt, dt = topics[idx]
                txt = (
                    f"{org} launched a regional infrastructure initiative on {dt} 2026 "
                    f"backed by {amt} in development financing across {12 + idx} districts "
                    f"to serve {20 + idx},000 citizens."
                )
                h.receive_email(
                    subject=f"{org} announces {amt} initiative",
                    attachments=[(f"pr_{idx}.docx", make_docx_bytes([txt]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )

            h.run_cycle(force_flush=False)
            self.assertEqual(len(h.llm.calls), 0)
            self.assertEqual(h.status()["waiting_in_unedited"], 3)

            for idx in (3, 4):
                org, amt, dt = topics[idx]
                txt = (
                    f"{org} inaugurated a major modernisation drive on {dt} 2026 "
                    f"with {amt} in capital outlays covering {15 + idx} upazilas "
                    f"for {30 + idx},000 beneficiaries."
                )
                h.receive_email(
                    subject=f"{org} announces {amt} drive",
                    attachments=[(f"pr_{idx}.docx", make_docx_bytes([txt]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )

            h.llm.queue_http_error("gemini", 429, "quota exhausted", model="gemini-2.5-flash")
            h.llm.queue_http_error("gemini", 429, "quota exhausted", model="gemini-2.5-flash-lite")

            h.run_cycle(force_flush=False)
            self.assertEqual(
                [(c["provider"], c["model"]) for c in h.llm.calls],
                [
                    ("gemini", "gemini-2.5-flash"),
                    ("gemini", "gemini-2.5-flash-lite"),
                    ("openrouter", "google/gemini-2.0-flash-exp:free"),
                ],
            )
            self.assertEqual(len(h.ready_stories()), 5)
            self.assertEqual(h.status()["waiting_in_unedited"], 0)
            self.assertEqual(h.status()["api_calls_today"], 1)

    def test_cuj_06_partial_batch_self_healing_across_cycles(self) -> None:
        """If LLM omits PR 2, PR 1 packages immediately and PR 2 self-heals on the next cycle."""
        pr1 = (
            "Padma Bridge Rail Link Project completed signal testing on 03 July 2026 "
            "under a Tk3,100 crore corridor schedule serving 40,000 daily passengers."
        )
        pr2 = (
            "Bangladesh Bureau of Statistics published Q2 industrial output figures on "
            "18 August 2026 showing Tk6,400 crore in electronics exports across 180 factories."
        )

        with PipelineHarness() as h:
            h.receive_email(
                subject="Padma Rail Link finishes signal tests",
                attachments=[("pr1.docx", make_docx_bytes([pr1]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            h.receive_email(
                subject="BBS reports Tk6,400cr electronics exports",
                attachments=[("pr2.docx", make_docx_bytes([pr2]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )

            # First run returns ONLY block 01
            h.run_cycle(force_flush=False)  # Queue=2, populates ledger
            tickets = [r["ticket_id"] for r in ArchiveLedger().get_ready_prs()]
            partial_only_first = _default_story_responder(
                f"<<<PR_START | id: 01 | ticket: {tickets[0]} | lang: en | words: 26>>>\n{pr1}\n<<<PR_END | id: 01>>>",
                "gemini",
                "gemini-2.5-flash",
            )
            h.llm.queue_raw_output(partial_only_first)

            h.run_cycle(skip_fetch=True, force_flush=True)
            self.assertEqual(len(h.ready_stories()), 1)
            remaining = ArchiveLedger().get_ready_prs()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["ticket_id"], tickets[1])
            self.assertEqual(remaining[0]["retry_count"], 1)

            # Second flush heals PR 2 using normal responder
            h.run_cycle(skip_fetch=True, force_flush=True)
            self.assertEqual(len(h.ready_stories()), 2)
            self.assertEqual(ArchiveLedger().get_ready_prs(), [])

    def test_cuj_07_manual_edit_prs_stage_and_commit_flow(self) -> None:
        """Manual /edit-prs hooks stage queued PRs and commit edited output into ready_for_cms/."""
        pr1 = (
            "Bangladesh Securities and Exchange Commission approved Tk750 crore in municipal "
            "infrastructure bonds on 09 September 2026 across 5 city corporations."
        )
        pr2 = (
            "Bangladesh Tourism Board launched a coastal eco-resort grant of Tk215 crore on "
            "24 October 2026 covering 38 operators in Cox's Bazar and Kuakata."
        )

        with PipelineHarness() as h:
            h.receive_email(
                subject="BSEC clears municipal bonds",
                attachments=[("bsec.docx", make_docx_bytes([pr1]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            h.receive_email(
                subject="Tourism Board launches eco-resort grant",
                attachments=[("tourism.docx", make_docx_bytes([pr2]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            h.run_cycle(force_flush=False)
            self.assertEqual(h.stage_manual(), 0)
            assert h.paths is not None
            self.assertTrue(h.paths.batch_in_file.is_file())
            self.assertTrue(h.paths.batch_manifest_file.is_file())

            batch_in = h.paths.batch_in_file.read_text(encoding="utf-8")
            edited_out = _default_story_responder(batch_in, "manual", "opencode")
            self.assertEqual(h.commit_manual(edited_out), 0)
            self.assertEqual(len(h.ready_stories()), 2)
            self.assertFalse(h.paths.batch_in_file.exists())
            self.assertFalse(h.paths.batch_manifest_file.exists())
            self.assertFalse(h.paths.batch_out_file.exists())

    def test_cuj_08_bangla_utf8_pr_and_dual_script_docx_rendering(self) -> None:
        """UTF-8 Bengali PR outputs British English copy + Nirmala UI Bengali verification spans."""
        bn_body = (
            "বাণিজ্য মন্ত্রণালয় এবং রপ্তানি উন্নয়ন ব্যুরো ঢাকায় ১২ নভেম্বর ২০২৬ তারিখে "
            "চামড়াজাত পণ্য রপ্তানিতে ৫০০ কোটি টাকার বিশেষ প্রণোদনা প্যাকেজ ঘোষণা করেছে। "
            "যুগ্মসচিব মোঃ শফিকুল ইসলাম জানান, এই উদ্যোগে ১৮০টি কারখানা উপকৃত হবে।"
        )

        with PipelineHarness() as h:
            h.receive_email(
                subject="চামড়া খাতে প্রণোদনা ঘোষণা",
                attachments=[("bangla_pr.docx", make_docx_bytes([bn_body]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            h.run_cycle(force_flush=True)

            stories = h.ready_stories()
            self.assertEqual(len(stories), 1)
            docx_file = list(stories[0].glob("*.docx"))[0]
            doc = docx.Document(str(docx_file))

            # Verify `Nirmala UI` applied to Bengali script runs inside TO CHECK table
            bn_fonts: list[str] = []
            latin_fonts: list[str] = []
            for tbl in doc.tables:
                for row in tbl.rows:
                    for cell in row.cells:
                        for para in cell.paragraphs:
                            for run in para.runs:
                                r_pr = run._r.find(qn("w:rPr"))
                                r_fonts = r_pr.find(qn("w:rFonts")) if r_pr is not None else None
                                font_ascii = r_fonts.get(qn("w:ascii")) if r_fonts is not None else None
                                if "মোঃ" in run.text or "শফিকুল" in run.text:
                                    bn_fonts.append(str(font_ascii))
                                elif "Verify name:" in run.text:
                                    latin_fonts.append(str(font_ascii))

            self.assertTrue(bn_fonts)
            self.assertTrue(all(f == "Nirmala UI" for f in bn_fonts))
            self.assertTrue(latin_fonts)
            self.assertTrue(all(f == "Times New Roman" for f in latin_fonts))


if __name__ == "__main__":
    unittest.main()
