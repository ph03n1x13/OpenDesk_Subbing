"""
tests/test_ledger.py — Focused Unit Tests for `pipeline/ledger.py`
==================================================================
"""

from __future__ import annotations

import unittest

from pipeline.ledger import compute_shingles, shingle_containment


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


if __name__ == "__main__":
    unittest.main()
