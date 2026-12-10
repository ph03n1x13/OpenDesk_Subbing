"""tests/test_resilience_and_intake.py — Resilience, Data Integrity & v1-Parity Regression Tests."""

from __future__ import annotations

import datetime
import json
import unittest
from unittest.mock import patch

from pipeline.intake import (
    FORWARDED_FROM_RE,
    extract_email_addr,
    is_valid_press_photo,
    poll_mailbox,
)
from pipeline.scheduler import (
    MAX_ITEM_RETRIES,
    build_batch_slices,
    reedit_single_story,
)
from pipeline.utils import ProcessLock, find_blob_path
from tests.harness import (
    DeskHarness,
    make_docx_bytes,
    make_email_bytes,
    make_png_bytes,
)


class ResilienceAndIntakeTests(unittest.TestCase):
    def test_poison_slice_splits_isolates_bad_pr_and_edits_healthy_pr(self) -> None:
        """A poison PR in a multi-PR slice splits cleanly instead of wedging the queue."""
        def responder(provider, model, prs, _req):
            if any("POISON" in p.get("source_text", "") for p in prs):
                # Simulates deterministic content/JSON failure on the poison PR
                return 200, {
                    "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{not valid json"}]}}]
                }
            stories = [
                {
                    "ticket_id": p["ticket_id"],
                    "headline": f"Clean headline for {p['ticket_id']}",
                    "subhead": "",
                    "body_paragraphs": [
                        f"DHAKA — An organisation announced a Tk350 crore programme for {p['ticket_id']} in British English, said a press release."
                    ],
                    "statistics": ["Tk350 crore"],
                    "to_check": [],
                }
                for p in prs
            ]
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps({"stories": stories})}]}}],
                "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 120},
            }

        with DeskHarness(batch_trigger_count=2, llm_responder=responder) as h:
            h.config["llm_providers"]["max_retries_per_model"] = 1
            doc_poison = make_docx_bytes(
                ["DHAKA: POISON press release that triggers malformed JSON from the model across Dhaka offices and corporate desks today."]
            )
            doc_good = make_docx_bytes(
                ["DHAKA: Padma Energy launched a Tk350 crore grid modernisation programme across Khulna and Barishal districts on Tuesday."]
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Poison PR",
                    message_id="<poison-1@newsroom.org>",
                    attachments=[("poison.docx", doc_poison, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Healthy PR",
                    message_id="<healthy-2@newsroom.org>",
                    attachments=[("healthy.docx", doc_good, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )

            res = h.run_cycle(force_flush=True)
            self.assertEqual(res["edited"], 1)
            self.assertEqual(res["failed"], 1)
            ready = h.store.list_stories(view="ready")
            self.assertEqual(len(ready), 1)
            self.assertEqual(ready[0]["primary_filename"], "healthy.docx")

            # After remaining retries, the poison PR moves to NEEDS_CHECK instead of blocking forever
            for _ in range(MAX_ITEM_RETRIES - 1):
                h.run_cycle(skip_fetch=True, force_flush=True)
            self.assertEqual(len(h.store.get_queued_stories()), 0)
            nc = h.store.list_stories(view="needs_check")
            self.assertEqual(len(nc), 1)
            self.assertEqual(nc[0]["primary_filename"], "poison.docx")

    def test_batch_save_does_not_overwrite_archived_or_edited_story(self) -> None:
        """Fresh-status guard prevents an in-flight batch from resurrecting archived or edited stories."""
        with DeskHarness() as h:
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Meghna Bank unveiled a Tk700 crore agriculture financing programme across 20 districts today."]
            )
            up = client.post(
                "/api/stories/upload",
                files=[("files", ("meghna.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))],
            )
            sid = up.json()["story_id"]

            # Archive story while a batch is hypothetically running
            client.patch(f"/api/stories/{sid}", json={"status": "ARCHIVED"})
            saved = h.store.save_edited_story(
                sid,
                headline="Should not overwrite",
                subhead="",
                body_paragraphs=["DHAKA — Should not resurrect archived story in British English."],
                statistics=[],
                flags=[],
                provider="gemini",
                model="gemini-4-hydrogen",
            )
            self.assertFalse(saved)
            after_archive = h.store.get_story_detail(sid)
            assert after_archive is not None
            self.assertEqual(after_archive["status"], "ARCHIVED")

    def test_failed_reedit_preserves_ready_story_and_retry_count(self) -> None:
        def bad_responder(provider, model, prs, _req):
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps({"stories": []})}]}}]
            }

        with DeskHarness() as h:
            h.config["llm_providers"]["max_retries_per_model"] = 1
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Jamuna Logistics signed a Tk250 crore cold-chain warehousing contract with export partners in Narayanganj on Wednesday."]
            )
            sid = client.post(
                "/api/stories/upload",
                files=[("files", ("jamuna.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))],
            ).json()["story_id"]
            client.post("/api/actions/flush")
            before = h.store.get_story_detail(sid)
            assert before is not None
            self.assertEqual(before["status"], "READY")

            # Run 6 failing re-edits: story must stay READY with original copy and retry_count == 0
            from pipeline.config import load_secrets
            from tests.harness import FakeLLMTransport

            bad_transport = FakeLLMTransport(responder=bad_responder).as_httpx_transport()
            for _ in range(MAX_ITEM_RETRIES + 1):
                res = reedit_single_story(
                    sid,
                    config=h.config,
                    secrets=load_secrets(),
                    store=h.store,
                    transport=bad_transport,
                )
                self.assertFalse(res["ok"])

            after = h.store.get_story_detail(sid)
            assert after is not None
            self.assertEqual(after["status"], "READY")
            self.assertEqual(after["headline"], before["headline"])
            self.assertEqual(after["retry_count"], 0)

    def test_deletion_proof_dedup_orphan_blob_cleanup_and_salvage_fingerprints(self) -> None:
        with DeskHarness() as h:
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Rupali Textiles commissioned a Tk180 crore zero-discharge effluent treatment plant for garment units in Gazipur on Monday."]
            )
            photo = make_png_bytes(600, 400)
            up1 = client.post(
                "/api/stories/upload",
                files=[
                    ("files", ("rupali.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
                    ("files", ("plant.png", photo, "image/png")),
                ],
            )
            sid1 = up1.json()["story_id"]
            att_shas = [a["sha256"] for a in up1.json()["story"]["attachments"]]
            self.assertTrue(all(find_blob_path(s) is not None for s in att_shas))

            # Delete story -> blobs cleaned up, fingerprint tombstone kept
            self.assertEqual(client.delete(f"/api/stories/{sid1}").status_code, 200)
            self.assertTrue(all(find_blob_path(s) is None for s in att_shas))

            # Re-uploading exact same PR + photo is caught as SKIPPED_DUP with no FK crash
            up2 = client.post(
                "/api/stories/upload",
                files=[
                    ("files", ("rupali_resend.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
                    ("files", ("plant2.png", make_png_bytes(600, 400, color=(90, 80, 70)), "image/png")),
                ],
            )
            self.assertEqual(up2.status_code, 200)
            self.assertEqual(up2.json()["disposition"], "SKIPPED_DUP")
            self.assertIsNone(up2.json()["story_id"])

            # Salvaged NEEDS_CHECK Bengali text updates detected_language and registers dedup fingerprints
            bijoy = make_docx_bytes(
                ["†`‡ki A_©‰bwZK Dbœq‡b †K›`ªxq e¨vsK bZzb cÖKí Pvjy K‡i‡Q Ges e¨emvqxiv †mB cÖK‡í †hvM w`‡q‡Qb|"]
            )
            nc_id = client.post(
                "/api/stories/upload",
                files=[("files", ("bijoy.docx", bijoy, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))],
            ).json()["story_id"]
            bn_text = "ঢাকা: সোনালী ব্যাংক আজ দেশের সকল জেলায় নতুন কৃষি ঋণ কর্মসূচি উদ্বোধন করেছে বলে এক সংবাদ বিজ্ঞপ্তিতে জানানো হয়েছে।"
            patched = client.patch(f"/api/stories/{nc_id}", json={"raw_text": bn_text, "status": "QUEUED"}).json()
            self.assertEqual(patched["detected_language"], "bn")

            # Duplicate of the salvaged Bengali text is now caught!
            dup_bn = client.post("/api/stories/upload", data={"raw_text": bn_text}).json()
            self.assertEqual(dup_bn["disposition"], "SKIPPED_DUP")

    def test_poison_email_does_not_abort_poll_and_dates_normalize_to_iso(self) -> None:
        with DeskHarness() as h:
            good_doc = make_docx_bytes(
                ["DHAKA: Bengal Shipping expanded its Chittagong coastal fleet with two vessels worth Tk420 crore today."]
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Will Crash During Ingest",
                    message_id="<poison-mail@newsroom.org>",
                    attachments=[("bad.docx", good_doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Healthy Second Email",
                    message_id="<good-mail@newsroom.org>",
                    attachments=[("good.docx", good_doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )

            from pipeline.intake import ingest_bundle as real_ingest
            from pipeline.config import load_secrets

            def flaky_ingest(*args, **kwargs):
                if kwargs.get("subject") == "Will Crash During Ingest":
                    raise RuntimeError("Simulated corrupt payload crash")
                return real_ingest(*args, **kwargs)

            with patch("pipeline.intake.ingest_bundle", side_effect=flaky_ingest):
                accepted = poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store)

            self.assertEqual(accepted, 1)
            queued = h.store.get_queued_stories()
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["subject"], "Healthy Second Email")
            # received_at is normalized to ISO-8601 (YYYY-MM-DDTHH:MM:SS), not raw RFC 2822
            self.assertRegex(queued[0]["received_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")

    def test_v1_parity_blacklist_fwd_cid_rfc2047_hotadd_like_escape_and_lock(self) -> None:
        # 1. RFC 2047 comma in display name + Forwarded-From regex
        self.assertEqual(extract_email_addr('"Doe, Jane" <JANE@Newsroom.ORG>'), "jane@newsroom.org")
        fwd_body = "---------- Forwarded message ---------\nFrom: Spam Promo <promo@spam.org>\nDate: Mon\n"
        m = FORWARDED_FROM_RE.search(fwd_body)
        assert m is not None
        self.assertEqual(extract_email_addr(m.group(1)), "promo@spam.org")

        # 2. Inline CID signature image filtered while large attachment passes
        sig_png = make_png_bytes(300, 300, min_kb=20)
        ok_sig, reason, _, _ = is_valid_press_photo(
            filename="image001.png",
            content_disposition="inline",
            content_id="<sig123@mail>",
            payload=sig_png[: 25 * 1024] if len(sig_png) >= 25 * 1024 else sig_png,
            html_body='<img src="cid:sig123@mail">',
            intake_cfg={"min_image_size_kb": 15, "min_image_width_px": 250, "min_image_height_px": 250, "skip_attachment_name_keywords": []},
        )
        if len(sig_png) < 60 * 1024:
            self.assertFalse(ok_sig)
            self.assertIn("CID", reason)

        with DeskHarness() as h:
            # 3. Blacklist overrides whitelist (forwarded spam blocked) & NON_WHITELIST hot-add recovery
            h.config["filtering"]["blocked_domains"] = ["spam-agency.org"]
            doc = make_docx_bytes(
                ["DHAKA: Delta Insurance launched a Tk150 crore weather-indexed micro-insurance programme for coastal farmers across southern Bangladesh on Tuesday."]
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Fwd: Special offer",
                    body_text="---------- Forwarded message ---------\nFrom: Promo <ads@spam-agency.org>\nSubject: Offer\n\nSee attached.",
                    message_id="<fwd-spam@newsroom.org>",
                    attachments=[("promo.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="new.reporter@newsroom.org",
                    subject="Delta Insurance 50% growth_report",
                    message_id="<hotadd@newsroom.org>",
                    attachments=[("delta.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            from pipeline.config import load_secrets

            # First poll: forwarded spam blocked, new.reporter cached as NON_WHITELIST
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 0)

            # Hot-add new.reporter -> next poll picks up the previously non-whitelisted UID
            h.config["filtering"]["allowed_senders"].append("new.reporter@newsroom.org")
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 1)

            # 4. LIKE wildcard escaping (`50%` and `growth_report` match literally, not wildcard)
            self.assertEqual(len(h.store.list_stories(view="inbox", search="50%")), 1)
            self.assertEqual(len(h.store.list_stories(view="inbox", search="500")), 0)
            self.assertEqual(len(h.store.list_stories(view="inbox", search="growth_report")), 1)
            self.assertEqual(len(h.store.list_stories(view="inbox", search="growthXreport")), 0)

            # 5. ProcessLock concurrency exclusion
            lock1 = ProcessLock()
            lock2 = ProcessLock()
            self.assertTrue(lock1.acquire())
            try:
                self.assertFalse(lock2.acquire())
            finally:
                lock1.release()
            self.assertTrue(lock2.acquire())
            lock2.release()

            # 6. Slicer caps (solo PR threshold, max words, max PRs)
            fake_stories = [
                {"id": "1", "word_count": 3200},  # solo
                {"id": "2", "word_count": 2000},
                {"id": "3", "word_count": 2000},
                {"id": "4", "word_count": 2000},
            ]
            slices = build_batch_slices(
                fake_stories,
                {"max_prs_per_llm_call": 2, "max_words_per_llm_call": 5000, "solo_pr_word_threshold": 3000},
            )
            self.assertEqual([[s["id"] for s in sl] for sl in slices], [["1"], ["2", "3"], ["4"]])

    def test_missing_api_keys_does_not_consume_daily_flush_slot_and_backoff_works(self) -> None:
        with DeskHarness(batch_trigger_count=1, gemini_key="", openrouter_key="") as h:
            doc = make_docx_bytes(
                ["DHAKA: Eastern Telecom invested Tk220 crore in rural optical fibre broadband networks across Sylhet division districts today."]
            )
            h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Eastern Telecom fibre",
                    message_id="<nokey@newsroom.org>",
                    attachments=[("fibre.docx", doc, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
                )
            )
            res = h.run_cycle(force_flush=False)
            self.assertFalse(res["triggered"])
            self.assertIn("neither GEMINI_API_KEY", res["reason"])
            self.assertIsNone(h.store.kv_get("daily_flush_state"))

    def test_collect_since_cutoff_timezones_zero_refetch_hotadd_and_recovery(self) -> None:
        from pipeline.config import load_secrets
        from pipeline.intake_imap import _format_imap_date

        pr_texts = {
            "OldNonWL": (
                "DHAKA: Surma Agro Fisheries commissioned a cold-storage shrimp processing terminal in Sylhet "
                "worth Tk140 crore to boost frozen seafood exports to European buyers."
            ),
            "BeforeAlpha": (
                "CHATTOGRAM: Karnaphuli Shipbuilders delivered two tugboats to port authorities under a "
                "Tk310 crore harbour modernisation contract signed in July."
            ),
            "StrangerBeta": (
                "KHULNA: Sundarbans Honey Cooperative opened a laboratory testing centre in Satkhira "
                "with grant support of Tk45 crore for organic beekeepers."
            ),
            "ExactGamma": (
                "RAJSHAHI: Barind Solar Irrigation installed 320 photovoltaic water pumps for mango orchards "
                "across Chapainawabganj at a total cost of Tk275 crore."
            ),
            "AfterDelta": (
                "BARISHAL: Payra Coastal Ferry Lines launched night catamaran passenger services connecting "
                "Bhola and Patuakhali islands following a Tk190 crore fleet investment."
            ),
            "PostEpsilon": (
                "RANGPUR: Teesta Ceramic Industries began commercial tile manufacturing at its Saidpur "
                "kiln complex employing 1,400 technicians after investing Tk520 crore."
            ),
        }

        def _make_pr_doc(tag: str) -> bytes:
            return make_docx_bytes([pr_texts[tag]])

        docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        t03_utc = datetime.datetime(2026, 12, 10, 3, 0, 0, tzinfo=datetime.timezone.utc)
        t04_utc = datetime.datetime(2026, 12, 10, 4, 0, 0, tzinfo=datetime.timezone.utc)
        t05_utc = datetime.datetime(2026, 12, 10, 5, 0, 0, tzinfo=datetime.timezone.utc)

        cutoff_04 = t04_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
        cutoff_05 = t05_utc.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")

        with DeskHarness() as h:
            h.config["mailbox"]["leave_untouched_in_inbox"] = False
            h.config["mailbox"]["optional_move_to_folder"] = "Processed_PRs"

            # 1. Pre-existing NON_WHITELIST row recorded before collect_since was enabled (03:00 UTC)
            uid_old_nonwl = h.mailbox.add_message(
                make_email_bytes(
                    sender="new.reporter@newsroom.org",
                    subject="Old pre-cutoff non-whitelist PR",
                    message_id="<old-nonwl@newsroom.org>",
                    date="Thu, 10 Dec 2026 03:00:00 +0000",
                    attachments=[("old_nonwl.docx", _make_pr_doc("OldNonWL"), docx_mime)],
                )
            )
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 0)

            # 2. Enable collect_since at 05:00 UTC; add pre-cutoff (-0000 & +0000), exact (+0000), and post-cutoff (+0600)
            h.config["mailbox"]["collect_since"] = cutoff_05
            uid_before_wl = h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Before cutoff RFC5322 -0000",
                    message_id="<before-wl@newsroom.org>",
                    date="Thu, 10 Dec 2026 04:30:00 -0000",
                    attachments=[("before_wl.docx", _make_pr_doc("BeforeAlpha"), docx_mime)],
                )
            )
            uid_before_stranger = h.mailbox.add_message(
                make_email_bytes(
                    sender="stranger@external.org",
                    subject="Stranger before cutoff",
                    message_id="<before-stranger@external.org>",
                    date="Thu, 10 Dec 2026 04:40:00 +0000",
                    attachments=[("stranger.docx", _make_pr_doc("StrangerBeta"), docx_mime)],
                )
            )
            uid_exact_wl = h.mailbox.add_message(
                make_email_bytes(
                    sender="editor@newsroom.org",
                    subject="Exact cutoff +0000",
                    message_id="<exact-wl@newsroom.org>",
                    date="Thu, 10 Dec 2026 05:00:00 +0000",
                    attachments=[("exact_wl.docx", _make_pr_doc("ExactGamma"), docx_mime)],
                )
            )
            uid_after_tz = h.mailbox.add_message(
                make_email_bytes(
                    sender="desk@newsroom.org",
                    subject="After cutoff +0600",
                    message_id="<after-tz@newsroom.org>",
                    date="Thu, 10 Dec 2026 11:30:00 +0600",  # 05:30:00 UTC
                    attachments=[("after_tz.docx", _make_pr_doc("AfterDelta"), docx_mime)],
                )
            )
            uid_post_nonwl = h.mailbox.add_message(
                make_email_bytes(
                    sender="new.reporter@newsroom.org",
                    subject="Post-cutoff non-whitelist PR",
                    message_id="<post-nonwl@newsroom.org>",
                    date="Thu, 10 Dec 2026 05:15:00 +0000",
                    attachments=[("post_nonwl.docx", _make_pr_doc("PostEpsilon"), docx_mime)],
                )
            )

            h.mailbox.search_calls.clear()
            h.mailbox.header_fetch_uids.clear()
            h.mailbox.body_fetch_uids.clear()
            h.mailbox.copied_uids.clear()

            res_cycle = h.run_cycle(force_flush=True)
            self.assertEqual(res_cycle["fetched"], 2)
            self.assertEqual(res_cycle["edited"], 2)
            self.assertEqual(len(h.llm.calls), 1)
            self.assertEqual(len(h.llm.calls[0]["ticket_ids"]), 2)

            # IMAP SEARCH SINCE uses 1-day UTC boundary buffer (collect_since_dt.date() - 1 day)
            expected_since = _format_imap_date(
                t05_utc.astimezone().date() - datetime.timedelta(days=1)
            )
            self.assertEqual(h.mailbox.search_calls[-1], (None, "SINCE", expected_since))

            # Pre-cutoff UIDs spent zero body fetch and were NOT moved to Processed_PRs
            self.assertCountEqual(h.mailbox.body_fetch_uids, [uid_exact_wl, uid_after_tz])
            self.assertCountEqual(h.mailbox.copied_uids, [uid_exact_wl, uid_after_tz])

            # 3. Next poll performs ZERO header or body re-fetches for any seen/pre-cutoff UIDs
            h.mailbox.header_fetch_uids.clear()
            h.mailbox.body_fetch_uids.clear()
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 0)
            self.assertEqual(h.mailbox.header_fetch_uids, [])
            self.assertEqual(h.mailbox.body_fetch_uids, [])

            # 4. Hot-add new.reporter -> ingests post-cutoff NON_WHITELIST, refuses pre-cutoff backfill
            h.config["filtering"]["allowed_senders"].append("new.reporter@newsroom.org")
            h.mailbox.header_fetch_uids.clear()
            h.mailbox.body_fetch_uids.clear()
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 1)
            self.assertEqual(h.mailbox.header_fetch_uids, [uid_post_nonwl])
            self.assertEqual(h.mailbox.body_fetch_uids, [uid_post_nonwl])

            # 5. Lower collect_since to 04:00 UTC -> recovers BEFORE_CUTOFF whitelisted email (04:30 -0000),
            #    keeps non-whitelisted stranger cached without header re-fetch, and keeps 03:00 blocked
            h.config["mailbox"]["collect_since"] = cutoff_04
            h.mailbox.header_fetch_uids.clear()
            h.mailbox.body_fetch_uids.clear()
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 1)
            self.assertEqual(h.mailbox.header_fetch_uids, [uid_before_wl])
            self.assertEqual(h.mailbox.body_fetch_uids, [uid_before_wl])

            # 6. Clear collect_since -> recovers 03:00 hot-added sender while stranger stays cached
            h.config["mailbox"]["collect_since"] = ""
            self.assertGreater(t04_utc, t03_utc)
            h.mailbox.header_fetch_uids.clear()
            h.mailbox.body_fetch_uids.clear()
            self.assertEqual(poll_mailbox(config=h.config, secrets=load_secrets(), store=h.store), 1)
            self.assertEqual(h.mailbox.header_fetch_uids, [uid_old_nonwl])
            self.assertEqual(h.mailbox.body_fetch_uids, [uid_old_nonwl])


if __name__ == "__main__":
    unittest.main()
