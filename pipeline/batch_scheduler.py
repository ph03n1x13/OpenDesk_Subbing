"""
pipeline/batch_scheduler.py — `X=5` + `45m` Batch Trigger, Slicer & Manual Hooks
================================================================================
Controls WHEN `workspace/unedited/` PR bundles are sent to the Free-Tier LLM API
and HOW backlogs are sliced safely:

1. Batch Trigger Rules (configurable in `config.json`):
   - `count(ready_prs) >= batch_trigger_count` (default `X = 5`)
   - Oldest waiting PR age `>= max_wait_minutes` (default `45` minutes — prevents
     overnight starvation when only 2 or 3 PRs arrive!)
   - Current clock hits a configured `daily_flush_times` slot (e.g. `17:00`, `21:30`)
   - Manual `--flush-now` override
2. Backlog Slicer:
   - Groups whole PRs up to `max_prs_per_llm_call` (`8`) OR `max_words_per_llm_call`
     (`5,500` words), isolating `3,000–15,000`-word PRs into solo slices so output
     tokens never truncate mid-story.
   - Sleeps `cooldown_seconds_between_calls` (`65s`) between consecutive slices so
     Free-Tier per-minute TPM/RPM limits reset cleanly.
"""

from __future__ import annotations

import datetime
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .config_loader import Secrets
from .ledger import ArchiveLedger
from .llm_client import run_single_shot_batch
from .packager import (
    BATCH_MANIFEST_FILE,
    BATCH_OUT_FILE,
    package_batch_output,
    stage_batch_input,
)
from .utils import STATE_DIR, atomic_write_text, get_paths, log_event, now_iso, today_str

FLUSH_STATE_FILE = STATE_DIR / "last_daily_flush.json"


# ---------------------------------------------------------------------------
# 1. TRIGGER EVALUATION (`X=5` COUNT OR `45m` TIMEOUT OR DAILY FLUSH)
# ---------------------------------------------------------------------------
def _find_due_daily_flush_slot(flush_times: list[str]) -> str | None:
    """
    Check (without persisting) whether current local `HH:MM` has passed a configured
    `daily_flush_times` slot within a 15-minute window that hasn't fired yet today.
    """
    if not flush_times:
        return None

    paths = get_paths()
    now = datetime.datetime.now()
    today = today_str()
    fired_today: list[str] = []
    if paths.flush_state_file.is_file():
        try:
            data = json.loads(paths.flush_state_file.read_text(encoding="utf-8"))
            if data.get("date") == today:
                fired_today = list(data.get("slots", []))
        except Exception:
            pass

    now_minutes = now.hour * 60 + now.minute
    for slot in flush_times:
        slot = slot.strip()
        if slot in fired_today or ":" not in slot:
            continue
        try:
            hh, mm = [int(x) for x in slot.split(":", 1)]
            slot_minutes = hh * 60 + mm
        except ValueError:
            continue

        # Trigger if within `[slot_minutes, slot_minutes + 15]`
        if 0 <= (now_minutes - slot_minutes) <= 15:
            return slot

    return None


def _record_daily_flush_slot(slot: str) -> None:
    """Persist `slot` as fired today in `last_daily_flush.json`."""
    paths = get_paths()
    today = today_str()
    fired_today: list[str] = []
    if paths.flush_state_file.is_file():
        try:
            data = json.loads(paths.flush_state_file.read_text(encoding="utf-8"))
            if data.get("date") == today:
                fired_today = list(data.get("slots", []))
        except Exception:
            pass
    if slot not in fired_today:
        fired_today.append(slot)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        paths.flush_state_file,
        json.dumps({"date": today, "slots": fired_today}, indent=2) + "\n",
    )


def _check_daily_flush_slot(flush_times: list[str]) -> str | None:
    """Find a due daily flush slot and mark it fired today."""
    slot = _find_due_daily_flush_slot(flush_times)
    if slot is not None:
        _record_daily_flush_slot(slot)
    return slot


