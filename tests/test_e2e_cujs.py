"""tests/test_e2e_cujs.py — End-to-End Critical User Journeys for OpenDesk_Subbing v2."""

from __future__ import annotations

import io
import json
import unittest

import docx

from pipeline.export_docx import CAUTION_BOX_TITLE, build_newsroom_docx_bytes
import run_pipeline
from tests.harness import (
    DeskHarness,
    make_docx_bytes,
    make_email_bytes,
    make_pdf_bytes,
    make_png_bytes,
)


class EndToEndCUJTests(unittest.TestCase):
    def test_cuj_01_english_priority_and_photo_filtering(self) -> None:
        """Multi-attachment email (BN + EN + real photo + tiny icon) picks EN and keeps only real photo."""
        en_docx = make_docx_bytes(
            [
                "DHAKA: Eastern Bank announced a Tk1,500 crore SME credit programme for women entrepreneurs across 30 districts on Monday."
            ]
        )
        bn_docx = make_docx_bytes(
            [
                "ঢাকা: ইস্টার্ন ব্যাংক আজ নারী উদ্যোক্তাদের জন্য ১,৫০০ কোটি টাকার এসএমই ঋণ কর্মসূচি ঘোষণা করেছে।"
            ]
        )
        real_photo = make_png_bytes(800, 600)
        tiny_icon = make_png_bytes(40, 40, min_kb=0)

        with DeskHarness() as h:
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Eastern Bank SME credit programme",
                    body_text="Please publish with the attached signing ceremony photo.",
                    message_id="<cuj01@newsroom.org>",
                    attachments=[
                        ("Bangla_PR.docx", bn_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                        ("English_PR.docx", en_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                        ("ceremony_photo.png", real_photo, "image/png"),
                        ("company_logo.png", tiny_icon, "image/png"),
                    ],
                )
            )
            res = h.run_cycle(force_flush=True)
            self.assertEqual(res["fetched"], 1)
            self.assertEqual(res["edited"], 1)
            self.assertTrue(h.mailbox.selected_readonly)

            stories = h.store.list_stories(view="ready")
            self.assertEqual(len(stories), 1)
            detail = h.store.get_story_detail(stories[0]["id"])
            assert detail is not None
            self.assertEqual(detail["detected_language"], "en")
            self.assertEqual(detail["primary_filename"], "English_PR.docx")
            photos = [a for a in detail["attachments"] if a["role"] == "photo"]
            self.assertEqual(len(photos), 1)
            self.assertEqual(photos[0]["original_filename"], "ceremony_photo.png")
            self.assertIn("signing ceremony", detail["email_body_note"])

    def test_cuj_02_bengali_only_pr_translates_with_name_flag(self) -> None:
        """Bengali-only UTF-8 PR edits to British English and preserves Bengali verification flag."""
        bn_docx = make_docx_bytes(
            [
                "ঢাকা: বাংলাদেশ কৃষি গবেষণা ইনস্টিটিউট আজ নতুন উচ্চফলনশীল ধানের জাত উদ্ভাবন করেছে বলে এক সংবাদ বিজ্ঞপ্তিতে জানিয়েছেন যুগ্ম সচিব মোঃ শফিকুল ইসলাম।"
            ]
        )
        with DeskHarness() as h:
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="BARI new paddy variety",
                    message_id="<cuj02@newsroom.org>",
                    attachments=[
                        ("bari_paddy.docx", bn_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                    ],
                )
            )
            res = h.run_cycle(force_flush=True)
            self.assertEqual(res["edited"], 1)
            detail = h.store.get_story_detail(h.store.list_stories(view="ready")[0]["id"])
            assert detail is not None
            self.assertEqual(detail["detected_language"], "bn")
            self.assertTrue(any("মোঃ শফিকুল ইসলাম" in f for f in detail["flags"]))

    def test_cuj_03_dedup_photo_rescue_and_live_related_pr_link(self) -> None:
        """Exact dup skipped; cross-format PDF rescues unseen photo; re-angled PR links live without patching disk files."""
        text_a = (
            "DHAKA: Apex Green Bank and SolarGrid Ltd signed a Tk5,000 crore rooftop solar MoU "
            "at Pan Pacific Sonargaon on 26 November to finance clean electricity across 120 export factories in Bangladesh."
        )
        text_b = (
            "DHAKA: SolarGrid Ltd partnered with Apex Green Bank on 26 November under a Tk5,000 crore "
            "clean energy agreement aimed at reducing factory power bills across 120 export factories."
        )
        docx_a = make_docx_bytes([text_a])
        pdf_c = make_pdf_bytes([text_a])
        docx_b = make_docx_bytes([text_b])
        rescued_photo = make_png_bytes(700, 500, color=(90, 40, 140))

        with DeskHarness() as h:
            # 1. Primary A arrives & gets edited
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Apex Green Bank solar MoU",
                    message_id="<cuj03-a@newsroom.org>",
                    attachments=[("A_Apex.docx", docx_a, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            h.run_cycle(force_flush=True)
            primary_id = h.store.list_stories(view="ready")[0]["id"]

            # 2. Exact copy + Cross-format PDF with new photo arrive
            h.mailbox.add_message(
                make_email_bytes(
                    sender="desk@newsroom.org",
                    subject="Fwd: Apex Green Bank solar MoU",
                    message_id="<cuj03-dup@newsroom.org>",
                    attachments=[("A_Copy.docx", docx_a, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="desk@newsroom.org",
                    subject="Apex Solar PDF + Photo",
                    message_id="<cuj03-pdf@newsroom.org>",
                    attachments=[
                        ("C_Apex.pdf", pdf_c, "application/pdf"),
                        ("rescued_signing.png", rescued_photo, "image/png"),
                    ],
                )
            )
            # 3. Re-angled same-event PR B arrives AFTER A is already READY
            h.mailbox.add_message(
                make_email_bytes(
                    sender="desk@newsroom.org",
                    subject="SolarGrid angle on Apex solar pact",
                    message_id="<cuj03-b@newsroom.org>",
                    attachments=[("B_SolarGrid.docx", docx_b, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            res2 = h.run_cycle(force_flush=False)
            self.assertEqual(res2["fetched"], 0)  # All 3 deduped / linked

            # Verify rescued photo & live related story on A
            detail = h.store.get_story_detail(primary_id)
            assert detail is not None
            photos = [a for a in detail["attachments"] if a["role"] == "photo"]
            self.assertEqual(len(photos), 1)
            self.assertEqual(photos[0]["original_filename"], "rescued_signing.png")
            self.assertEqual(len(detail["related_stories"]), 1)
            self.assertEqual(detail["related_stories"][0]["primary_filename"], "B_SolarGrid.docx")

            # On-demand .docx automatically includes CAUTION box at top
            doc = docx.Document(io.BytesIO(build_newsroom_docx_bytes(detail, detail["related_stories"])))
            self.assertIn(CAUTION_BOX_TITLE, doc.tables[0].cell(0, 0).text)

    def test_cuj_04_quarantine_bijoy_and_salvage_via_ui_api(self) -> None:
        """Bijoy PR lands in NEEDS_CHECK with photo intact; sub-editor salvages text via PATCH and edits it."""
        bijoy_docx = make_docx_bytes(
            ["†`‡ki A_©‰bwZK Dbœq‡b †K›`ªxq e¨vsK bZzb cÖKí Pvjy K‡i‡Q Ges e¨emvqxiv †mB cÖK‡í †hvM w`‡q‡Qb|"]
        )
        photo = make_png_bytes(600, 400)

        with DeskHarness() as h:
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Legacy Bijoy PR",
                    message_id="<cuj04@newsroom.org>",
                    attachments=[
                        ("Legacy_Bijoy.docx", bijoy_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                        ("event_photo.png", photo, "image/png"),
                    ],
                )
            )
            h.run_cycle(force_flush=False)
            nc = h.store.list_stories(view="needs_check")
            self.assertEqual(len(nc), 1)
            sid = nc[0]["id"]
            self.assertEqual(nc[0]["photo_count"], 1)

            # Salvage via Web API
            client = h.make_client()
            salvaged_text = (
                "DHAKA: Central Bank launched a Tk800 crore green refinancing scheme for small textile mills across Gazipur and Narayanganj today."
            )
            p = client.patch(f"/api/stories/{sid}", json={"raw_text": salvaged_text, "status": "QUEUED"})
            self.assertEqual(p.status_code, 200)
            self.assertEqual(p.json()["status"], "QUEUED")

            fl = client.post("/api/actions/flush")
            self.assertEqual(fl.json()["edited"], 1)
            self.assertEqual(client.get(f"/api/stories/{sid}").json()["status"], "READY")

    def test_cuj_05_batch_threshold_and_partial_batch_retry(self) -> None:
        """3 PRs wait under X=5; 2 more trigger batch; 1 missing story retries cleanly on next flush."""
        call_num = {"n": 0}

        def partial_responder(provider, model, prs, _req):
            call_num["n"] += 1
            # Drop the last PR on the first call to verify partial-batch self-healing
            returned = prs[:-1] if (call_num["n"] == 1 and len(prs) > 1) else prs
            stories = [
                {
                    "ticket_id": pr["ticket_id"],
                    "headline": f"Story for {pr['ticket_id']}",
                    "subhead": "",
                    "body_paragraphs": [
                        f"DHAKA — An organisation announced programme {pr['ticket_id']} worth Tk200 crore in British English, said a press release."
                    ],
                    "statistics": ["Tk200 crore"],
                    "to_check": [],
                }
                for pr in returned
            ]
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps({"stories": stories})}]}}],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 250},
            }

        with DeskHarness(batch_trigger_count=5, llm_responder=partial_responder) as h:
            topics = [
                ("Metro Rail Phase Two", "Dhaka Mass Transit Company approved Tk4,200 crore station upgrades for Uttara and Motijheel commuters across the capital today."),
                ("Chattogram Port Cranes", "Chattogram Port Authority commissioned six automated gantry cranes worth Tk650 crore for busy export container berths on Tuesday."),
                ("Sylhet Grid Substation", "Power Grid Bangladesh energised a modern 230kV substation in Sylhet costing Tk310 crore to stabilise regional electricity voltage."),
                ("Khulna Shipyard Vessel", "Khulna Shipyard delivered two newly built coastal patrol vessels valued at Tk480 crore to the national maritime wing."),
                ("Rajshahi Mango Hub", "Department of Agricultural Extension opened a Tk120 crore cold-storage mango export hub in Rajshahi for seasonal farmers."),
            ]
            for i, (subj, body) in enumerate(topics[:3]):
                h.mailbox.add_message(
                    make_email_bytes(
                        sender="editor@newsroom.org",
                        subject=subj,
                        message_id=f"<cuj05-{i}@newsroom.org>",
                        attachments=[(f"pr_{i}.docx", make_docx_bytes([f"DHAKA: {body}"]), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                    )
                )
            r1 = h.run_cycle(force_flush=False)
            self.assertFalse(r1["triggered"])
            self.assertEqual(len(h.store.get_queued_stories()), 3)

            for i, (subj, body) in enumerate(topics[3:], start=3):
                h.mailbox.add_message(
                    make_email_bytes(
                        sender="editor@newsroom.org",
                        subject=subj,
                        message_id=f"<cuj05-{i}@newsroom.org>",
                        attachments=[(f"pr_{i}.docx", make_docx_bytes([f"DHAKA: {body}"]), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                    )
                )
            r2 = h.run_cycle(force_flush=False)
            self.assertTrue(r2["triggered"])
            self.assertEqual(r2["edited"], 4)
            self.assertEqual(r2["failed"], 1)
            self.assertEqual(len(h.store.get_queued_stories()), 1)

            # Retry remaining 1 story cleanly
            r3 = h.run_cycle(skip_fetch=True, force_flush=True)
            self.assertEqual(r3["edited"], 1)
            self.assertEqual(len(h.store.get_queued_stories()), 0)
            self.assertEqual(len(h.store.list_stories(view="ready")), 5)

    def test_cuj_06_cli_doctor_and_status_commands(self) -> None:
        """CLI --doctor and --status execute cleanly against isolated workspace."""
        with DeskHarness():
            self.assertEqual(run_pipeline.run_doctor(), 0)
            self.assertEqual(run_pipeline.print_status(), 0)


if __name__ == "__main__":
    unittest.main()
