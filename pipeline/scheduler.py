"""
pipeline/scheduler.py — Batch Trigger, Slicer, Cycle Runner & Single Re-edit
============================================================================
All operational state (`daily_flush_state`, `llm_abort_backoff`) lives in
SQLite `kv_state` — zero JSON sidecar files.
"""

from __future__ import annotations

from collections import deque
import datetime
import threading
import time
from typing import Any, Callable
import uuid

import httpx

from .config import Secrets
from .intake import poll_mailbox
from .llm_client import LLMCallResult, run_structured_batch
from .store import DeskStore
from .utils import log_event, today_str

MAX_ITEM_RETRIES = 5
MIN_EDITED_WORDS = 12


# ---------------------------------------------------------------------------
# 1. DAILY FLUSH SLOTS & ABORT BACKOFF (SQLITE KV_STATE)
# ---------------------------------------------------------------------------
def _find_due_daily_flush_slot(store: DeskStore, flush_times: list[str]) -> str | None:
    if not flush_times:
        return None
    now = datetime.datetime.now()
    today = today_str()
    state = store.kv_get("daily_flush_state", {})
    fired_today = list(state.get("slots", [])) if state.get("date") == today else []

    now_min = now.hour * 60 + now.minute
    for raw_slot in flush_times:
        slot = raw_slot.strip()
        if slot in fired_today or ":" not in slot:
            continue
        try:
            hh, mm = [int(x) for x in slot.split(":", 1)]
            slot_min = hh * 60 + mm
        except ValueError:
            continue
        if 0 <= (now_min - slot_min) <= 15:
            return slot
    return None


def _record_daily_flush_slot(store: DeskStore, slot: str) -> None:
    today = today_str()
    state = store.kv_get("daily_flush_state", {})
    fired_today = list(state.get("slots", [])) if state.get("date") == today else []
    if slot not in fired_today:
        fired_today.append(slot)
    store.kv_set("daily_flush_state", {"date": today, "slots": fired_today})


def _remaining_abort_backoff_seconds(store: DeskStore) -> float:
    state = store.kv_get("llm_abort_backoff")
    if not isinstance(state, dict):
        return 0.0
    retry_after = float(state.get("retry_after_ts", 0.0))
    return max(0.0, retry_after - time.time())


def _record_abort_backoff(store: DeskStore) -> float:
    prev = store.kv_get("llm_abort_backoff") or {}
    failures = int(prev.get("consecutive_failures", 0)) + 1
    delay_sec = float(min(3600, 300 * (2 ** (failures - 1))))
    store.kv_set(
        "llm_abort_backoff",
        {
            "consecutive_failures": failures,
            "retry_after_ts": time.time() + delay_sec,
            "delay_seconds": delay_sec,
        },
    )
    return delay_sec


def _clear_abort_backoff(store: DeskStore) -> None:
    store.kv_delete("llm_abort_backoff")


# ---------------------------------------------------------------------------
# 2. BATCH TRIGGER & WHOLE-PR SLICER
# ---------------------------------------------------------------------------
def evaluate_batch_trigger(
    queued_stories: list[dict[str, Any]],
    batch_cfg: dict[str, Any],
    store: DeskStore,
    *,
    force_flush: bool = False,
) -> tuple[bool, str, str | None]:
    count = len(queued_stories)
    if count == 0:
        return False, "No PRs waiting in queue", None
    if force_flush:
        return True, f"Manual flush requested ({count} PR(s) waiting)", None

    trigger_x = int(batch_cfg["batch_trigger_count"])
    if count >= trigger_x:
        return True, f"Queue reached batch_trigger_count ({count} >= {trigger_x})", None

    max_wait_min = float(batch_cfg["max_wait_minutes"])
    oldest_dt = datetime.datetime.fromisoformat(queued_stories[0]["created_at"])
    waited_min = max(0.0, (datetime.datetime.now() - oldest_dt).total_seconds() / 60.0)
    if waited_min >= max_wait_min:
        return (
            True,
            f"Oldest PR ({queued_stories[0]['id']}) waited {waited_min:.1f}m >= {max_wait_min:g}m",
            None,
        )

    matched_slot = _find_due_daily_flush_slot(store, batch_cfg.get("daily_flush_times", []))
    if matched_slot:
        return (
            True,
            f"Scheduled daily flush ({matched_slot}) reached with {count} waiting PR(s)",
            matched_slot,
        )

    return (
        False,
        f"Waiting: {count}/{trigger_x} PR(s) queued (oldest {waited_min:.1f}m / {max_wait_min:g}m)",
        None,
    )


