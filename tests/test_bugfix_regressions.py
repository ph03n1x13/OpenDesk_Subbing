"""
tests/test_bugfix_regressions.py — Regression Tests for Carbon v2 Audit (BUG-01..BUG-16)
========================================================================================
"""

from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from pipeline.config import load_secrets, save_config
from pipeline.dedup import compute_shingles, normalize_for_shingles
from pipeline.scheduler import run_pending_batches_if_triggered
from pipeline.store import DeskStore
from pipeline.store_schema import SCHEMA_VERSION
from pipeline.utils import PROJECT_ROOT, get_paths, sha256_text
from tests.harness import DeskHarness, make_docx_bytes, make_email_bytes, make_png_bytes

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class BugfixRegressionTests(unittest.TestCase):
    def test_bug01_and_bug02_subfolder_zip_same_basename_and_camera_photos(self) -> None:
        """Subfolder .zip entries keep folder separation and pair camera-named photos per folder."""
        doc_a = make_docx_bytes(
            [
                "DHAKA: Jamuna Power Ltd signed a Tk1,200 crore grid modernisation contract with PGCB on Wednesday in Motijheel."
            ]
        )
        doc_b = make_docx_bytes(
            [
                "CHATTOGRAM: Karnaphuli Dry Dock commissioned four heavy-duty harbour tugboats worth Tk480 crore for port operations on Thursday afternoon."
            ]
        )
        photo_a = make_png_bytes(640, 480, color=(40, 90, 140))
        photo_b = make_png_bytes(640, 480, color=(140, 70, 50))

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Event_A/release.docx", doc_a)
            zf.writestr("Event_A/IMG_4021.png", photo_a)
            zf.writestr("Event_B/release.docx", doc_b)
            zf.writestr("Event_B/DSC_0099.png", photo_b)

        with DeskHarness() as h:
            client = h.make_client()
            resp = client.post(
                "/api/stories/upload",
                files=[("files", ("two_folders.zip", buf.getvalue(), "application/zip"))],
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["accepted"], 2)
            self.assertEqual(body["needs_check"], 0)

            stories = h.store.list_stories(view="inbox")
            self.assertEqual(len(stories), 2)
            for st in stories:
                self.assertEqual(st["photo_count"], 1)

    def test_bug02_flat_unmatched_camera_photos_quarantined_not_dropped(self) -> None:
        """Unmatched camera photos in a flat multi-PR upload are saved in Check instead of dropped."""
        doc_a = make_docx_bytes(
            ["DHAKA: Padma Textiles exported garments worth Tk350 crore to European buyers during the third quarter."]
        )
        doc_b = make_docx_bytes(
            ["SYLHET: Tea Board auctioned 18 lakh kilograms of black tea across seven valley estates on Monday."]
        )
        orphan_cam = make_png_bytes(700, 500, color=(80, 110, 60))

        with DeskHarness() as h:
            client = h.make_client()
            resp = client.post(
                "/api/stories/upload",
                files=[
                    ("files", ("Padma_Textiles.docx", doc_a, DOCX_MIME)),
                    ("files", ("Sylhet_Tea.docx", doc_b, DOCX_MIME)),
                    ("files", ("IMG_9081.png", orphan_cam, "image/png")),
                ],
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["accepted"], 2)
            self.assertEqual(body["needs_check"], 1)

            nc = h.store.list_stories(view="needs_check")
            self.assertEqual(len(nc), 1)
            self.assertEqual(nc[0]["photo_count"], 1)

    def test_bug03_oversized_upload_and_zip_bomb_return_413(self) -> None:
        """Streaming upload reader and zip unpacker reject payloads exceeding byte limits with HTTP 413."""
        small_cap = 64 * 1024
        with DeskHarness() as h:
            client = h.make_client()
            with (
                patch("pipeline.web_routes.MAX_ZIP_BYTES", small_cap),
                patch("pipeline.intake_upload.MAX_ZIP_BYTES", small_cap),
            ):
                # 1. Direct multipart upload > cap
                r_raw = client.post(
                    "/api/stories/upload",
                    files=[("files", ("huge.txt", b"A" * (small_cap + 2048), "text/plain"))],
                )
                self.assertEqual(r_raw.status_code, 413)

                # 2. Highly compressed .zip (< 2 KB on wire, > 64 KB uncompressed)
                zbuf = io.BytesIO()
                with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("bomb.txt", b"0" * (small_cap + 16384))
                self.assertLess(len(zbuf.getvalue()), small_cap)
                r_zip = client.post(
                    "/api/stories/upload",
                    files=[("files", ("tiny_bomb.zip", zbuf.getvalue(), "application/zip"))],
                )
                self.assertEqual(r_zip.status_code, 413)

    def test_bug04_style_guide_rejects_empty_and_resets_to_default(self) -> None:
        """Blank style guide saves return 400; reset_style_guide deletes override and restores repo default."""
        default_sg = (PROJECT_ROOT / "style_guide.md").read_text(encoding="utf-8")
        with DeskHarness() as h:
            client = h.make_client()
            r_save = client.put("/api/settings", json={"style_guide": "# Custom House Rules\n- Keep short."})
            self.assertEqual(r_save.status_code, 200)
            self.assertTrue(r_save.json()["diagnostics"]["style_guide_overridden"])
            self.assertTrue(get_paths().state_style_guide_file.is_file())

            r_blank = client.put("/api/settings", json={"style_guide": "   \n\t  "})
            self.assertEqual(r_blank.status_code, 400)
            self.assertIn("Custom House Rules", client.get("/api/settings").json()["style_guide"])

            r_reset = client.put("/api/settings", json={"reset_style_guide": True})
            self.assertEqual(r_reset.status_code, 200)
            self.assertFalse(r_reset.json()["diagnostics"]["style_guide_overridden"])
            self.assertFalse(get_paths().state_style_guide_file.is_file())
            self.assertEqual(r_reset.json()["style_guide"], default_sg)

    def test_bug05_batch_split_recovery_clears_stale_error(self) -> None:
        """Successful 1+1 recovery after a 2-PR BATCH_SPLIT returns error == '' instead of stale failure text."""
        def split_responder(provider, model, prs, _req):
            if len(prs) > 1:
                return 200, {
                    "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{broken json"}]}}],
                    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20},
                }
            tid = prs[0]["ticket_id"]
            payload = json.dumps(
                {
                    "stories": [
                        {
                            "ticket_id": tid,
                            "headline": f"Recovered headline for {tid}",
                            "subhead": "",
                            "body_paragraphs": [
                                "DHAKA — Officials confirmed a Tk300 crore export credit facility across twelve industrial zones on Monday, said a press release."
                            ],
                            "statistics": [],
                            "to_check": [],
                        }
                    ]
                }
            )
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": payload}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 80},
            }

        with DeskHarness(llm_responder=split_responder) as h:
            h.config["llm_providers"]["max_retries_per_model"] = 1
            save_config(h.config)
            client = h.make_client()
            pr_texts = [
                "DHAKA: Meghna Cement Mills announced a Tk300 crore clinker grinding expansion across Narayanganj river port industrial zone today.",
                "SYLHET: Jalalabad Gas Distribution connected twelve new ceramic factories under a Tk450 crore pipeline upgrade project on Tuesday.",
            ]
            for idx, txt in enumerate(pr_texts, 1):
                doc = make_docx_bytes([txt])
                client.post("/api/stories/upload", files=[("files", (f"pr_{idx}.docx", doc, DOCX_MIME))])

            res = client.post("/api/actions/flush").json()
            self.assertEqual(res["edited"], 2)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["error"], "")

    def test_bug06_max_tokens_truncation_requeues_tail_without_retry_penalty(self) -> None:
        """MAX_TOKENS partial output saves completed head stories and finishes tail stories with retry_count == 0."""
        def trunc_responder(provider, model, prs, _req):
            first = prs[0]["ticket_id"]
            item = {
                "ticket_id": first,
                "headline": f"Clean headline for {first}",
                "subhead": "",
                "body_paragraphs": [
                    "DHAKA — Regulators approved a Tk950 crore renewable power bond for commercial banks on Tuesday, said a press release."
                ],
                "statistics": [],
                "to_check": [],
            }
            if len(prs) > 1:
                # Truncated mid-stream after completing first story object
                raw_trunc = '{"stories": [' + json.dumps(item) + ', {"ticket_id": "' + prs[1]["ticket_id"]
                return 200, {
                    "candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": raw_trunc}]}}],
                    "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 400},
                }
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps({"stories": [item]})}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 90},
            }

        with DeskHarness(llm_responder=trunc_responder) as h:
            client = h.make_client()
            ids = []
            for idx in (1, 2):
                doc = make_docx_bytes(
                    [f"DHAKA: Release {idx} covers a Tk{idx * 250} crore infrastructure bond subscription closing next Wednesday in Dhaka."]
                )
                up = client.post("/api/stories/upload", files=[("files", (f"bond_{idx}.docx", doc, DOCX_MIME))]).json()
                ids.append(up["story_id"])

            fl = client.post("/api/actions/flush").json()
            self.assertEqual(fl["edited"], 2)
            self.assertEqual(fl["failed"], 0)
            for sid in ids:
                detail = h.store.get_story_detail(sid)
                self.assertEqual(detail["status"], "READY")
                self.assertEqual(detail["retry_count"], 0)

    def test_bug07_reedit_succeeds_while_worker_lock_held_and_stop_event_wakes_cooldown(self) -> None:
        """Single-story Re-edit does not 409 when worker_lock is held, and stop_event aborts 65s cooldown instantly."""
        with DeskHarness() as h:
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Biman Bangladesh Airlines added three weekly cargo flights between Dhaka and Frankfurt starting next month."]
            )
            sid = client.post("/api/stories/upload", files=[("files", ("biman.docx", doc, DOCX_MIME))]).json()["story_id"]

            # Hold worker_lock to simulate background worker activity
            rt = client.app.state.runtime
            self.assertTrue(rt.worker_lock.acquire(blocking=False))
            try:
                re_resp = client.post(f"/api/stories/{sid}/reedit", json={"instruction": "Lead with cargo frequency."})
                self.assertEqual(re_resp.status_code, 200)
                self.assertEqual(re_resp.json()["status"], "READY")
            finally:
                rt.worker_lock.release()

            # Verify stop_event interrupts inter-slice 60s cooldown immediately after slice 1 finishes
            stop_ev = threading.Event()
            orig_default = h.llm._default_responder

            def wake_on_first_call(provider, model, prs, req):
                stop_ev.set()
                return orig_default(provider, model, prs, req)

            h.llm._responder = wake_on_first_call
            cfg = dict(h.config)
            cfg["batch_trigger"] = {**cfg["batch_trigger"], "max_prs_per_llm_call": 1, "cooldown_seconds_between_calls": 60}
            slice_texts = [
                "RAJSHAHI: Barind Multipurpose Authority commissioned twelve solar irrigation pumps worth Tk180 crore across Godagari upazila on Sunday.",
                "KHULNA: Mongla Port Authority dredged four outer-bar navigation channels under a Tk640 crore maritime upgrade contract today.",
            ]
            for idx, txt in enumerate(slice_texts, 1):
                d = make_docx_bytes([txt])
                client.post("/api/stories/upload", files=[("files", (f"slice_{idx}.docx", d, DOCX_MIME))])

            t0 = time.monotonic()
            res = run_pending_batches_if_triggered(
                config=cfg,
                secrets=load_secrets(),
                store=h.store,
                force_flush=True,
                transport=h.llm.as_httpx_transport(),
                stop_event=stop_ev,
            )
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(res["edited"], 1)

    def test_bug10_concurrent_patch_expected_revision_returns_409(self) -> None:
        """Stale expected_revision on PATCH returns HTTP 409 instead of overwriting concurrent edits."""
        with DeskHarness() as h:
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Walton Hi-Tech Industries opened a new rotary compressor research laboratory in Kaliakoir investing Tk420 crore on Wednesday."]
            )
            sid = client.post("/api/stories/upload", files=[("files", ("walton.docx", doc, DOCX_MIME))]).json()["story_id"]
            client.post("/api/actions/flush")

            initial = client.get(f"/api/stories/{sid}").json()
            rev = initial["revision"]

            p1 = client.patch(f"/api/stories/{sid}", json={"headline": "Editor A headline", "expected_revision": rev})
            self.assertEqual(p1.status_code, 200)
            self.assertEqual(p1.json()["revision"], rev + 1)

            p2 = client.patch(f"/api/stories/{sid}", json={"headline": "Editor B stale write", "expected_revision": rev})
            self.assertEqual(p2.status_code, 409)
            self.assertEqual(client.get(f"/api/stories/{sid}").json()["headline"], "Editor A headline")

    def test_bug11_imap_non_readonly_fetches_body_and_secrets_clear(self) -> None:
        """Unchecking leave_untouched_in_inbox selects rw + fetches BODY[]; empty secret strings clear saved keys."""
        with DeskHarness() as h:
            h.config["mailbox"]["leave_untouched_in_inbox"] = False
            save_config(h.config)
            doc = make_docx_bytes(
                ["DHAKA: BRAC Bank disbursed Tk1,800 crore in cottage and micro-enterprise loans across 64 districts this year."]
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="BRAC SME Disbursement",
                    message_id="<bug11@newsroom.org>",
                    attachments=[("brac.docx", doc, DOCX_MIME)],
                )
            )
            h.run_cycle(force_flush=False)
            self.assertFalse(h.mailbox.selected_readonly)
            self.assertEqual(h.mailbox.last_body_fetch_spec, "(BODY[])")

            client = h.make_client()
            cleared = client.put(
                "/api/settings",
                json={"secrets": {"OPENROUTER_API_KEY": "", "EMAIL_PASSWORD": ""}},
            )
            self.assertEqual(cleared.status_code, 200)
            sec_out = cleared.json()["secrets"]
            self.assertFalse(sec_out["openrouter_key_set"])
            self.assertFalse(sec_out["imap_password_set"])

    def test_bug12_transactional_ingest_rolls_back_on_attachment_error(self) -> None:
        """Mid-ingestion failure rolls back daily_counters, stories, and seen_emails atomically."""
        doc = make_docx_bytes(
            ["DHAKA: Summit Alliance Port handled 140,000 TEUs of export containers at Muktarpur terminal during fiscal 2026."]
        )
        with DeskHarness() as h:
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Summit Terminal",
                    message_id="<bug12@newsroom.org>",
                    attachments=[("summit.docx", doc, DOCX_MIME)],
                )
            )
            with patch.object(h.store, "add_attachment", side_effect=RuntimeError("disk/db failure")):
                h.run_cycle(force_flush=False)

            # Story and ticket counter rolled back cleanly (onlyIMAP_MSG_ERR disposition recorded by outer error handler)
            self.assertEqual(len(h.store.list_stories(view="inbox")), 0)
            tid, seq, _ = h.store.allocate_ticket_id()
            self.assertEqual(seq, 1)
            self.assertTrue(tid.endswith("-001"))

    def test_bug15_and_bug16_check_tab_ready_flags_and_schema_user_version(self) -> None:
        """READY stories with unchecked flags appear in Check until all flags are checked; user_version is set."""
        bn_docx = make_docx_bytes(
            [
                "ঢাকা: বাংলাদেশ কৃষি গবেষণা ইনস্টিটিউট উপকূলীয় অঞ্চলের জন্য নতুন লবণাক্ততা সহনশীল ধানের জাত উদ্ভাবন করেছে এবং কৃষকদের মাঝে বীজ বিতরণ শুরু করেছে।"
            ]
        )
        with DeskHarness() as h:
            client = h.make_client()
            up = client.post("/api/stories/upload", files=[("files", ("bari_bn.docx", bn_docx, DOCX_MIME))]).json()
            sid = up["story_id"]
            client.post("/api/actions/flush")

            st1 = client.get("/api/status").json()
            self.assertEqual(st1["needs_check_count"], 1)
            nc1 = client.get("/api/stories?view=needs_check").json()["items"]
            self.assertEqual([x["id"] for x in nc1], [sid])

            # Tick off flag 0 -> disappears from Check tab & count badge
            p = client.patch(f"/api/stories/{sid}", json={"checked_flags": [0]})
            self.assertEqual(p.status_code, 200)
            st2 = client.get("/api/status").json()
            self.assertEqual(st2["needs_check_count"], 0)
            nc2 = client.get("/api/stories?view=needs_check").json()["items"]
            self.assertEqual(nc2, [])

            with sqlite3.connect(str(get_paths().db_file)) as conn:
                ver = conn.execute("PRAGMA user_version;").fetchone()[0]
            self.assertEqual(ver, SCHEMA_VERSION)

    def test_active_story_claim_guards_inflight_story_and_skips_reedited_slice_items(self) -> None:
        """In-flight story claim blocks duplicate Re-edit (409) without blocking sibling stories or double-editing."""
        with DeskHarness() as h:
            client = h.make_client()
            doc_a = make_docx_bytes(
                ["DHAKA: Berger Paints commissioned a Tk310 crore eco-friendly resin plant at Mirsarai economic zone on Monday."]
            )
            doc_b = make_docx_bytes(
                ["SYLHET: LafargeHolcim clinker conveyor transported 19 lakh tonnes of limestone across Chhatak border terminal this year."]
            )
            sid_a = client.post("/api/stories/upload", files=[("files", ("berger.docx", doc_a, DOCX_MIME))]).json()["story_id"]
            sid_b = client.post("/api/stories/upload", files=[("files", ("lafarge.docx", doc_b, DOCX_MIME))]).json()["story_id"]

            rt = client.app.state.runtime
            claimed = rt.claim_stories([sid_a])
            self.assertEqual(claimed, [sid_a])
            try:
                # Same story currently in active LLM batch -> 409
                r_same = client.post(f"/api/stories/{sid_a}/reedit", json={"instruction": ""})
                self.assertEqual(r_same.status_code, 409)

                # Different story -> succeeds immediately (200) and moves sid_b to READY
                r_other = client.post(f"/api/stories/{sid_b}/reedit", json={"instruction": ""})
                self.assertEqual(r_other.status_code, 200)
                self.assertEqual(r_other.json()["status"], "READY")
            finally:
                rt.release_stories(claimed)

            # Subsequent batch flush edits only sid_a (1 LLM call, not 2)
            calls_before = len(h.llm.calls)
            fl = client.post("/api/actions/flush").json()
            self.assertEqual(fl["edited"], 1)
            self.assertEqual(len(h.llm.calls) - calls_before, 1)

    def test_patch_409_includes_current_story_payload(self) -> None:
        """HTTP 409 Conflict body includes current story snapshot so frontend can resolve without looping."""
        with DeskHarness() as h:
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Square Pharmaceuticals exported sterile injectables worth Tk540 crore to forty-two countries last fiscal year."]
            )
            sid = client.post("/api/stories/upload", files=[("files", ("square.docx", doc, DOCX_MIME))]).json()["story_id"]
            client.post("/api/actions/flush")
            rev = client.get(f"/api/stories/{sid}").json()["revision"]

            client.patch(f"/api/stories/{sid}", json={"headline": "Fresh server headline", "expected_revision": rev})
            conflict = client.patch(f"/api/stories/{sid}", json={"headline": "Stale headline", "expected_revision": rev})
            self.assertEqual(conflict.status_code, 409)
            body = conflict.json()
            self.assertIn("current", body)
            self.assertEqual(body["current"]["headline"], "Fresh server headline")
            self.assertEqual(body["current"]["revision"], rev + 1)

    def test_v1_archive_ledger_auto_import_on_first_boot(self) -> None:
        """Existing v1 state/archive_ledger.db seen_emails, counters, and fingerprints import automatically."""
        sample_text = "DHAKA: Legacy v1 story covering Tk880 crore railway bridge inauguration over Teesta river."
        norm_sha = sha256_text(" ".join(normalize_for_shingles(sample_text)))
        shingles = json.dumps(compute_shingles(sample_text))

        with DeskHarness() as h:
            # Remove empty v2 desk.db created by harness and seed a v1 archive_ledger.db
            db_path = get_paths().db_file
            db_path.unlink(missing_ok=True)
            v1_path = get_paths().state_dir / "archive_ledger.db"
            with sqlite3.connect(str(v1_path)) as leg:
                leg.executescript(
                    """
                    CREATE TABLE daily_counters (day_date TEXT PRIMARY KEY, last_seq INTEGER NOT NULL);
                    CREATE TABLE seen_emails (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        imap_key TEXT NOT NULL UNIQUE,
                        message_id TEXT,
                        sender TEXT NOT NULL,
                        forwarded_from TEXT,
                        subject TEXT,
                        received_at TEXT NOT NULL,
                        disposition TEXT NOT NULL,
                        pr_ticket_id TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE pr_records (
                        ticket_id TEXT PRIMARY KEY,
                        day_date TEXT NOT NULL,
                        seq_num INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        sender TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        file_sha256 TEXT,
                        norm_text_sha256 TEXT,
                        shingles_json TEXT,
                        queued_at TEXT NOT NULL,
                        packaged_at TEXT
                    );
                    """
                )
                leg.execute("INSERT INTO daily_counters VALUES ('2026-12-09', 7)")
                leg.execute(
                    "INSERT INTO seen_emails (imap_key, message_id, sender, subject, received_at, disposition, pr_ticket_id, created_at) "
                    "VALUES ('INBOX:1001:42', '<v1msg@newsroom.org>', 'editor@newsroom.org', 'Teesta Bridge', '2026-12-09T08:00:00', 'ACCEPTED', 'PR-20261209-007', '2026-12-09T08:00:00')"
                )
                leg.execute(
                    "INSERT INTO pr_records VALUES ('PR-20261209-007', '2026-12-09', 7, 'PACKAGED', 'editor@newsroom.org', 'Teesta Bridge', 'deadbeef', ?, ?, '2026-12-09T08:00:00', '2026-12-09T08:05:00')",
                    (norm_sha, shingles),
                )

            migrated_store = DeskStore(db_path)
            self.assertTrue(migrated_store.is_email_seen("INBOX:1001:42", "<v1msg@newsroom.org>"))
            _, seq, _ = migrated_store.allocate_ticket_id("2026-12-09")
            self.assertEqual(seq, 8)
            decision, _, _, _ = migrated_store.evaluate_duplication(
                file_sha256="newfilehash",
                extracted_text=sample_text,
                dedup_cfg=h.config["deduplication"],
            )
            self.assertEqual(decision.kind, "EXACT_OR_FORMAT_DUP")


if __name__ == "__main__":
    unittest.main()