def _evaluate_batch_trigger_detail(
    ready_prs: list[dict[str, Any]],
    batch_cfg: dict[str, Any],
    *,
    force_flush: bool = False,
) -> tuple[bool, str, str | None]:
    """Evaluate batch trigger conditions without mutating daily-flush state on disk."""
    count = len(ready_prs)
    if count == 0:
        return False, "No PRs waiting in workspace/unedited/", None

    if force_flush:
        return True, f"Manual --flush-now requested ({count} PR(s) waiting)", None

    trigger_x = int(batch_cfg["batch_trigger_count"])
    if count >= trigger_x:
        return True, f"Queue reached batch_trigger_count ({count} >= {trigger_x})", None

    max_wait_min = float(batch_cfg["max_wait_minutes"])
    oldest_iso = ready_prs[0]["queued_at"]
    oldest_dt = datetime.datetime.fromisoformat(oldest_iso)
    waited_min = max(0.0, (datetime.datetime.now() - oldest_dt).total_seconds() / 60.0)
    if waited_min >= max_wait_min:
        return (
            True,
            f"Oldest PR ({ready_prs[0]['ticket_id']}) waited {waited_min:.1f}m >= {max_wait_min:g}m timeout",
            None,
        )

    matched_slot = _find_due_daily_flush_slot(batch_cfg.get("daily_flush_times", []))
    if matched_slot:
        return (
            True,
            f"Scheduled daily flush time ({matched_slot}) reached with {count} waiting PR(s)",
            matched_slot,
        )

    return (
        False,
        f"Waiting for batch trigger: {count}/{trigger_x} PR(s) queued "
        f"(oldest waited {waited_min:.1f}m / {max_wait_min:g}m)",
        None,
    )


def evaluate_batch_trigger(
    ready_prs: list[dict[str, Any]],
    batch_cfg: dict[str, Any],
    *,
    force_flush: bool = False,
) -> tuple[bool, str]:
    """
    Decide whether waiting PRs in `workspace/unedited/` should be edited right now.
    Returns `(should_run, human_readable_reason)`.
    """
    should_run, reason, _ = _evaluate_batch_trigger_detail(
        ready_prs, batch_cfg, force_flush=force_flush
    )
    return should_run, reason


# ---------------------------------------------------------------------------
# 2. WHOLE-FILE BACKLOG SLICER (NEVER SPLITS A PR MID-DOCUMENT)
# ---------------------------------------------------------------------------
def build_batch_slices(
    ready_prs: list[dict[str, Any]],
    batch_cfg: dict[str, Any],
) -> list[list[dict[str, Any]]]:
    """
    Partition `ready_prs` into safe whole-PR slices:
    - Up to `max_prs_per_llm_call` (8) OR `max_words_per_llm_call` (5,500 words).
    - Oversized PRs (`>= solo_pr_word_threshold`, 3,000 words) get a solo 1-PR slice.
    """
    max_files = int(batch_cfg.get("max_prs_per_llm_call", 8))
    max_words = int(batch_cfg.get("max_words_per_llm_call", 5500))
    solo_thresh = int(batch_cfg.get("solo_pr_word_threshold", 3000))

    slices: list[list[dict[str, Any]]] = []
    current_slice: list[dict[str, Any]] = []
    current_words = 0

    for pr in ready_prs:
        words = int(pr.get("word_count") or 0)
        if words >= solo_thresh:
            if current_slice:
                slices.append(current_slice)
                current_slice = []
                current_words = 0
            slices.append([pr])
            continue

        if current_slice and (
            len(current_slice) >= max_files or (current_words + words) > max_words
        ):
            slices.append(current_slice)
            current_slice = []
            current_words = 0

        current_slice.append(pr)
        current_words += words

    if current_slice:
        slices.append(current_slice)

    return slices


def write_manual_staging_claim() -> None:
    """Record an active `/edit-prs` manual staging claim so cron/daemon yields while an editor works."""
    paths = get_paths()
    paths.staging_batch_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        paths.manual_claim_file,
        json.dumps({"claimed_at": now_iso(), "pid": os.getpid()}, indent=2) + "\n",
    )


def clear_manual_staging_claim() -> None:
    """Remove any active `/edit-prs` manual staging claim."""
    get_paths().manual_claim_file.unlink(missing_ok=True)


def is_manual_staging_active(max_age_minutes: float = 30.0) -> bool:
    """Return True if an active, unexpired `/edit-prs` batch is currently staged on disk."""
    paths = get_paths()
    if not paths.manual_claim_file.is_file() or not paths.batch_manifest_file.is_file():
        return False
    try:
        data = json.loads(paths.manual_claim_file.read_text(encoding="utf-8"))
        claimed_dt = datetime.datetime.fromisoformat(str(data["claimed_at"]))
        age_min = (datetime.datetime.now() - claimed_dt).total_seconds() / 60.0
    except Exception:
        age_min = (
            datetime.datetime.now().timestamp() - paths.manual_claim_file.stat().st_mtime
        ) / 60.0
    if 0.0 <= age_min < max_age_minutes:
        return True
    clear_manual_staging_claim()
    return False


