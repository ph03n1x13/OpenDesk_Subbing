"""
tests/test_mail_intake.py — Focused Unit Tests for `pipeline/mail_intake.py`
==========================================================================
"""

from __future__ import annotations

from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import random
import unittest

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.mail_intake import (
    FORWARDED_FROM_RE,
    extract_email_addr,
    is_blacklisted,
    is_valid_press_photo,
)
from tests.harness import PipelineHarness, make_docx_bytes, make_png_bytes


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


if __name__ == "__main__":
    unittest.main()
