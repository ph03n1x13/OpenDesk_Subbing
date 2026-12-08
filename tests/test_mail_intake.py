"""
tests/test_mail_intake.py — Focused Unit Tests for `pipeline/mail_intake.py`
==========================================================================
"""

from __future__ import annotations

import datetime
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import random
import unittest
from unittest.mock import patch

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.mail_intake import (
    FORWARDED_FROM_RE,
    _first_fetch_payload,
    _format_imap_date,
    extract_email_addr,
    is_blacklisted,
    is_valid_press_photo,
)
from tests.harness import PipelineHarness, _FakeIMAPClient, make_docx_bytes, make_png_bytes


class MailIntakeTests(unittest.TestCase):
    def test_forwarded_from_regex_handles_display_names_commas_and_angle_brackets(self) -> None:
        bodies = [
            "---------- Forwarded message ---------\nFrom: Agency Name <pr@blocked.com>\nSubject: Press Release",
            "-----Original Message-----\nFrom: <pr@blocked.com>\nDate: Mon, 08 Dec 2026",
            "---------- Forwarded message ---------\nFrom: Doe, Jane <pr@blocked.com>\n",
        ]
        filt_cfg = {
            "blocked_senders": [],
            "blocked_domains": ["blocked.com"],
            "blocked_subject_keywords": [],
        }
        for body in bodies:
            m = FORWARDED_FROM_RE.search(body)
            self.assertIsNotNone(m)
            assert m is not None
            fwd_addr = extract_email_addr(m.group(1))
            self.assertEqual(fwd_addr, "pr@blocked.com")
            blocked, _ = is_blacklisted(
                outer_sender="editor@newsroom.org",
                forwarded_sender=fwd_addr,
                subject="Quarterly briefing",
                filtering_cfg=filt_cfg,
            )
            self.assertTrue(blocked)

    def test_rfc2047_from_header_with_comma_is_accepted_by_poll_mailbox(self) -> None:
        valid_body = (
            "Bangladesh Energy Regulatory Commission revised industrial gas and power tariff "
            "slabs on 14 May 2026 across Dhaka and Chattogram grid zones covering 240 textile "
            "mills and export factories nationwide."
        )
        raw_base = (
            b"From: =?utf-8?Q?Doe,_John?= <editor@newsroom.org>\r\n"
            b"To: intake@newsroom.org\r\n"
            b"Subject: BERC tariff update\r\n"
            b"Date: Tue, 08 Dec 2026 10:00:00 +0600\r\n"
            b"Message-ID: <rfc2047-comma@newsroom.org>\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            + valid_body.encode("utf-8")
        )

        # Verify MIME helper with attachment via standard MIMEMultipart as well
        msg = MIMEMultipart("mixed")
        msg["From"] = f"{Header('Doe, John', 'utf-8').encode()} <editor@newsroom.org>"
        msg["To"] = "intake@newsroom.org"
        msg["Subject"] = "BERC tariff update"
        msg["Date"] = "Tue, 08 Dec 2026 10:00:00 +0600"
        msg["Message-ID"] = "<rfc2047-comma-2@newsroom.org>"
        msg.attach(MIMEText(valid_body, "plain", "utf-8"))
        # Distinct body vs doc text so Gate 3 normalized-text dedup does not drop email 2
        doc_body = (
            "Chattogram Port Authority commissioned two automated gantry cranes on "
            "18 June 2026 to cut container dwell times by 30 per cent."
        )
        doc_bytes = make_docx_bytes([doc_body])

        with PipelineHarness() as h:
            h.mailbox.add_email(raw_base)
            h.receive_email(
                sender=msg["From"],
                subject="BERC tariff update 2",
                attachments=[(
                    "tariffs.docx",
                    doc_bytes,
                    "application",
                    "vnd.openxmlformats-officedocument.wordprocessingml.document",
                )],
                message_id="<rfc2047-comma-2@newsroom.org>",
            )
            h.run_cycle(force_flush=False)
            self.assertEqual(h.status()["waiting_in_unedited"], 2)

    def test_is_valid_press_photo_rejects_inline_or_empty_disp_cid_logos(self) -> None:
        # 280x280 PNG sized cleanly between 15 KB and 60 KB (partial random band + solid fill)
        rng = random.Random(42)
        noisy_band = rng.randbytes(280 * 35 * 3)
        raw_samples = noisy_band + (b"\x40\x60\x80" * (280 * 245))
        small_logo = pymupdf.Pixmap(pymupdf.csRGB, 280, 280, raw_samples, False).tobytes("png")
        self.assertGreaterEqual(len(small_logo), 15 * 1024)
        self.assertLess(len(small_logo), 60 * 1024)

        html = '<p>Regards,</p><img src="CID:LogoImg01">'
        intake_cfg = {
            "min_image_size_kb": 15,
            "min_image_width_px": 250,
            "min_image_height_px": 250,
            "skip_attachment_name_keywords": ["logo", "banner"],
        }

        ok_inline, _ = is_valid_press_photo(
            filename="sig_mark.png",
            content_disposition='inline; filename="sig_mark.png"',
            content_id="<logoimg01>",
            payload=small_logo,
            html_body=html,
            intake_cfg=intake_cfg,
        )
        self.assertFalse(ok_inline)

        ok_empty_disp, _ = is_valid_press_photo(
            filename="sig_mark2.png",
            content_disposition="",
            content_id="<logoimg01>",
            payload=small_logo,
            html_body=html,
            intake_cfg=intake_cfg,
        )
        self.assertFalse(ok_empty_disp)

        ok_attachment, _ = is_valid_press_photo(
            filename="event_photo.png",
            content_disposition='attachment; filename="event_photo.png"',
            content_id="",
            payload=small_logo,
            html_body=html,
            intake_cfg=intake_cfg,
        )
        self.assertTrue(ok_attachment)

    def test_format_imap_date_and_first_fetch_payload_skip_untagged_bytes(self) -> None:
        self.assertEqual(_format_imap_date(datetime.date(2026, 2, 5)), "05-Feb-2026")
        self.assertEqual(_format_imap_date(datetime.date(2026, 10, 12)), "12-Oct-2026")
        payload = _first_fetch_payload([b"OK [HIGHESTMODSEQ 42]", (b"1 (BODY[])", b"MIME-DATA"), b")"])
        self.assertEqual(payload, b"MIME-DATA")
        self.assertIsNone(_first_fetch_payload([b")"]))

    def test_doc_filename_with_logo_keyword_is_accepted_and_imap_search_error_logged(self) -> None:
        pr_text = (
            "Summit Logistics PLC unveiled its new corporate brand identity and port terminal "
            "logistics expansion on 12 July 2026 with Tk 900 crore investment."
        )
        with PipelineHarness() as h:
            h.receive_email(
                sender="editor@newsroom.org",
                subject="Summit Logistics unveils new logo and expansion",
                attachments=[(
                    "New_Logo_Launch_PR.docx",
                    make_docx_bytes([pr_text]),
                    "application",
                    "vnd.openxmlformats-officedocument.wordprocessingml.document",
                )],
                message_id="<doc-logo-ok@newsroom.org>",
            )
            h.run_cycle(force_flush=False)
            self.assertEqual(h.status()["waiting_in_unedited"], 1)

            orig_uid = _FakeIMAPClient.uid

            def _fail_search(client: _FakeIMAPClient, command: str, *args: object) -> tuple[str, list[object]]:
                if command.upper() == "SEARCH":
                    return "NO", [b"SEARCH temporarily unavailable"]
                return orig_uid(client, command, *args)

            with patch.object(_FakeIMAPClient, "uid", autospec=True, side_effect=_fail_search):
                h.run_cycle(force_flush=False)
            assert h.paths is not None
            self.assertIn("IMAP_SEARCH_ERR", h.paths.log_file.read_text(encoding="utf-8"))

    def test_move_folder_uses_uid_expunge_with_uidplus_and_skips_global_expunge_without_it(self) -> None:
        pr1 = (
            "Dhaka Electric Supply Company expanded smart grid metering across 18 substations "
            "on 03 August 2026 under a Tk 650 crore modernisation scheme."
        )
        pr2 = (
            "Chattogram Water Supply Authority inaugurated a desalination plant on "
            "19 August 2026 costing Tk 1,100 crore to serve 200,000 households."
        )
        # With UIDPLUS
        with PipelineHarness() as h:
            h.update_config(
                lambda c: c["mailbox"].update(
                    {"leave_untouched_in_inbox": False, "optional_move_to_folder": "Processed"}
                )
            )
            h.receive_email(
                sender="editor@newsroom.org",
                subject="DESCO expands smart grid metering",
                attachments=[("desco.docx", make_docx_bytes([pr1]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            h.run_cycle(force_flush=False)
            self.assertEqual(h.mailbox.moved_uids.get("Processed"), ["1"])
            self.assertEqual(h.mailbox.uid_expunged, ["1"])
            self.assertFalse(h.mailbox.expunged)

        # Without UIDPLUS: must NOT call global expunge()
        with PipelineHarness() as h2:
            h2.mailbox.capabilities = (b"IMAP4REV1",)
            h2.update_config(
                lambda c: c["mailbox"].update(
                    {"leave_untouched_in_inbox": False, "optional_move_to_folder": "Processed"}
                )
            )
            h2.receive_email(
                sender="editor@newsroom.org",
                subject="CWASA opens desalination plant",
                attachments=[("cwasa.docx", make_docx_bytes([pr2]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
            )
            h2.run_cycle(force_flush=False)
            self.assertEqual(h2.mailbox.moved_uids.get("Processed"), ["1"])
            self.assertEqual(h2.mailbox.uid_expunged, [])
            self.assertFalse(h2.mailbox.expunged)
            assert h2.paths is not None
            self.assertIn("IMAP_UIDPLUS_MISSING", h2.paths.log_file.read_text(encoding="utf-8"))

    def test_batched_header_peek_and_non_whitelist_caching_with_hot_add_recovery(self) -> None:
        pr1 = (
            "Rural Electrification Board energized twelve solar sub-stations on 14 September "
            "2026 costing Tk 420 crore for 80,000 rural consumers."
        )
        pr2 = (
            "Bangladesh Garment Manufacturers Association signed a safety skills agreement "
            "on 20 September 2026 covering Tk 150 crore across 60 training centres."
        )
        pr3 = (
            "Newly Whitelisted Agency issued a transport corridor update on 25 September 2026 "
            "allocating Tk 880 crore across five ferry terminals."
        )

        with PipelineHarness() as h:
            for idx in range(3):
                sender = "later@partner.org" if idx == 2 else f"noise{idx}@newsletter.invalid"
                h.receive_email(
                    sender=sender,
                    subject=f"Non-PR digest {idx}",
                    attachments=[(f"noise_{idx}.docx", make_docx_bytes([pr3]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                    message_id=f"<nonwl-{idx}@mail.invalid>",
                )
            h.receive_email(
                sender="editor@newsroom.org",
                subject="REB energizes solar sub-stations",
                attachments=[("reb.docx", make_docx_bytes([pr1]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                message_id="<wl-1@newsroom.org>",
            )
            h.receive_email(
                sender="desk@newsroom.org",
                subject="BGMEA signs skills pact",
                attachments=[("bgmea.docx", make_docx_bytes([pr2]), "application", "vnd.openxmlformats-officedocument.wordprocessingml.document")],
                message_id="<wl-2@newsroom.org>",
            )

            # Poll 1: 5 unseen emails -> 1 batched header FETCH + 2 body FETCHes
            h.run_cycle(force_flush=False)
            hdr_fetches_1 = [c for c in h.mailbox.fetch_calls if "HEADER" in c[1].upper()]
            body_fetches_1 = [c for c in h.mailbox.fetch_calls if "HEADER" not in c[1].upper()]
            self.assertEqual(len(hdr_fetches_1), 1)
            self.assertEqual(hdr_fetches_1[0][0], ["1", "2", "3", "4", "5"])
            self.assertEqual(len(body_fetches_1), 2)
            self.assertEqual(h.status()["waiting_in_unedited"], 2)

            # Poll 2 with no new mail: 0 header FETCHes and 0 body FETCHes
            h.mailbox.fetch_calls.clear()
            h.run_cycle(force_flush=False)
            self.assertEqual(h.mailbox.fetch_calls, [])

            # Hot-adding `later@partner.org` picks up its previously NON_WHITELIST UID
            h.update_config(lambda c: c["filtering"]["allowed_senders"].append("later@partner.org"))
            h.mailbox.fetch_calls.clear()
            h.run_cycle(force_flush=False)
            hdr_fetches_3 = [c for c in h.mailbox.fetch_calls if "HEADER" in c[1].upper()]
            body_fetches_3 = [c for c in h.mailbox.fetch_calls if "HEADER" not in c[1].upper()]
            self.assertEqual(len(hdr_fetches_3), 1)
            self.assertEqual(hdr_fetches_3[0][0], ["3"])
            self.assertEqual(len(body_fetches_3), 1)
            self.assertEqual(h.status()["waiting_in_unedited"], 3)


if __name__ == "__main__":
    unittest.main()
