"""
tests/test_ledger.py — Focused Unit Tests for `pipeline/ledger.py`
==================================================================
"""

from __future__ import annotations

import datetime
import unicodedata
import unittest
from unittest.mock import patch

from pipeline.ledger import (
    compute_shingles,
    extract_event_anchors,
    shingle_containment,
)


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


if __name__ == "__main__":
    unittest.main()
