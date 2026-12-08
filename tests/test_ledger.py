"""
tests/test_ledger.py — Focused Unit Tests for `pipeline/ledger.py`
==================================================================
"""

from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3
import tempfile
import unicodedata
import unittest
from unittest.mock import patch

from pipeline.ledger import (
    ArchiveLedger,
    compute_shingles,
    extract_event_anchors,
    shingle_containment,
)
from pipeline.utils import ensure_workspace_Skeleton, use_workspace_root


class LedgerTests(unittest.TestCase):
    def test_bottom_k_shingle_containment_handles_unequal_document_lengths(self) -> None:
        short_pr = " ".join(f"word{i}" for i in range(350))
        appendix = " ".join(f"appendix{i}" for i in range(1650))
        long_pdf = f"{short_pr} {appendix}"

        s_short = compute_shingles(short_pr)
        s_long = compute_shingles(long_pdf)
        self.assertGreaterEqual(shingle_containment(s_short, s_long), 0.95)
        self.assertGreaterEqual(shingle_containment(s_long, s_short), 0.95)

        unrelated = " ".join(f"other{i}" for i in range(400))
        self.assertEqual(shingle_containment(s_short, compute_shingles(unrelated)), 0.0)

    def test_extract_event_anchors_bangla_dates_and_no_date_number_double_count(self) -> None:
        nfd_feb = unicodedata.normalize("NFD", "১৪ ফেব্রুয়ারি")
        text = (
            f"২৬ জানুয়ারি ২০২৬ এবং {nfd_feb} এবং ৫ মে তারিখে "
            "26.11.2026 ও 26 November অনুষ্ঠানে Tk 5,000 crore ঘোষণা করা হয়।"
        )
        anchors = extract_event_anchors(text)
        self.assertIn("26-01", anchors["dates"])
        self.assertIn("14-02", anchors["dates"])
        self.assertIn("05-05", anchors["dates"])
        self.assertIn("26-11", anchors["dates"])

        self.assertEqual(anchors["numbers"], ["5000"])
        self.assertNotIn("26.11", anchors["numbers"])
        self.assertNotIn("26", anchors["numbers"])

    def test_extract_event_anchors_dynamic_year_skip(self) -> None:
        class _FakeDate(datetime.date):
            @classmethod
            def today(cls) -> _FakeDate:
                return cls(2030, 6, 15)

        with patch("pipeline.ledger.datetime.date", _FakeDate):
            anchors = extract_event_anchors("Budget 2029 2030 2031 vs 2020 baseline 450 crore")
        self.assertNotIn("2029", anchors["numbers"])
        self.assertNotIn("2030", anchors["numbers"])
        self.assertNotIn("2031", anchors["numbers"])
        self.assertIn("2020", anchors["numbers"])
        self.assertIn("450", anchors["numbers"])

    def test_extract_event_anchors_preserves_distinct_banks_and_strips_starters(self) -> None:
        a = extract_event_anchors("However, Bangladesh Bank officials addressed reporters in Dhaka.")
        b = extract_event_anchors("Meanwhile, Dhaka Bank launched a scheme in Bangladesh.")
        self.assertIn("bangladesh bank", a["entities"])
        self.assertNotIn("dhaka bank", a["entities"])
        self.assertIn("dhaka bank", b["entities"])
        self.assertNotIn("bangladesh bank", b["entities"])
        self.assertNotIn("however", a["entities"])
        self.assertNotIn("meanwhile", b["entities"])
        self.assertNotIn("dhaka", a["entities"])
        self.assertNotIn("bangladesh", b["entities"])

    def test_extract_event_anchors_strips_bangla_stopwords_and_balances_scripts(self) -> None:
        latin_orgs = " ".join(f"Alpha{i:02d} Holdings{i:02d}" for i in range(65))
        text = f"{latin_orgs} এবং সোনালী ব্যাংক ও তারিখে বাণিজ্য মন্ত্রণালয়"
        anchors = extract_event_anchors(text)
        self.assertLessEqual(len(anchors["entities"]), 60)
        self.assertIn("সোনালী ব্যাংক", anchors["entities"])
        self.assertIn(unicodedata.normalize("NFC", "বাণিজ্য মন্ত্রণালয়"), anchors["entities"])
        self.assertNotIn("এবং সোনালী ব্যাংক", anchors["entities"])

    def test_norm_sha_index_gate4b_longer_lookback_and_packaged_today(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)) as paths:
                ensure_workspace_Skeleton()
                ledger = ArchiveLedger()

                with sqlite3.connect(str(paths.ledger_db_file)) as conn:
                    indexes = {
                        row[0]
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'index';"
                        ).fetchall()
                    }
                self.assertIn("idx_pr_norm_sha", indexes)

                old_day = (datetime.date.today() - datetime.timedelta(days=5)).isoformat()
                pr_a = (
                    "Apex Green Bank PLC and SolarGrid Bangladesh Limited signed a deal "
                    "on 26 November in Dhaka for Tk 5,000 crore across 14 zones at 7 per cent."
                )
                pr_b = (
                    "SolarGrid Bangladesh Limited partnered with Apex Green Bank PLC in Dhaka "
                    "on 26 November for Tk 5,000 crore across 14 zones at 7 per cent interest."
                )
                ledger.register_ready_pr(
                    ticket_id="PR-OLD-001",
                    day_date=old_day,
                    seq_num=1,
                    sender="editor@newsroom.org",
                    subject="Apex Green Bank signs deal",
                    primary_filename="A.docx",
                    detected_language="en",
                    word_count=26,
                    file_sha256="sha-old-a",
                    norm_text_sha256="norm-old-a",
                    shingles=compute_shingles(pr_a),
                    anchors=extract_event_anchors(pr_a),
                    unedited_dir=paths.unedited_dir / "PR-OLD-001",
                    saved_photos=[],
                )

                # Gate 4B still matches 5-day-old event when event lookback (7d) > shingle lookback (2d)
                decision, _, _, _ = ledger.evaluate_duplication(
                    file_sha256="sha-new-b",
                    extracted_text=pr_b,
                    dedup_cfg={
                        "shingle_lookback_days": 2,
                        "same_event_lookback_days": 7,
                        "exact_or_format_dup_threshold": 0.85,
                        "same_event_anchor_threshold": 0.55,
                    },
                )
                self.assertEqual(decision.kind, "SAME_EVENT_DIFF_ANGLE")
                self.assertEqual(decision.matched_ticket_id, "PR-OLD-001")

                # Gate 4A must NOT match the 5-day-old copy when shingle_lookback_days is 2
                decision_shingle, _, _, _ = ledger.evaluate_duplication(
                    file_sha256="sha-new-a-pdf",
                    extracted_text=pr_a,
                    dedup_cfg={
                        "shingle_lookback_days": 2,
                        "same_event_lookback_days": 2,
                        "exact_or_format_dup_threshold": 0.85,
                        "same_event_anchor_threshold": 0.55,
                    },
                )
                self.assertEqual(decision_shingle.kind, "UNIQUE")

                # PR queued 5 days ago but packaged today counts toward today's packaged_today
                ledger.mark_packaged(
                    ticket_id="PR-OLD-001",
                    output_dir=paths.ready_for_cms_dir / "2026-12-09" / "001_Apex",
                    output_docx_path=paths.ready_for_cms_dir / "2026-12-09" / "001_Apex" / "Apex.docx",
                )
                summary = ledger.get_status_summary()
                self.assertEqual(summary["packaged_today"], 1)

    def test_wal_pragma_persists_without_per_connect_reset_and_dedup_fields_populated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)) as paths:
                ensure_workspace_Skeleton()
                ledger = ArchiveLedger()

                with ledger._connect() as conn:
                    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                    fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                self.assertEqual(int(fk), 1)

                today = datetime.date.today().isoformat()
                pr_a = (
                    "Apex Green Bank PLC and SolarGrid Bangladesh Limited signed a deal "
                    "on 26 November in Dhaka for Tk 5,000 crore across 14 zones at 7 per cent."
                )
                pr_a_rewrap = f"PRESS RELEASE\n\n{pr_a}"
                pr_b = (
                    "SolarGrid Bangladesh Limited partnered with Apex Green Bank PLC in Dhaka "
                    "on 26 November for Tk 5,000 crore across 14 zones at 7 per cent interest."
                )
                u_dir = paths.unedited_dir / "PR-WAL-001"
                ledger.register_ready_pr(
                    ticket_id="PR-WAL-001",
                    day_date=today,
                    seq_num=1,
                    sender="editor@newsroom.org",
                    subject="Apex signs solar deal",
                    primary_filename="A.docx",
                    detected_language="en",
                    word_count=26,
                    file_sha256="sha-wal-a",
                    norm_text_sha256="norm-wal-a",
                    shingles=compute_shingles(pr_a),
                    anchors=extract_event_anchors(pr_a),
                    unedited_dir=u_dir,
                    saved_photos=[],
                )

                # Gate 3
                d3, _, _, _ = ledger.evaluate_duplication(
                    file_sha256="sha-wal-a",
                    extracted_text="ignored",
                    dedup_cfg={},
                )
                self.assertEqual(d3.kind, "EXACT_OR_FORMAT_DUP")
                self.assertEqual(d3.matched_ticket_id, "PR-WAL-001")
                self.assertEqual(d3.matched_seq_num, 1)
                self.assertEqual(d3.matched_unedited_dir, str(u_dir))

                # Gate 4A
                d4a, _, _, _ = ledger.evaluate_duplication(
                    file_sha256="sha-wal-c",
                    extracted_text=pr_a_rewrap,
                    dedup_cfg={},
                )
                self.assertEqual(d4a.kind, "EXACT_OR_FORMAT_DUP")
                self.assertEqual(d4a.matched_ticket_id, "PR-WAL-001")

                # Gate 4B
                d4b, _, _, _ = ledger.evaluate_duplication(
                    file_sha256="sha-wal-b",
                    extracted_text=pr_b,
                    dedup_cfg={},
                )
                self.assertEqual(d4b.kind, "SAME_EVENT_DIFF_ANGLE")
                self.assertIn("Apex signs solar deal", d4b.reason)


if __name__ == "__main__":
    unittest.main()