def build_batch_slices(
    queued_stories: list[dict[str, Any]],
    batch_cfg: dict[str, Any],
) -> list[list[dict[str, Any]]]:
    max_files = int(batch_cfg.get("max_prs_per_llm_call", 8))
    max_words = int(batch_cfg.get("max_words_per_llm_call", 5500))
    solo_thresh = int(batch_cfg.get("solo_pr_word_threshold", 3000))

    slices: list[list[dict[str, Any]]] = []
    current_slice: list[dict[str, Any]] = []
    current_words = 0

    for st in queued_stories:
        words = int(st.get("word_count") or 0)
        if words >= solo_thresh:
            slices.append([st])
            continue
        if current_slice and (
            len(current_slice) >= max_files or (current_words + words) > max_words
        ):
            slices.append(current_slice)
            current_slice = []
            current_words = 0
        current_slice.append(st)
        current_words += words

    if current_slice:
        slices.append(current_slice)
    return slices


# ---------------------------------------------------------------------------
# 3. BATCH RESULT COMMIT & RUNNERS
# ---------------------------------------------------------------------------
def _is_content_or_parse_failure(result: LLMCallResult) -> bool:
    """Distinguish per-slice content/schema/truncation failures from provider-wide outages."""
    if result.truncated:
        return True
    if result.http_status in (401, 403, 429, 500, 502, 503, 504):
        return False
    if result.http_status in (200, 400, 422):
        return True
    msg = (result.error_message or "").lower()
    return any(
        tok in msg
        for tok in (
            "json",
            "parse",
            "validation",
            "blocked",
            "empty",
            "zero story",
            "matched 0",
            "truncated",
        )
    )


def _is_valid_edited_item(edited: Any) -> bool:
    if edited is None or not edited.headline.strip():
        return False
    return sum(len(p.split()) for p in edited.body_paragraphs) >= MIN_EDITED_WORDS


def _apply_batch_results(
    result: LLMCallResult,
    slice_stories: list[dict[str, Any]],
    store: DeskStore,
) -> tuple[int, int, list[dict[str, Any]]]:
    ok_count = 0
    fail_count = 0
    deferred: list[dict[str, Any]] = []
    defer_unreached = result.truncated and any(
        _is_valid_edited_item(result.stories_by_ticket.get(st["id"])) for st in slice_stories
    )

    for st in slice_stories:
        story_id = st["id"]
        edited = result.stories_by_ticket.get(story_id)
        if not _is_valid_edited_item(edited):
            if defer_unreached:
                deferred.append(st)
                continue
            fail_count += 1
            retries = store.increment_retry(story_id)
            log_event(
                "EDIT_MISS",
                f"{story_id} missing/short in LLM JSON output (retry {retries}/{MAX_ITEM_RETRIES})",
                also_print=True,
            )
            if retries >= MAX_ITEM_RETRIES:
                reason = f"Failed LLM structured edit {MAX_ITEM_RETRIES} times; review raw source."
                store.mark_needs_check(story_id, reason)
                store.log_activity("NEEDS_CHECK", f"{story_id}: {reason}", story_id=story_id)
            continue

        assert edited is not None
        clean_paras = [p.strip() for p in edited.body_paragraphs if p.strip()]
        clean_stats = [s.strip() for s in edited.statistics if s.strip()]
        clean_flags = [f.strip() for f in edited.to_check if f.strip()]

        saved = store.save_edited_story(
            story_id,
            headline=edited.headline.strip(),
            subhead=edited.subhead.strip(),
            body_paragraphs=clean_paras,
            statistics=clean_stats,
            flags=clean_flags,
            provider=result.provider,
            model=result.model,
            expected_status="QUEUED",
            expected_updated_at=st.get("updated_at"),
            force_overwrite=False,
        )
        if not saved:
            log_event(
                "STORY_SKIP_MODIFIED",
                f"{story_id} was modified/archived while batch ran; skipping overwrite",
                also_print=True,
            )
            continue

        store.log_activity(
            "STORY_READY",
            f"{story_id} edited via {result.provider}/{result.model}: {edited.headline.strip()[:80]}",
            story_id=story_id,
        )
        log_event("STORY_READY", f"{story_id} -> {edited.headline.strip()[:80]}", also_print=True)
        ok_count += 1

    return ok_count, fail_count, deferred


