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
                ["PR-4"],
                ["PR-3", "PR-5", "PR-6"],
                ["PR-7", "PR-8"],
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

    def test_execute_single_cycle_returns_nonzero_on_flush_failure(self) -> None:
        import json
        import run_pipeline
        from pipeline.utils import atomic_write_text

        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)) as paths:
                ensure_workspace_Skeleton()
                atomic_write_text(paths.config_file, json.dumps(DEFAULT_CONFIG))
                atomic_write_text(paths.env_file, "GEMINI_API_KEY=\nOPENROUTER_API_KEY=\n")
                with patch(
                    "pipeline.batch_scheduler.run_pending_batches_if_triggered",
                    return_value=(0, 2),
                ):
                    rc_flush = run_pipeline.execute_single_cycle(skip_fetch=True, force_flush=True)
                    rc_normal = run_pipeline.execute_single_cycle(skip_fetch=True, force_flush=False)
                self.assertEqual(rc_flush, 1)
                self.assertEqual(rc_normal, 0)

    def test_install_os_schedule_creates_logs_dir_and_prefers_pythonw_on_windows(self) -> None:
        import run_pipeline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win_py = root / ".venv" / "Scripts" / "python.exe"
            win_pyw = root / ".venv" / "Scripts" / "pythonw.exe"
            win_py.parent.mkdir(parents=True, exist_ok=True)
            win_py.write_text("", encoding="utf-8")
            win_pyw.write_text("", encoding="utf-8")
            self.assertEqual(run_pipeline._preferred_windows_python(str(win_py)), str(win_pyw))

            with (
                patch("run_pipeline.PROJECT_ROOT", root),
                patch("run_pipeline.VENV_DIR", root / ".venv"),
                patch("run_pipeline.shutil.which", return_value="/usr/bin/crontab"),
                patch("run_pipeline.subprocess.run") as mock_run,
            ):
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = ""
                rc = run_pipeline.install_os_schedule(3)
                self.assertEqual(rc, 0)
                self.assertTrue((root / "logs").is_dir())
                cron_input = mock_run.call_args_list[-1].kwargs["input"]
                self.assertIn(">/dev/null 2>>", cron_input)

    def test_daily_flush_not_consumed_when_keys_missing_and_missing_bundle_pruned(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)) as paths:
                ensure_workspace_Skeleton()
                ledger = ArchiveLedger()
                bundle_dir = paths.unedited_dir / "PR-20261209-001__test"
                bundle_dir.mkdir(parents=True, exist_ok=True)
                (bundle_dir / "primary_extracted.txt").write_text("Valid PR copy " * 10, encoding="utf-8")
                ledger.register_ready_pr(
                    ticket_id="PR-20261209-001",
                    day_date="2026-12-09",
                    seq_num=1,
                    sender="editor@newsroom.org",
                    subject="Test",
                    primary_filename="test.docx",
                    detected_language="en",
                    word_count=20,
                    file_sha256="a" * 64,
                    norm_text_sha256="b" * 64,
                    shingles=[],
                    anchors={"entities": [], "numbers": [], "dates": []},
                    unedited_dir=bundle_dir,
                    saved_photos=[],
                )

                now = datetime.datetime.now()
                slot_dt = now - datetime.timedelta(minutes=2) if (now.hour > 0 or now.minute >= 2) else now
                slot_str = slot_dt.strftime("%H:%M")
                cfg = json.loads(json.dumps(DEFAULT_CONFIG))
                cfg["batch_trigger"]["batch_trigger_count"] = 5
                cfg["batch_trigger"]["max_wait_minutes"] = 45
                cfg["batch_trigger"]["daily_flush_times"] = [slot_str]

                # Missing API key must NOT consume daily flush slot
                res_nokey = run_pending_batches_if_triggered(
                    config=cfg,
                    secrets=Secrets("", 993, "", "", True, "", ""),
                    ledger=ledger,
                )
                self.assertEqual(res_nokey, (0, 0))
                self.assertFalse(paths.flush_state_file.exists())

                # Remove on-disk bundle -> pruned cleanly to NEEDS_CHECK instead of looping
                (bundle_dir / "primary_extracted.txt").unlink()
                res_missing = run_pending_batches_if_triggered(
                    config=cfg,
                    secrets=Secrets("", 993, "", "", True, "key", ""),
                    ledger=ledger,
                )
                self.assertEqual(res_missing, (0, 0))
                self.assertEqual(ledger.get_ready_prs(), [])

    def test_abort_backoff_skips_automated_retries_until_force_flush(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            with use_workspace_root(Path(tmp)) as paths:
                ensure_workspace_Skeleton()
                ledger = ArchiveLedger()
                bundle_dir = paths.unedited_dir / "PR-20261209-001__test"
                bundle_dir.mkdir(parents=True, exist_ok=True)
                (bundle_dir / "primary_extracted.txt").write_text("Valid PR copy " * 10, encoding="utf-8")
                ledger.register_ready_pr(
                    ticket_id="PR-20261209-001",
                    day_date="2026-12-09",
                    seq_num=1,
                    sender="editor@newsroom.org",
                    subject="Test",
                    primary_filename="test.docx",
                    detected_language="en",
                    word_count=20,
                    file_sha256="a" * 64,
                    norm_text_sha256="b" * 64,
                    shingles=[],
                    anchors={"entities": [], "numbers": [], "dates": []},
                    unedited_dir=bundle_dir,
                    saved_photos=[],
                )
                cfg = json.loads(json.dumps(DEFAULT_CONFIG))
                cfg["batch_trigger"]["batch_trigger_count"] = 1
                secrets = Secrets("", 993, "", "", True, "gem", "")

                with patch("pipeline.batch_scheduler.run_single_shot_batch") as mock_llm:
                    mock_llm.return_value.success = False
                    mock_llm.return_value.provider = "gemini"
                    mock_llm.return_value.model = "gemini-2.5-flash"
                    mock_llm.return_value.est_input_tokens = 10
                    mock_llm.return_value.est_output_tokens = 0
                    mock_llm.return_value.http_status = 429
                    mock_llm.return_value.duration_ms = 50
                    mock_llm.return_value.error_message = "HTTP 429"

                    run_pending_batches_if_triggered(config=cfg, secrets=secrets, ledger=ledger)
                    self.assertTrue(paths.abort_backoff_file.is_file())
                    # Second automated run yields due to backoff without calling LLM again
                    run_pending_batches_if_triggered(config=cfg, secrets=secrets, ledger=ledger)
                    self.assertEqual(mock_llm.call_count, 1)

    def test_ensure_venv_for_runtime_prefers_venv_when_present(self) -> None:
        import run_pipeline

        with tempfile.TemporaryDirectory() as tmp:
            venv_dir = Path(tmp) / ".venv"
            vpy = venv_dir / "bin" / "python"
            vpy.parent.mkdir(parents=True, exist_ok=True)
            vpy.write_text("#!/bin/sh\n", encoding="utf-8")

            with (
                patch.object(run_pipeline, "VENV_DIR", venv_dir),
                patch.object(run_pipeline, "_venv_python_path", return_value=vpy),
                patch.object(run_pipeline, "_has_required_packages", return_value=True),
                patch.object(run_pipeline.sys, "prefix", "/usr"),
                patch.object(run_pipeline.subprocess, "run", return_value=type("_R", (), {"returncode": 0})()) as mock_run,
            ):
                with self.assertRaises(SystemExit) as ctx:
                    run_pipeline.ensure_venv_for_runtime()
                self.assertEqual(ctx.exception.code, 0)
                mock_run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