def _prune_missing_ready_prs(
    ready_prs: list[dict[str, Any]],
    ledger: ArchiveLedger,
) -> list[dict[str, Any]]:
    """Mark any queued PR whose `unedited_dir` or `primary_extracted.txt` vanished as `NEEDS_CHECK`."""
    valid: list[dict[str, Any]] = []
    for pr_rec in ready_prs:
        u_dir = Path(pr_rec.get("unedited_dir") or "")
        extracted_file = u_dir / "primary_extracted.txt"
        if not u_dir.is_dir() or not extracted_file.is_file():
            ticket_id = str(pr_rec["ticket_id"])
            ledger.mark_needs_check_from_retry(ticket_id)
            log_event(
                "MISSING_BUNDLE",
                f"{ticket_id} unedited files missing on disk ({u_dir}); marked NEEDS_CHECK.",
                also_print=True,
            )
            continue
        valid.append(pr_rec)
    return valid


def _remaining_abort_backoff_seconds() -> float:
    """Return remaining cooldown seconds after a recent `BATCH_ABORT`, or `0.0`."""
    backoff_file = get_paths().abort_backoff_file
    if not backoff_file.is_file():
        return 0.0
    try:
        data = json.loads(backoff_file.read_text(encoding="utf-8"))
        retry_after = float(data.get("retry_after_ts", 0.0))
        return max(0.0, retry_after - time.time())
    except Exception:
        return 0.0


def _record_abort_backoff() -> float:
    """Persist exponential backoff (`300s`, `600s`, ..., capped at `3600s`) after `BATCH_ABORT`."""
    paths = get_paths()
    failures = 1
    if paths.abort_backoff_file.is_file():
        try:
            prev = json.loads(paths.abort_backoff_file.read_text(encoding="utf-8"))
            failures = int(prev.get("consecutive_failures", 0)) + 1
        except Exception:
            failures = 1
    delay_sec = float(min(3600, 300 * (2 ** (failures - 1))))
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        paths.abort_backoff_file,
        json.dumps(
            {
                "consecutive_failures": failures,
                "retry_after_ts": time.time() + delay_sec,
                "delay_seconds": delay_sec,
            },
            indent=2,
        )
        + "\n",
    )
    return delay_sec


def _clear_abort_backoff() -> None:
    """Clear persisted `BATCH_ABORT` backoff state after a successful LLM call."""
    get_paths().abort_backoff_file.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 3. AUTOMATED SINGLE-SHOT BATCH RUNNER
# ---------------------------------------------------------------------------
def run_pending_batches_if_triggered(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    ledger: ArchiveLedger,
    force_flush: bool = False,
) -> tuple[int, int]:
    """
    Check batch trigger conditions; if met, slice waiting PRs and process them
    via stateless 1-shot Free-Tier API calls. Returns `(total_packaged, total_failed)`.
    """
    if not force_flush and is_manual_staging_active():
        log_event(
            "MANUAL_CLAIM",
            "Active manual /edit-prs staging claim present; skipping automated batch run.",
            also_print=True,
        )
        return 0, 0

    if not force_flush:
        rem_sec = _remaining_abort_backoff_seconds()
        if rem_sec > 0:
            log_event(
                "BATCH_BACKOFF",
                f"Recent LLM abort backoff active ({rem_sec:.0f}s remaining); skipping automated batch.",
                also_print=True,
            )
            return 0, 0

    batch_cfg = config["batch_trigger"]
    llm_cfg = config["llm_providers"]

    ready_prs = _prune_missing_ready_prs(ledger.get_ready_prs(), ledger)
    should_run, reason, matched_slot = _evaluate_batch_trigger_detail(
        ready_prs, batch_cfg, force_flush=force_flush
    )
    if not should_run:
        log_event("BATCH_WAIT", reason, also_print=True)
        return 0, 0

    if not secrets.has_any_llm_key():
        log_event(
            "LLM_KEY_MISSING",
            f"Batch triggered ({reason}), but neither GEMINI_API_KEY nor OPENROUTER_API_KEY is set in .env!",
            also_print=True,
        )
        return 0, 0

    log_event("BATCH_START", reason, also_print=True)
    slices = build_batch_slices(ready_prs, batch_cfg)
    cooldown_sec = float(batch_cfg.get("cooldown_seconds_between_calls", 65))

    total_packaged = 0
    total_failed = 0
    slot_recorded = False

    for idx, pr_slice in enumerate(slices):
        if idx > 0 and cooldown_sec > 0:
            log_event(
                "RPM_COOLDOWN",
                f"Sleeping {cooldown_sec:.0f}s before slice {idx + 1}/{len(slices)} to respect Free-Tier RPM/TPM",
                also_print=True,
            )
            time.sleep(cooldown_sec)

        batch_prompt, manifest_items = stage_batch_input(pr_slice)
        if not manifest_items:
            continue

        total_words = sum(it["words"] for it in manifest_items)
        batch_id = f"batch_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

        result = run_single_shot_batch(
            batch_prompt,
            llm_cfg=llm_cfg,
            secrets=secrets,
        )
        ledger.record_llm_batch(
            batch_id=batch_id,
            provider=result.provider,
            model=result.model,
            pr_count=len(manifest_items),
            input_words=total_words,
            est_input_tok=result.est_input_tokens,
            est_output_tok=result.est_output_tokens,
            http_status=result.http_status,
            duration_ms=result.duration_ms,
        )

        if not result.success:
            delay_sec = _record_abort_backoff()
            log_event(
                "BATCH_ABORT",
                f"LLM batch failed ({result.error_message}); keeping PRs in workspace/unedited/ (backoff {delay_sec:.0f}s)",
                also_print=True,
            )
            total_failed += len(manifest_items)
            break

        _clear_abort_backoff()
        if matched_slot and not slot_recorded:
            _record_daily_flush_slot(matched_slot)
            slot_recorded = True

        pkg_ok, pkg_fail = package_batch_output(
            result.output_text,
            manifest_items,
            ledger,
        )
        total_packaged += pkg_ok
        total_failed += pkg_fail

    return total_packaged, total_failed