def _refresh_queued_slice(store: DeskStore, pr_slice: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-read fresh `QUEUED` rows so stories edited, deleted, or promoted mid-cooldown are skipped."""
    fresh_by_id = {st["id"]: st for st in store.get_queued_stories()}
    return [fresh_by_id[st["id"]] for st in pr_slice if st["id"] in fresh_by_id]


def run_pending_batches_if_triggered(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    store: DeskStore,
    force_flush: bool = False,
    transport: httpx.BaseTransport | None = None,
    stop_event: threading.Event | None = None,
    claim_stories_fn: Callable[[list[str]], list[str]] | None = None,
    release_stories_fn: Callable[[list[str]], None] | None = None,
) -> dict[str, Any]:
    if not force_flush:
        rem_sec = _remaining_abort_backoff_seconds(store)
        if rem_sec > 0:
            msg = f"Recent LLM abort backoff active ({rem_sec:.0f}s remaining)."
            log_event("BATCH_BACKOFF", msg, also_print=True)
            return {"triggered": False, "edited": 0, "failed": 0, "reason": msg}

    batch_cfg = config["batch_trigger"]
    llm_cfg = config["llm_providers"]
    queued = store.get_queued_stories()

    should_run, reason, matched_slot = evaluate_batch_trigger(
        queued, batch_cfg, store, force_flush=force_flush
    )
    if not should_run:
        log_event("BATCH_WAIT", reason, also_print=True)
        return {"triggered": False, "edited": 0, "failed": 0, "reason": reason}

    if not secrets.has_any_llm_key():
        msg = "Batch triggered, but neither GEMINI_API_KEY nor OPENROUTER_API_KEY is configured."
        log_event("LLM_KEY_MISSING", msg, also_print=True)
        store.log_activity("LLM_KEY_MISSING", msg)
        return {"triggered": False, "edited": 0, "failed": len(queued), "reason": msg}

    log_event("BATCH_START", reason, also_print=True)
    pending_slices: deque[list[dict[str, Any]]] = deque(build_batch_slices(queued, batch_cfg))
    cooldown_sec = float(batch_cfg.get("cooldown_seconds_between_calls", 65))

    total_edited = 0
    total_failed = 0
    slot_recorded = False
    last_error = ""
    call_idx = 0

    while pending_slices:
        if stop_event is not None and stop_event.is_set():
            break
        pr_slice = _refresh_queued_slice(store, pending_slices.popleft())
        if not pr_slice:
            continue
        if call_idx > 0 and cooldown_sec > 0:
            log_event(
                "RPM_COOLDOWN",
                f"Sleeping {cooldown_sec:.0f}s before next slice ({len(pending_slices) + 1} remaining)",
                also_print=True,
            )
            if stop_event is not None:
                if stop_event.wait(cooldown_sec):
                    break
            else:
                time.sleep(cooldown_sec)
            pr_slice = _refresh_queued_slice(store, pr_slice)
            if not pr_slice:
                continue

        claimed_ids: list[str] = []
        if claim_stories_fn is not None:
            claimed_ids = claim_stories_fn([st["id"] for st in pr_slice])
            claimed_set = set(claimed_ids)
            pr_slice = [st for st in pr_slice if st["id"] in claimed_set]
            if not pr_slice:
                continue

        call_idx += 1
        try:
            total_words = sum(int(st.get("word_count") or 0) for st in pr_slice)
            batch_id = f"batch_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

            result = run_structured_batch(
                pr_slice,
                llm_cfg=llm_cfg,
                secrets=secrets,
                transport=transport,
            )
            store.record_llm_batch(
                batch_id=batch_id,
                provider=result.provider,
                model=result.model,
                pr_count=len(pr_slice),
                input_words=total_words,
                est_input_tok=result.est_input_tokens,
                est_output_tok=result.est_output_tokens,
                http_status=result.http_status,
                duration_ms=result.duration_ms,
                success=result.success,
                error_message=result.error_message,
            )

            if not result.success:
                last_error = result.error_message
                if _is_content_or_parse_failure(result):
                    if len(pr_slice) > 1:
                        mid = len(pr_slice) // 2
                        left, right = pr_slice[:mid], pr_slice[mid:]
                        log_event(
                            "BATCH_SPLIT",
                            f"Splitting failed {len(pr_slice)}-PR slice into {len(left)} + {len(right)} ({result.error_message[:140]})",
                            also_print=True,
                        )
                        pending_slices.appendleft(right)
                        pending_slices.appendleft(left)
                        continue

                    solo_id = pr_slice[0]["id"]
                    retries = store.increment_retry(solo_id)
                    total_failed += 1
                    log_event(
                        "SOLO_EDIT_FAIL",
                        f"{solo_id} failed LLM edit (retry {retries}/{MAX_ITEM_RETRIES}): {result.error_message[:160]}",
                        also_print=True,
                    )
                    if retries >= MAX_ITEM_RETRIES:
                        q_reason = (
                            f"Failed LLM edit {MAX_ITEM_RETRIES} times "
                            f"({result.error_message[:180]}); review raw source."
                        )
                        store.mark_needs_check(solo_id, q_reason)
                        store.log_activity("NEEDS_CHECK", f"{solo_id}: {q_reason}", story_id=solo_id)
                    continue

                delay_sec = _record_abort_backoff(store)
                store.log_activity("BATCH_ABORT", f"LLM batch failed ({result.error_message}); backoff {delay_sec:.0f}s")
                log_event("BATCH_ABORT", f"LLM batch failed ({result.error_message}); backoff {delay_sec:.0f}s", also_print=True)
                total_failed += len(pr_slice)
                break

            _clear_abort_backoff(store)
            if matched_slot and not slot_recorded:
                _record_daily_flush_slot(store, matched_slot)
                slot_recorded = True

            ok_cnt, fail_cnt, deferred = _apply_batch_results(result, pr_slice, store)
            total_edited += ok_cnt
            total_failed += fail_cnt
            if deferred:
                log_event(
                    "BATCH_TRUNC_REQUEUE",
                    f"Re-queuing {len(deferred)} unreached story(s) after MAX_TOKENS partial recovery",
                    also_print=True,
                )
                pending_slices.appendleft(deferred)
        finally:
            if release_stories_fn is not None and claimed_ids:
                release_stories_fn(claimed_ids)

    return {
        "triggered": True,
        "edited": total_edited,
        "failed": total_failed,
        "reason": reason,
        "error": last_error if total_failed > 0 else "",
    }


def reedit_single_story(
    story_id: str,
    *,
    config: dict[str, Any],
    secrets: Secrets,
    store: DeskStore,
    extra_instruction: str = "",
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Run Structured JSON LLM editing on a single story (from Web UI)."""
    story = store.get_story_detail(story_id)
    if story is None:
        return {"ok": False, "error": f"Story '{story_id}' not found."}
    if not (story.get("raw_text") or "").strip():
        return {"ok": False, "error": "Story has no extracted source text to edit."}
    if not secrets.has_any_llm_key():
        return {"ok": False, "error": "No LLM API key configured (add Gemini or OpenRouter key in Settings)."}

    llm_cfg = config["llm_providers"]
    batch_id = f"reedit_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    result = run_structured_batch(
        [story],
        llm_cfg=llm_cfg,
        secrets=secrets,
        extra_instruction=extra_instruction,
        transport=transport,
    )
    store.record_llm_batch(
        batch_id=batch_id,
        provider=result.provider,
        model=result.model,
        pr_count=1,
        input_words=int(story.get("word_count") or 0),
        est_input_tok=result.est_input_tokens,
        est_output_tok=result.est_output_tokens,
        http_status=result.http_status,
        duration_ms=result.duration_ms,
        success=result.success,
        error_message=result.error_message,
    )
    if not result.success:
        return {"ok": False, "error": result.error_message}

    edited = result.stories_by_ticket.get(story_id)
    body_words = (
        sum(len(p.split()) for p in edited.body_paragraphs)
        if edited is not None
        else 0
    )
    if edited is None or not edited.headline.strip() or body_words < MIN_EDITED_WORDS:
        return {
            "ok": False,
            "error": "LLM response did not contain a valid edited story for this ticket; previous copy left unchanged.",
        }

    clean_paras = [p.strip() for p in edited.body_paragraphs if p.strip()]
    clean_stats = [s.strip() for s in edited.statistics if s.strip()]
    clean_flags = [f.strip() for f in edited.to_check if f.strip()]

    saved = store.save_edited_story(
        story_id,
        headline=edited.headline.strip(),
        subhead=edited.subhead.strip(),
        body_paragraphs=clean_paras,
        statistics=clean_stats,
        flags=clean_flags,
        provider=result.provider,
        model=result.model,
        force_overwrite=True,
    )
    if not saved:
        return {"ok": False, "error": f"Story '{story_id}' no longer exists."}

    store.log_activity(
        "STORY_REEDITED",
        f"{story_id} re-edited via {result.provider}/{result.model}: {edited.headline.strip()[:80]}",
        story_id=story_id,
    )
    log_event("STORY_READY", f"{story_id} -> {edited.headline.strip()[:80]}", also_print=True)
    return {"ok": True, "story": store.get_story_detail(story_id)}


def run_cycle(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    store: DeskStore,
    skip_fetch: bool = False,
    force_flush: bool = False,
    transport: httpx.BaseTransport | None = None,
    stop_event: threading.Event | None = None,
    claim_stories_fn: Callable[[list[str]], list[str]] | None = None,
    release_stories_fn: Callable[[list[str]], None] | None = None,
) -> dict[str, Any]:
    """Run one complete intake + conditional batch cycle."""
    fetched = 0
    if not skip_fetch:
        fetched = poll_mailbox(config=config, secrets=secrets, store=store)
    batch_res = run_pending_batches_if_triggered(
        config=config,
        secrets=secrets,
        store=store,
        force_flush=force_flush,
        transport=transport,
        stop_event=stop_event,
        claim_stories_fn=claim_stories_fn,
        release_stories_fn=release_stories_fn,
    )
    return {"fetched": fetched, **batch_res}
