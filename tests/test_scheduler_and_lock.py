"""
tests/test_scheduler_and_lock.py — Focused Tests for Batch Slicing, Flush Slots & ProcessLock
===============================================================================================
"""

from __future__ import annotations

import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pipeline.batch_scheduler import (
    _check_daily_flush_slot,
    build_batch_slices,
    clear_manual_staging_claim,
    is_manual_staging_active,
    run_pending_batches_if_triggered,
    write_manual_staging_claim,
)
from pipeline.config_loader import DEFAULT_CONFIG, Secrets
from pipeline.ledger import ArchiveLedger
from pipeline.utils import ProcessLock, _is_pid_alive, ensure_workspace_Skeleton, get_paths, use_workspace_root


class SchedulerAndLockTests(unittest.TestCase):
    def test_build_batch_slices_respects_caps_and_solo_threshold(self) -> None:
        cfg = {
            "max_prs_per_llm_call": 3,
            "max_words_per_llm_call": 1000,
            "solo_pr_word_threshold": 3000,
        }
        prs = [
            {"ticket_id": "PR-1", "word_count": 400},
            {"ticket_id": "PR-2", "word_count": 450},
            {"ticket_id": "PR-3", "word_count": 400},  # Exceeds 1000w combined -> new slice
            {"ticket_id": "PR-4", "word_count": 3200}, # >= solo_thresh -> isolated solo slice
            {"ticket_id": "PR-5", "word_count": 200},
            {"ticket_id": "PR-6", "word_count": 200},
            {"ticket_id": "PR-7", "word_count": 200},
            {"ticket_id": "PR-8", "word_count": 200},  # Exceeds max_prs=3 -> new slice
        ]
        slices = build_batch_slices(prs, cfg)
        grouped_ids = [[p["ticket_id"] for p in sl] for sl in slices]
        self.assertEqual(
            grouped_ids,
            [
                ["PR-1", "PR-2"],
                ["PR-3"],
                ["PR-4"],
                ["PR-5", "PR-6", "PR-7"],
                ["PR-8"],
            ],
        )

    def test_daily_flush_slot_fires_once_within_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)):
                ensure_workspace_Skeleton()
                now = datetime.datetime.now()
                # Pick a slot 2 minutes ago (same day when hour > 0, else current HH:MM)
                slot_dt = now - datetime.timedelta(minutes=2) if (now.hour > 0 or now.minute >= 2) else now
                slot_str = slot_dt.strftime("%H:%M")

                first = _check_daily_flush_slot([slot_str])
                second = _check_daily_flush_slot([slot_str])
                self.assertEqual(first, slot_str)
                self.assertIsNone(second)

    def test_process_lock_blocks_concurrent_holder_and_recovers_stale_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "state" / "pipeline.lock"

            with ProcessLock(lock_path=lock_path) as acquired1:
                self.assertTrue(acquired1)
                self.assertFalse(ProcessLock(lock_path=lock_path).acquire())
            self.assertFalse(lock_path.exists())

            # Simulate crashed process with non-existent PID
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text("99999999 2026-12-08T00:00:00\n", encoding="utf-8")
            with ProcessLock(lock_path=lock_path) as recovered:
                self.assertTrue(recovered)
                self.assertTrue(lock_path.exists())
            self.assertFalse(lock_path.exists())

    def test_manual_staging_claim_blocks_auto_batch_until_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)):
                ensure_workspace_Skeleton()
                paths = get_paths()
                paths.batch_manifest_file.write_text('{"items": []}', encoding="utf-8")
                write_manual_staging_claim()
                self.assertTrue(is_manual_staging_active())

                res = run_pending_batches_if_triggered(
                    config=DEFAULT_CONFIG,
                    secrets=Secrets("", 993, "", "", True, "gem", ""),
                    ledger=ArchiveLedger(),
                    force_flush=False,
                )
                self.assertEqual(res, (0, 0))
                clear_manual_staging_claim()
                self.assertFalse(is_manual_staging_active())

    def test_windows_pid_csv_check_avoids_substring_false_positives(self) -> None:
        fake_csv = '"python.exe","1234","Console","1","12,000 K"\n'
        with (
            patch("pipeline.utils.os.name", "nt"),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value.stdout = fake_csv
            self.assertFalse(_is_pid_alive(12))
            self.assertTrue(_is_pid_alive(1234))


if __name__ == "__main__":
    unittest.main()