# ---------------------------------------------------------------------------
# 4. MANUAL OPENCODE TUI `/edit-prs` COMPATIBILITY HOOKS
# ---------------------------------------------------------------------------
def stage_next_slice_for_manual_agent(config: dict[str, Any], ledger: ArchiveLedger) -> int:
    """
    Used by `.opencode/commands/edit-prs.md` when a human runs `/edit-prs`
    interactively inside OpenCode TUI (`0` API tokens on file extraction).
    """
    ready_prs = _prune_missing_ready_prs(ledger.get_ready_prs(), ledger)
    if not ready_prs:
        print("STATUS: NO_PENDING_FILES")
        print("No PR bundles waiting in workspace/unedited/.")
        return 0

    slices = build_batch_slices(ready_prs, config["batch_trigger"])
    _, manifest_items = stage_batch_input(slices[0])
    if not manifest_items:
        print("STATUS: NO_VALID_FILES_IN_BATCH")
        return 0

    write_manual_staging_claim()
    remaining = max(0, len(ready_prs) - len(manifest_items))
    print("STATUS: BATCH_READY")
    print(
        f"Staged {len(manifest_items)} PR(s) ({sum(i['words'] for i in manifest_items)} words) "
        f"-> state/.staging/batch_in.txt"
    )
    print(f"Remaining queued PR bundles for subsequent batch(es): {remaining}")
    return 0


def commit_staged_slice_from_manual_agent(ledger: ArchiveLedger) -> int:
    """
    Used by `.opencode/commands/edit-prs.md` after OpenCode writes `state/.staging/batch_out.txt`.
    """
    paths = get_paths()
    if not paths.batch_manifest_file.is_file() or not paths.batch_out_file.is_file():
        print("STATUS: ERROR_MISSING_STAGING_FILES")
        return 1

    manifest_data = json.loads(paths.batch_manifest_file.read_text(encoding="utf-8"))
    manifest_items = manifest_data.get("items", [])
    raw_out = paths.batch_out_file.read_text(encoding="utf-8")

    pkg_ok, pkg_fail = package_batch_output(raw_out, manifest_items, ledger)
    remaining = len(ledger.get_ready_prs())
    if pkg_fail == 0 or remaining == 0:
        clear_manual_staging_claim()

    if pkg_fail > 0:
        print("STATUS: PARTIAL_SAVE_ERROR")
        print(f"Packaged {pkg_ok}/{len(manifest_items)} story folder(s); {pkg_fail} kept in workspace/unedited/.")
        print(f"Remaining queued PR bundles in workspace/unedited/: {remaining}")
        return 1

    print("STATUS: SAVE_COMPLETE")
    print(f"Successfully packaged {pkg_ok} story folder(s) into workspace/ready_for_cms/.")
    print(f"Remaining queued PR bundles in workspace/unedited/: {remaining}")
    return 0
