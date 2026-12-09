"""tests/test_dedup.py — Unit tests for bottom-k shingles and English/Bengali event anchors."""

from __future__ import annotations

import unittest

from pipeline.dedup import (
    compute_anchor_overlap,
    compute_shingles,
    extract_event_anchors,
    shingle_containment,
)


class DedupTests(unittest.TestCase):
    def test_bottom_k_shingle_containment_is_unbiased_on_subset_text(self) -> None:
        base_words = [f"token{i}" for i in range(600)]
        short_doc = " ".join(base_words[:120])
        long_doc = " ".join(base_words)

        s_short = compute_shingles(short_doc, k=4)
        s_long = compute_shingles(long_doc, k=4)
        score = shingle_containment(s_short, s_long)
        self.assertGreaterEqual(score, 0.95)

    def test_bangla_digits_and_dates_match_english_anchors(self) -> None:
        en_text = (
            "Apex Green Bank and SolarGrid Ltd signed a Tk5,000 crore solar MoU on 26 November in Dhaka."
        )
        bn_text = (
            "এপেক্স গ্রিন ব্যাংক ও সোলারগ্রিড লিমিটেড ২৬ নভেম্বর ৫,০০০ কোটি টাকার চুক্তি স্বাক্ষর করেছে।"
        )
        anc_en = extract_event_anchors(en_text)
        anc_bn = extract_event_anchors(bn_text)
        self.assertIn("5000", anc_en["numbers"])
        self.assertIn("5000", anc_bn["numbers"])
        self.assertIn("26-11", anc_en["dates"])
        self.assertIn("26-11", anc_bn["dates"])

    def test_same_event_different_angle_scores_above_threshold(self) -> None:
        pr_a = (
            "Apex Green Bank and SolarGrid Ltd signed a Tk5,000 crore rooftop solar MoU "
            "at Pan Pacific Sonargaon on 26 November to fund 120 factories."
        )
        pr_b = (
            "SolarGrid Ltd partnered with Apex Green Bank on 26 November under a Tk5,000 crore "
            "facility aimed at cutting textile energy bills across 120 factories."
        )
        score, shared = compute_anchor_overlap(
            extract_event_anchors(pr_a), extract_event_anchors(pr_b)
        )
        self.assertGreaterEqual(shared, 2)
        self.assertGreaterEqual(score, 0.55)

    def test_unrelated_stories_do_not_false_trigger_on_bangladesh_dhaka(self) -> None:
        pr_1 = "Bangladesh and Dhaka saw rainfall of 45mm on 14 July according to meteorologists."
        pr_2 = "Bangladesh and Dhaka hosted a 45-team chess tournament on 14 July at the stadium."
        score, shared = compute_anchor_overlap(
            extract_event_anchors(pr_1), extract_event_anchors(pr_2)
        )
        self.assertEqual(shared, 0)
        self.assertEqual(score, 0.0)


if __name__ == "__main__":
    unittest.main()
