"""
tests/test_pipeline.py — Automated Offline Unit & End-to-End Pipeline Tests
===========================================================================
Verifies all core OpenDesk_Subbing requirements in isolated temporary directories
without touching live IMAP servers, live API keys, or real workspace data:

1. English-First Multi-Attachment Selection (`EN.docx` + `BN.docx` + `PR.pdf` -> picks `EN.docx`).
2. Bijoy-Only / Scanned-PDF Quarantine -> routes bundle + photos into `needs_check/`.
3. Signature-Logo Rejection vs. High-Res Press Photo Retention (`pymupdf.Pixmap`).
4. Gate 4A Cross-Format Duplicate (`A.docx` vs `C.pdf`) + Automatic Photo Rescue (`0` tokens).
5. Gate 4B Same-Event / Different-Angle (`A.docx` vs `B.docx`) -> parks `B` in
   `needs_check/RELATED_TO_001_...`, builds `<Headline>.docx` + `_clean.txt` + photos,
   AND tests retroactive Pre-Heading `CAUTION` banner injection into `A`'s `.docx`!
6. `X = 5` Count + `45m` Starvation Timeout Batch Trigger Evaluation.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import docx
try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.batch_scheduler import evaluate_batch_trigger
from pipeline.config_loader import DEFAULT_CONFIG
from pipeline.converter_extractor import extract_and_select_primary
from pipeline.ledger import ArchiveLedger
from pipeline.mail_intake import ingest_staged_email_bundle, is_valid_press_photo
from pipeline.packager import package_batch_output, stage_batch_input


def _make_docx(path: Path, paragraphs: list[str], header_text: str = "") -> Path:
    """Helper creating a real `.docx` file on disk."""
    d = docx.Document()
    if header_text:
        d.sections[0].header.paragraphs[0].text = header_text
    for p in paragraphs:
        d.add_paragraph(p)
    d.save(str(path))
    return path


def _make_pdf(path: Path, text: str) -> Path:
    """Helper creating a real selectable-text `.pdf` file via PyMuPDF."""
    pdf = pymupdf.open()
    page = pdf.new_page()
    rect = pymupdf.Rect(50, 50, 550, 780)
    page.insert_textbox(rect, text, fontsize=11)
    pdf.save(str(path))
    pdf.close()
    return path


def _make_png(path: Path, width: int, height: int, fill_rgb: tuple[int, int, int]) -> bytes:
    """Helper generating a valid PNG image of exact pixel dimensions via PyMuPDF."""
    if width >= 250 and height >= 250:
        rng = random.Random(fill_rgb[0] * 1000 + fill_rgb[1] * 100 + fill_rgb[2])
        raw_samples = rng.randbytes(width * height * 3)
        pix = pymupdf.Pixmap(pymupdf.csRGB, width, height, raw_samples, False)
    else:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
        pix.clear_with(fill_rgb[0])
    data = pix.tobytes("png")
    path.write_bytes(data)
    return data


class OpenDeskSubbingPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.unedited = self.root / "workspace" / "unedited"
        self.ready = self.root / "workspace" / "ready_for_cms"
        self.needs_check = self.root / "workspace" / "needs_check"
        self.staging_batch = self.root / "state" / ".staging"
        for d in (self.unedited, self.ready, self.needs_check, self.staging_batch):
            d.mkdir(parents=True, exist_ok=True)

        self.ledger = ArchiveLedger(self.root / "state" / "archive_ledger.db")
        self.cfg = json.loads(json.dumps(DEFAULT_CONFIG))

        # Patch workspace directory constants inside `mail_intake` and `packager`
        self._patches = [
            patch("pipeline.mail_intake.UNEDITED_DIR", self.unedited),
            patch("pipeline.mail_intake.NEEDS_CHECK_DIR", self.needs_check),
            patch("pipeline.mail_intake.PROJECT_ROOT", self.root),
            patch("pipeline.packager.READY_FOR_CMS_DIR", self.ready),
            patch("pipeline.packager.NEEDS_CHECK_DIR", self.needs_check),
            patch("pipeline.packager.STAGING_BATCH_DIR", self.staging_batch),
            patch("pipeline.packager.BATCH_IN_FILE", self.staging_batch / "batch_in.txt"),
            patch("pipeline.packager.BATCH_MANIFEST_FILE", self.staging_batch / "batch_manifest.json"),
            patch("pipeline.packager.BATCH_OUT_FILE", self.staging_batch / "batch_out.txt"),
            patch("pipeline.packager.PROJECT_ROOT", self.root),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_01_english_priority_over_bangla_and_pdf(self) -> None:
        """When 1 mail has Bangla .docx + English .pdf + English .docx, English .docx wins."""
        sdir = self.root / "s1"
        sdir.mkdir()
        bn_docx = _make_docx(
            sdir / "BN_Release.docx",
            [
                "প্রাইম ব্যাংক এবং টয়ো অটো গ্রাহকদের বিশেষ সুবিধা দিতে সমঝোতা স্মারক স্বাক্ষর করেছে। "
                "ঢাকায় অনুষ্ঠিত এই চুক্তি স্বাক্ষর অনুষ্ঠানে উভয় প্রতিষ্ঠানের ঊর্ধ্বতন কর্মকর্তারা উপস্থিত ছিলেন এবং "
                "গ্রাহকদের জন্য সহজ শর্তে গাড়ি ঋণের ঘোষণা দেওয়া হয়।"
            ],
        )
        en_pdf = _make_pdf(
            sdir / "EN_Release.pdf",
            "Prime Bank and Toyo Auto signed a memorandum of understanding in Dhaka on Tuesday "
            "to offer exclusive auto loan benefits and faster processing to retail customers across Bangladesh.",
        )
        en_docx = _make_docx(
            sdir / "EN_Release.docx",
            [
                "Prime Bank and Toyo Auto signed a memorandum of understanding in Dhaka on Tuesday "
                "to offer exclusive auto loan benefits and faster processing to retail customers across Bangladesh."
            ],
        )

        outcome = extract_and_select_primary([bn_docx, en_pdf, en_docx], prioritise_english=True)
        self.assertIsNotNone(outcome.selected)
        assert outcome.selected is not None
        self.assertEqual(outcome.selected.original_name, "EN_Release.docx")
        self.assertEqual(outcome.selected.language, "en")

    def test_02_logo_filter_rejects_icons_and_keeps_press_photos(self) -> None:
        """Tiny signature icons (<15KB / <250px) are dropped; real high-res photos pass."""
        sdir = self.root / "s2"
        sdir.mkdir()
        tiny_bytes = _make_png(sdir / "fb_icon.png", 64, 64, (20, 40, 200))
        ok_tiny, _ = is_valid_press_photo(
            filename="fb_icon.png",
            content_disposition="inline",
            content_id="<cid1>",
            payload=tiny_bytes,
            html_body='<img src="cid:cid1">',
            intake_cfg=self.cfg["intake_and_conversion"],
        )
        self.assertFalse(ok_tiny)

        real_bytes = _make_png(sdir / "signing_ceremony.png", 600, 400, (80, 120, 60))
        ok_real, _ = is_valid_press_photo(
            filename="signing_ceremony.png",
            content_disposition="attachment",
            content_id="",
            payload=real_bytes,
            html_body="",
            intake_cfg=self.cfg["intake_and_conversion"],
        )
        self.assertTrue(ok_real)

    def test_03_bijoy_quarantine_preserves_photos(self) -> None:
        """Bijoy/garbled document with no English sibling routes to `needs_check/` with its photo."""
        sdir = self.root / "s3"
        sdir.mkdir()
        garbled_text = " ".join(["Avwg evsjv‡`k †کvb †প্রস বিজ্ঞপ্তি †‡ˆ‰Š‹ŒŽ™š›œžŸ¡¢¤¥¦§"] * 12)
        bj_doc = _make_docx(sdir / "Press_Release_Legacy.docx", [garbled_text])
        photo = sdir / "event_photo.png"
        _make_png(photo, 500, 350, (10, 90, 140))

        disp = ingest_staged_email_bundle(
            imap_key="INBOX:1:10",
            message_id="<msg-bijoy@test>",
            outer_sender="editor@example.org",
            forwarded_sender=None,
            subject="Fwd: Legacy Encoded PR",
            received_at="2026-12-04T10:00:00",
            body_text="",
            doc_files=[bj_doc],
            photo_files=[photo],
            staging_dir=sdir,
            config=self.cfg,
            ledger=self.ledger,
        )
        self.assertEqual(disp, "NEEDS_CHECK")
        nc_folders = list((self.needs_check).rglob("00_WHY_FLAGGED.txt"))
        self.assertEqual(len(nc_folders), 1)
        quarantine_dir = nc_folders[0].parent
        self.assertTrue(any(p.name.endswith("event_photo.png") for p in quarantine_dir.iterdir()))

    def test_04_cross_format_dup_photo_rescue_and_retroactive_same_event_caution(self) -> None:
        """
        Full end-to-end test of `A.docx` vs `C.pdf` vs `B.docx`:
        1. User X sends `A.docx` (no photos) -> queued as `PR-...-001`.
        2. User Y sends `C.pdf` (same PR text in PDF + 1 attached photo) -> skipped as
           Gate 4A duplicate (`0` tokens), and `C.pdf`'s photo is RESCUED into `A`'s bundle!
        3. `A` is batch-edited & packaged into `ready_for_cms/.../001_<Headline>/` with
           `.docx`, `_clean.txt`, rescued photo, and `00_EMAIL_BODY_NOTE.txt`.
        4. Hours later, User Z sends `B.docx` (same event, different angle/wording) ->
           Gate 4B parks `B.docx` in `needs_check/.../RELATED_TO_001_...` AND retroactively
           prepends the `CAUTION` banner above the Headline inside `A`'s existing `.docx`!
        """
        pr_a_text = (
            "Apex Green Bank PLC and SolarGrid Bangladesh Limited signed a memorandum of understanding "
            "on 26 November 2026 in Dhaka to disburse Tk5,000 crore in low-cost rooftop solar financing "
            "across 14 industrial zones at 7 per cent interest. Managing Director Tariqul Haque said "
            "the green credit facility will support 1,200 garment factories over the next three years."
        )

        # --- 1. Ingest `A.docx` (no photos, has email body caption note) ---
        s_a = self.root / "mail_a"
        s_a.mkdir()
        a_docx = _make_docx(s_a / "A_Apex_Solar.docx", [pr_a_text])
        disp_a = ingest_staged_email_bundle(
            imap_key="INBOX:1:101",
            message_id="<msg-a@test>",
            outer_sender="bob@example.org",
            forwarded_sender=None,
            subject="Fwd: Apex Green Bank signs Tk5,000cr solar MoU",
            received_at="2026-12-04T11:00:00",
            body_text="Please see attached PR. Photo caption: Senior officials exchange MoU documents in Dhaka.",
            doc_files=[a_docx],
            photo_files=[],
            staging_dir=s_a,
            config=self.cfg,
            ledger=self.ledger,
        )
        self.assertEqual(disp_a, "ACCEPTED")
        ready_list = self.ledger.get_ready_prs()
        self.assertEqual(len(ready_list), 1)
        ticket_a = ready_list[0]["ticket_id"]

        # --- 2. Ingest `C.pdf` (same PR text in PDF + 1 high-res photo) ---
        s_c = self.root / "mail_c"
        s_c.mkdir()
        c_pdf = _make_pdf(s_c / "C_Apex_Solar_Print.pdf", f"OFFICIAL PRESS RELEASE\n\n{pr_a_text}\n\nPage 1 of 1")
        c_photo = s_c / "mou_signing_hd.png"
        _make_png(c_photo, 550, 380, (40, 140, 90))

        disp_c = ingest_staged_email_bundle(
            imap_key="INBOX:1:102",
            message_id="<msg-c@test>",
            outer_sender="editor@example.org",
            forwarded_sender=None,
            subject="Fwd: Apex Green Bank MoU PDF + Photo",
            received_at="2026-12-04T11:15:00",
            body_text="",
            doc_files=[c_pdf],
            photo_files=[c_photo],
            staging_dir=s_c,
            config=self.cfg,
            ledger=self.ledger,
        )
        self.assertEqual(disp_c, "SKIPPED_DUP")
        # Queue count MUST still be 1 (not 2!), and rescued photo must now sit inside A's photos/
        self.assertEqual(len(self.ledger.get_ready_prs()), 1)
        a_unedited_dir = Path(self.ledger.get_ready_prs()[0]["unedited_dir"])
        rescued_photos = list((a_unedited_dir / "photos").iterdir())
        self.assertEqual(len(rescued_photos), 1)

        # --- 3. Package `A` via Mock Single-Shot LLM Output ---
        _, manifest_items = stage_batch_input(self.ledger.get_ready_prs())
        mock_llm_out = (
            f"<<<OUT_START | id: 01 | ticket: {ticket_a}>>>\n"
            f"Apex Green Bank, SolarGrid sign Tk5,000 crore rooftop solar deal\n\n"
            f"DHAKA — Apex Green Bank PLC and SolarGrid Bangladesh Limited signed a memorandum of "
            f"understanding on 26 November 2026 to disburse Tk5,000 crore in rooftop solar loans "
            f"across 14 industrial zones at 7 per cent interest, said a press release.\n\n"
            f"Managing Director Tariqul Haque said the facility will cover 1,200 garment factories "
            f"over three years.\n\n"
            f"<statistics>\n"
            f"- Loan fund: Tk5,000 crore at 7 per cent interest across 14 industrial zones (Source: PR)\n"
            f"- Target beneficiaries: 1,200 garment factories over 3 years\n"
            f"</statistics>\n\n"
            f"---\n"
            f"TO CHECK / MISSING DATA & FLAGS:\n"
            f"- None: all facts, dates, and figures consistent in source.\n"
            f"<<<OUT_END | id: 01>>>\n"
        )
        pkg_ok, pkg_fail = package_batch_output(mock_llm_out, manifest_items, self.ledger)
        self.assertEqual((pkg_ok, pkg_fail), (1, 0))

        # Verify `001_Apex_Green_Bank...` folder contents in `ready_for_cms/`
        story_dirs = [p for p in self.ready.rglob("001_*") if p.is_dir()]
        self.assertEqual(len(story_dirs), 1)
        story_dir = story_dirs[0]
        docx_files = list(story_dir.glob("*.docx"))
        clean_txts = list(story_dir.glob("*_clean.txt"))
        root_photos = list(story_dir.glob("*.png"))
        self.assertEqual(len(docx_files), 1)
        self.assertEqual(len(clean_txts), 1)
        self.assertEqual(len(root_photos), 1)  # Rescued photo from C.pdf is right here!
        self.assertTrue((story_dir / "00_EMAIL_BODY_NOTE.txt").is_file())
        self.assertTrue((story_dir / "source" / "00_EMAIL_CONTEXT.txt").is_file())
        self.assertNotIn("TO CHECK", clean_txts[0].read_text(encoding="utf-8"))

        # --- 4. Hours later: `B.docx` arrives (Same Event, Rewritten Partner Angle) ---
        pr_b_text = (
            "SolarGrid Bangladesh Limited partnered with Apex Green Bank PLC in Dhaka on 26 November 2026 "
            "under a landmark MoU aimed at accelerating renewable energy adoption for 1,200 factories. "
            "Under the Tk5,000 crore green financing scheme across 14 industrial zones, borrowers will pay "
            "only 7 per cent interest, SolarGrid Chief Executive Farhana Rahman announced at the ceremony."
        )
        s_b = self.root / "mail_b"
        s_b.mkdir()
        b_docx = _make_docx(s_b / "B_SolarGrid_Angle.docx", [pr_b_text])

        disp_b = ingest_staged_email_bundle(
            imap_key="INBOX:1:103",
            message_id="<msg-b@test>",
            outer_sender="business.editor@example.org",
            forwarded_sender=None,
            subject="Fwd: SolarGrid partners with Apex Green Bank for green energy",
            received_at="2026-12-04T14:30:00",
            body_text="",
            doc_files=[b_docx],
            photo_files=[],
            staging_dir=s_b,
            config=self.cfg,
            ledger=self.ledger,
        )
        self.assertEqual(disp_b, "SAME_EVENT_CHECK")

        # Verify `B.docx` was parked in `needs_check/.../RELATED_TO_001_...`
        rel_dirs = [p for p in self.needs_check.rglob("RELATED_TO_001_*") if p.is_dir()]
        self.assertEqual(len(rel_dirs), 1)

        # Verify `A`'s `.docx` was retroactively updated with the Pre-Heading CAUTION table!
        self.assertTrue((story_dir / "00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt").is_file())
        rebuilt_doc = docx.Document(str(docx_files[0]))
        all_table_text = "\n".join(
            cell.text for tbl in rebuilt_doc.tables for row in tbl.rows for cell in row.cells
        )
        self.assertIn("CAUTION — RELATED SAME-EVENT PR IN NEEDS_CHECK", all_table_text)
        self.assertIn("B_SolarGrid_Angle.docx", all_table_text)

    def test_05_batch_trigger_x5_and_45m_timeout(self) -> None:
        """Verify batch waits below X=5 when fresh, triggers at X=5, and triggers at >=45m."""
        bt_cfg = {"batch_trigger_count": 5, "max_wait_minutes": 45, "daily_flush_times": []}
        now_iso_str = datetime.datetime.now().isoformat(timespec="seconds")

        # 3 fresh PRs (< 5, waited 0m) -> Wait
        three_fresh = [{"ticket_id": f"PR-{i}", "queued_at": now_iso_str} for i in range(3)]
        ok1, _ = evaluate_batch_trigger(three_fresh, bt_cfg)
        self.assertFalse(ok1)

        # 5 fresh PRs (>= X=5) -> Trigger!
        five_fresh = [{"ticket_id": f"PR-{i}", "queued_at": now_iso_str} for i in range(5)]
        ok2, reason2 = evaluate_batch_trigger(five_fresh, bt_cfg)
        self.assertTrue(ok2)
        self.assertIn("batch_trigger_count", reason2)

        # Only 2 PRs, but oldest arrived 47 minutes ago (>= 45m) -> Trigger!
        old_iso = (datetime.datetime.now() - datetime.timedelta(minutes=47)).isoformat(timespec="seconds")
        two_old = [{"ticket_id": "PR-OLD", "queued_at": old_iso}, {"ticket_id": "PR-NEW", "queued_at": now_iso_str}]
        ok3, reason3 = evaluate_batch_trigger(two_old, bt_cfg)
        self.assertTrue(ok3)
        self.assertIn("timeout", reason3)

    def test_06_legacy_rtf_conversion_via_libreoffice(self) -> None:
        """Verify `.rtf`/`.doc` conversion through headless LibreOffice when `soffice` is present."""
        from pipeline.converter_extractor import find_libreoffice

        if not find_libreoffice():
            self.skipTest("LibreOffice not installed on test host")

        sdir = self.root / "s6"
        sdir.mkdir()
        rtf_file = sdir / "Release_Legacy.rtf"
        rtf_content = (
            r"{\rtf1\ansi\deff0 {\fonttbl {\f0 Times New Roman;}}"
            r"\f0\fs24 Metro Rail Authority announced on Tuesday in Dhaka that daily passenger "
            r"ridership crossed 400,000 commuters in November 2026, generating Tk120 crore in "
            r"monthly fare revenue across 16 stations.\par}"
        )
        rtf_file.write_text(rtf_content, encoding="utf-8")

        outcome = extract_and_select_primary([rtf_file], prioritise_english=True)
        self.assertIsNotNone(outcome.selected)
        assert outcome.selected is not None
        self.assertTrue(outcome.selected.was_converted)
        self.assertIn("400,000", outcome.selected.extracted_text)

    def test_07_blacklist_always_overrides_whitelist_including_forwarded_headers(self) -> None:
        """Verify inner `Fwd:` sender/domain blacklist blocks forwarded spam."""
        from pipeline.mail_intake import is_blacklisted

        filt_cfg = {
            "blocked_senders": ["bad.actor@example.org"],
            "blocked_domains": ["spam-network.example.net"],
            "blocked_subject_keywords": ["rate card"],
        }
        blocked1, reason1 = is_blacklisted(
            outer_sender="editor@example.com",
            forwarded_sender="promo@sub.spam-network.example.net",
            subject="Fwd: Exciting Partnership",
            filtering_cfg=filt_cfg,
        )
        self.assertTrue(blocked1)
        self.assertIn("domain", reason1.lower())

    def test_08_config_example_matches_default_config_ssot(self) -> None:
        """Ensure `config.example.json` and `DEFAULT_CONFIG` never drift out of sync."""
        from pipeline.config_loader import validate_and_normalize_config
        from pipeline.utils import CONFIG_EXAMPLE_FILE

        example_raw = json.loads(CONFIG_EXAMPLE_FILE.read_text(encoding="utf-8"))
        normalized_example = validate_and_normalize_config(example_raw)
        normalized_default = validate_and_normalize_config(DEFAULT_CONFIG)
        self.assertEqual(normalized_example, normalized_default)

    def test_09_custom_x_and_y_in_config_json_override_defaults(self) -> None:
        """Verify custom `batch_trigger_count` (X=2) and `max_wait_minutes` (Y=0.5 / Y=3) take effect."""
        from pipeline.config_loader import ConfigManager

        custom_cfg_path = self.root / "custom_config.json"
        custom_data = json.loads(json.dumps(DEFAULT_CONFIG))
        custom_data["batch_trigger"]["batch_trigger_count"] = 2
        custom_data["batch_trigger"]["max_wait_minutes"] = 0.5
        custom_data["batch_trigger"]["daily_flush_times"] = []
        custom_cfg_path.write_text(json.dumps(custom_data), encoding="utf-8")

        mgr = ConfigManager(custom_cfg_path)
        loaded = mgr.get_config(strict=True)
        self.assertEqual(loaded["batch_trigger"]["batch_trigger_count"], 2)
        self.assertEqual(loaded["batch_trigger"]["max_wait_minutes"], 0.5)

        now_iso_str = datetime.datetime.now().isoformat(timespec="seconds")
        two_prs = [{"ticket_id": "PR-1", "queued_at": now_iso_str}, {"ticket_id": "PR-2", "queued_at": now_iso_str}]
        triggered, reason = evaluate_batch_trigger(two_prs, loaded["batch_trigger"])
        self.assertTrue(triggered)
        self.assertIn("2 >= 2", reason)

    def test_10_fail_closed_on_missing_malformed_unknown_keys_and_string_booleans(self) -> None:
        """Verify OWASP fail-closed config validation on typos, trailing commas, and string booleans."""
        from pipeline.config_loader import ConfigError, ConfigManager, validate_and_normalize_config

        # 1. Missing `config.json` fails closed
        missing_mgr = ConfigManager(self.root / "nonexistent_config.json")
        with self.assertRaises(ConfigError):
            missing_mgr.get_config(strict=True)

        # 2. Trailing comma / malformed JSON fails closed with line/col detail
        bad_json_path = self.root / "bad_syntax.json"
        bad_json_path.write_text('{"batch_trigger": {"batch_trigger_count": 2,}}', encoding="utf-8")
        with self.assertRaises(ConfigError):
            ConfigManager(bad_json_path).get_config(strict=True)

        # 3. Unknown/misspelled key (`wait_minutes` instead of `max_wait_minutes`) fails closed
        with self.assertRaises(ConfigError):
            validate_and_normalize_config({"batch_trigger": {"wait_minutes": 3}})

        # 4. String `"false"` for boolean fails closed (never coerces to True!)
        with self.assertRaises(ConfigError):
            validate_and_normalize_config({"mailbox": {"leave_untouched_in_inbox": "false"}})

        # 5. Boolean `true` passed for integer `batch_trigger_count` fails closed
        with self.assertRaises(ConfigError):
            validate_and_normalize_config({"batch_trigger": {"batch_trigger_count": True}})

        # 6. Hot-reload (`strict=False`) keeps last good config ONLY after valid initial load
        hot_path = self.root / "hot_config.json"
        hot_path.write_text(
            json.dumps({"batch_trigger": {"batch_trigger_count": 3, "max_wait_minutes": 10}}),
            encoding="utf-8",
        )
        hot_mgr = ConfigManager(hot_path)
        valid_cfg = hot_mgr.get_config(strict=True)
        self.assertEqual(valid_cfg["batch_trigger"]["batch_trigger_count"], 3)

        # Simulate broken mid-edit save on disk during `--daemon` run
        hot_path.write_text("{broken json...", encoding="utf-8")
        fallback_cfg = hot_mgr.get_config(strict=False)
        self.assertEqual(fallback_cfg["batch_trigger"]["batch_trigger_count"], 3)

    def _ingest_text_pr(
        self,
        *,
        uid: int,
        slug: str,
        subject: str,
        body: str,
        photo_name: str | None = None,
    ) -> str:
        """Helper to ingest a unique PR bundle into `workspace/unedited/`."""
        sdir = self.root / f"mail_{slug}_{uid}"
        sdir.mkdir()
        doc_path = _make_docx(sdir / f"{slug}.docx", [body])
        photos: list[Path] = []
        if photo_name:
            photo_path = sdir / photo_name
            _make_png(photo_path, 500, 350, (20 + uid % 100, 80, 120))
            photos.append(photo_path)
        disp = ingest_staged_email_bundle(
            imap_key=f"INBOX:1:{uid}",
            message_id=f"<msg-{slug}-{uid}@test>",
            outer_sender="editor@example.org",
            forwarded_sender=None,
            subject=subject,
            received_at="2026-12-08T10:00:00",
            body_text="",
            doc_files=[doc_path],
            photo_files=photos,
            staging_dir=sdir,
            config=self.cfg,
            ledger=self.ledger,
        )
        self.assertEqual(disp, "ACCEPTED")
        return self.ledger.get_ready_prs()[-1]["ticket_id"]

    def test_11_unclosed_out_start_does_not_swallow_next_story(self) -> None:
        """Unclosed <<<OUT_START>>> for story 01 must fail cleanly without swallowing story 02."""
        t1 = self._ingest_text_pr(
            uid=201,
            slug="metro_rail",
            subject="DMTCL expands Dhaka Metro Rail Line 6 schedule",
            body=(
                "Dhaka Mass Transit Company Limited announced on 18 March 2026 in Dhaka that "
                "Metro Rail Line 6 trains will run every eight minutes during peak hours across "
                "16 stations under a Tk2,400 crore operations upgrade programme."
            ),
        )
        t2 = self._ingest_text_pr(
            uid=202,
            slug="ctg_port",
            subject="Chattogram Port Authority launches automated gate",
            body=(
                "Chattogram Port Authority opened an automated container gate on 14 April 2026 "
                "under a Tk850 crore terminal modernisation project aimed at cutting truck "
                "turnaround times by 35 per cent for maritime exporters."
            ),
        )
        _, manifest_items = stage_batch_input(self.ledger.get_ready_prs())

        raw_out = (
            f"<<<OUT_START | id: 01 | ticket: {t1}>>>\n"
            f"DMTCL expands Dhaka Metro Rail peak service\n\n"
            f"DHAKA — Truncated story text for Metro Rail without closing marker\n"
            f"<<<OUT_START | id: 02 | ticket: {t2}>>>\n"
            f"Chattogram Port Authority opens automated container gate\n\n"
            f"CHATTOGRAM — Chattogram Port Authority opened an automated container gate on "
            f"14 April 2026 under a Tk850 crore modernisation project, said a press release.\n\n"
            f"---\n"
            f"TO CHECK / MISSING DATA & FLAGS:\n"
            f"- None: all facts, dates, and figures consistent in source.\n"
            f"<<<OUT_END | id: 02>>>\n"
        )
        pkg_ok, pkg_fail = package_batch_output(raw_out, manifest_items, self.ledger)
        self.assertEqual((pkg_ok, pkg_fail), (1, 1))

        clean_files = list(self.ready.rglob("*_clean.txt"))
        self.assertEqual(len(clean_files), 1)
        clean_text = clean_files[0].read_text(encoding="utf-8")
        self.assertIn("Chattogram Port Authority", clean_text)
        self.assertNotIn("Truncated story text for Metro Rail", clean_text)

        remaining = self.ledger.get_ready_prs()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["ticket_id"], t1)
        self.assertEqual(remaining[0]["retry_count"], 1)

    def test_12_duplicate_and_mismatched_ids_resolve_by_ticket_first(self) -> None:
        """Duplicate or mismatched id headers must resolve by ticket_id without shadowing."""
        t1 = self._ingest_text_pr(
            uid=211,
            slug="bpdb_sylhet",
            subject="BPDB commissions Sylhet grid substation",
            body=(
                "Bangladesh Power Development Board commissioned a 132 kV grid substation in "
                "Sylhet on 09 May 2026 at a cost of Tk320 crore to stabilise electricity supply "
                "for 95,000 industrial and household consumers."
            ),
        )
        t2 = self._ingest_text_pr(
            uid=212,
            slug="rajshahi_agri",
            subject="Grameen Telecom launches Rajshahi agritech hub",
            body=(
                "Grameen Telecom Foundation launched an agritech training hub in Rajshahi on "
                "21 June 2026 with a Tk190 crore fund to support 4,500 smallholder mango "
                "and paddy growers with cold-storage logistics."
            ),
        )
        _, manifest_items = stage_batch_input(self.ledger.get_ready_prs())

        # Subcase A: LLM emits duplicate `id: 01` on both blocks, distinguished by `ticket:`
        dup_id_out = (
            f"<<<OUT_START | id: 01 | ticket: {t1}>>>\n"
            f"BPDB commissions Tk320 crore Sylhet substation\n\n"
            f"SYLHET — Bangladesh Power Development Board commissioned a Tk320 crore grid "
            f"substation in Sylhet on 9 May 2026 for 95,000 consumers, said a press release.\n\n"
            f"---\nTO CHECK / MISSING DATA & FLAGS:\n- None.\n"
            f"<<<OUT_END | id: 01>>>\n\n"
            f"<<<OUT_START | id: 01 | ticket: {t2}>>>\n"
            f"Grameen Telecom opens Tk190 crore Rajshahi agritech hub\n\n"
            f"RAJSHAHI — Grameen Telecom Foundation launched a Tk190 crore agritech hub in "
            f"Rajshahi on 21 June 2026 for 4,500 growers, said a press release.\n\n"
            f"---\nTO CHECK / MISSING DATA & FLAGS:\n- None.\n"
            f"<<<OUT_END | id: 01>>>\n"
        )
        pkg_ok, pkg_fail = package_batch_output(dup_id_out, manifest_items, self.ledger)
        self.assertEqual((pkg_ok, pkg_fail), (2, 0))
        clean_texts = {
            p.parent.name[:3]: p.read_text(encoding="utf-8")
            for p in self.ready.rglob("*_clean.txt")
        }
        self.assertIn("Sylhet substation", clean_texts["001"])
        self.assertIn("Rajshahi agritech hub", clean_texts["002"])

        # Subcase B: Block carries `id: 01` (belongs to T3) alongside `ticket: T4` while T3 is omitted
        t3 = self._ingest_text_pr(
            uid=213,
            slug="khulna_shipyard",
            subject="Khulna Shipyard delivers coastal patrol vessel",
            body=(
                "Khulna Shipyard Limited handed over a new coastal patrol vessel on 11 July 2026 "
                "built for Tk410 crore to strengthen riverine customs enforcement across 22 "
                "southern districts."
            ),
        )
        t4 = self._ingest_text_pr(
            uid=214,
            slug="barishal_bridge",
            subject="Roads Department opens Barishal river bridge",
            body=(
                "Roads and Highways Department opened a 640-metre bridge in Barishal on "
                "19 August 2026 constructed at Tk760 crore to connect four agricultural "
                "sub-districts directly to Dhaka."
            ),
        )
        _, manifest_b = stage_batch_input(self.ledger.get_ready_prs())
        mismatched_out = (
            f"<<<OUT_START | id: 01 | ticket: {t4}>>>\n"
            f"Roads Department opens Tk760 crore Barishal bridge\n\n"
            f"BARISHAL — Roads and Highways Department opened a Tk760 crore bridge in Barishal "
            f"on 19 August 2026 linking four sub-districts, said a press release.\n\n"
            f"---\nTO CHECK / MISSING DATA & FLAGS:\n- None.\n"
            f"<<<OUT_END | id: 01>>>\n"
        )
        ok_b, fail_b = package_batch_output(mismatched_out, manifest_b, self.ledger)
        self.assertEqual((ok_b, fail_b), (1, 1))
        rem_b = self.ledger.get_ready_prs()
        self.assertEqual(len(rem_b), 1)
        self.assertEqual(rem_b[0]["ticket_id"], t3)

    def test_13_partial_batch_rerun_skips_already_packaged_and_missing_dirs(self) -> None:
        """Re-running package_batch_output skips already-PACKAGED items and missing unedited dirs."""
        import shutil

        t1 = self._ingest_text_pr(
            uid=221,
            slug="sonali_bonds",
            subject="Sonali Bank issues Tk1,200 crore green bond",
            body=(
                "Sonali Bank PLC issued a Tk1,200 crore green bond on 03 September 2026 in Dhaka "
                "at an 8.5 per cent coupon rate to finance effluent treatment upgrades across "
                "300 textile mills."
            ),
            photo_name="bond_ceremony.png",
        )
        t2 = self._ingest_text_pr(
            uid=222,
            slug="biman_cargo",
            subject="Biman Cargo adds cold-chain pharma terminal",
            body=(
                "Biman Bangladesh Airlines inaugurated a Tk540 crore cold-chain pharma cargo "
                "terminal on 15 October 2026 capable of handling 18,000 tonnes of medical "
                "exports per year."
            ),
        )
        _, manifest_items = stage_batch_input(self.ledger.get_ready_prs())

        block_t1 = (
            f"<<<OUT_START | id: 01 | ticket: {t1}>>>\n"
            f"Sonali Bank issues Tk1,200 crore green bond\n\n"
            f"DHAKA — Sonali Bank PLC issued a Tk1,200 crore green bond on 3 September 2026 "
            f"at 8.5 per cent interest for 300 textile mills, said a press release.\n\n"
            f"---\nTO CHECK / MISSING DATA & FLAGS:\n- None.\n"
            f"<<<OUT_END | id: 01>>>\n"
        )
        block_t2 = (
            f"<<<OUT_START | id: 02 | ticket: {t2}>>>\n"
            f"Biman opens Tk540 crore pharma cargo terminal\n\n"
            f"DHAKA — Biman Bangladesh Airlines opened a Tk540 crore cold-chain terminal on "
            f"15 October 2026 for 18,000 tonnes of annual exports, said a press release.\n\n"
            f"---\nTO CHECK / MISSING DATA & FLAGS:\n- None.\n"
            f"<<<OUT_END | id: 02>>>\n"
        )

        # Pass 1: only T1 succeeds; T2 is missing so staging manifest stays on disk
        ok1, fail1 = package_batch_output(block_t1, manifest_items, self.ledger)
        self.assertEqual((ok1, fail1), (1, 1))
        self.assertTrue((self.staging_batch / "batch_manifest.json").is_file())

        with self.ledger._connect() as conn:
            t1_row_before = dict(
                conn.execute("SELECT output_dir, output_docx_path FROM pr_records WHERE ticket_id = ?;", (t1,)).fetchone()
            )
        t1_dirs_before = [p for p in self.ready.rglob("001_*") if p.is_dir()]
        self.assertEqual(len(t1_dirs_before), 1)
        self.assertEqual(len(list(t1_dirs_before[0].glob("*.png"))), 1)

        # Pass 2: re-run same manifest with both T1 and T2 in output -> T1 must be skipped cleanly
        ok2, fail2 = package_batch_output(block_t1 + "\n" + block_t2, manifest_items, self.ledger)
        self.assertEqual((ok2, fail2), (1, 0))
        self.assertFalse((self.staging_batch / "batch_manifest.json").is_file())

        t1_dirs_after = [p for p in self.ready.rglob("001_*") if p.is_dir()]
        self.assertEqual(len(t1_dirs_after), 1)
        with self.ledger._connect() as conn:
            t1_row_after = dict(
                conn.execute("SELECT output_dir, output_docx_path FROM pr_records WHERE ticket_id = ?;", (t1,)).fetchone()
            )
        self.assertEqual(t1_row_before, t1_row_after)

        # Missing on-disk unedited directory must be skipped without creating an empty story folder
        t3 = self._ingest_text_pr(
            uid=223,
            slug="missing_dir",
            subject="Teletalk launches rural 5G tower pilot",
            body=(
                "Teletalk Bangladesh Limited activated a Tk280 crore rural tower pilot on "
                "22 November 2026 across 45 coastal upazilas to expand mobile broadband coverage."
            ),
        )
        _, manifest_c = stage_batch_input(self.ledger.get_ready_prs())
        shutil.rmtree(manifest_c[0]["unedited_dir"])
        block_t3 = (
            f"<<<OUT_START | id: 01 | ticket: {t3}>>>\n"
            f"Teletalk launches Tk280 crore rural tower pilot\n\n"
            f"DHAKA — Teletalk Bangladesh Limited activated a Tk280 crore rural tower pilot on "
            f"22 November 2026 across 45 coastal upazilas, said a press release.\n\n"
            f"---\nTO CHECK / MISSING DATA & FLAGS:\n- None.\n"
            f"<<<OUT_END | id: 01>>>\n"
        )
        ok3, fail3 = package_batch_output(block_t3, manifest_c, self.ledger)
        self.assertEqual((ok3, fail3), (0, 0))
        self.assertEqual([p for p in self.ready.rglob("003_*") if p.is_dir()], [])


if __name__ == "__main__":
    unittest.main()
