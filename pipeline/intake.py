"""
pipeline/intake.py — Unified PR Bundle Ingestion & Public Intake Facade
=======================================================================
Coordinates bundle extraction, 4-gate deduplication, blob storage, and SQLite
persistence while re-exporting IMAP polling (`intake_imap.py`) and manual/zip
upload ingestion (`intake_upload.py`).
"""

from __future__ import annotations

from filelock import FileLock
import imaplib
from pathlib import Path
import tempfile
import threading
from typing import Any, Callable

from .config import Secrets
from .extractor import (
    CandidateDocument,
    MIN_WORDS_VALID_PR,
    SelectionOutcome,
    clean_whitespace,
    count_words,
    extract_and_select_primary,
)
from .intake_imap import (
    FORWARDED_FROM_RE,
    HEADER_FETCH_BATCH_SIZE,
    IMAP_MONTHS,
    UID_IN_FETCH_RE,
    _extract_sender_from_header,
    _first_fetch_payload,
    _format_imap_date,
    _guess_mime,
    _parse_batched_header_fetch,
    _parse_email_date_iso,
    decode_mime_header,
    extract_email_addr,
    extract_email_body,
    is_blacklisted,
    is_valid_press_photo,
    poll_mailbox_impl,
    strip_signature_for_note,
    test_imap_connection_impl,
)
from .intake_upload import (
    MAX_ZIP_BYTES,
    MAX_ZIP_FILES,
    UploadTooLargeError,
    _expand_uploaded_files,
    _normalize_stem,
    ingest_uploaded_pr_impl,
)
from .store import DeskStore
from .utils import (
    atomic_write_bytes,
    atomic_write_text,
    get_paths,
    log_event,
    now_iso,
    safe_filename,
    save_blob,
)

__all__ = [
    "FORWARDED_FROM_RE",
    "HEADER_FETCH_BATCH_SIZE",
    "IMAP_MONTHS",
    "MAX_ZIP_BYTES",
    "MAX_ZIP_FILES",
    "UID_IN_FETCH_RE",
    "UploadTooLargeError",
    "decode_mime_header",
    "extract_email_addr",
    "extract_email_body",
    "ingest_bundle",
    "ingest_uploaded_pr",
    "is_blacklisted",
    "is_valid_press_photo",
    "poll_mailbox",
    "strip_signature_for_note",
    "test_imap_connection",
]

_INGEST_LOCK = threading.Lock()


def _prepare_saved_blobs(
    doc_items: list[dict[str, Any]],
    photo_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Persist binary attachments to `blobs/` on disk before starting any DB write transaction."""
    prepared: list[dict[str, Any]] = []
    for doc in doc_items:
        data: bytes = doc["bytes"]
        fname: str = doc["filename"]
        digest, _ = save_blob(data, Path(fname).suffix.lower())
        prepared.append(
            {
                "role": "source_doc",
                "original_filename": fname,
                "mime_type": doc.get("mime_type") or _guess_mime(fname),
                "sha256": digest,
                "size_bytes": len(data),
                "width_px": None,
                "height_px": None,
            }
        )
    for photo in photo_items:
        data = photo["bytes"]
        fname = photo["filename"]
        digest, _ = save_blob(data, Path(fname).suffix.lower())
        prepared.append(
            {
                "role": "photo",
                "original_filename": fname,
                "mime_type": photo.get("mime_type") or _guess_mime(fname, "image/jpeg"),
                "sha256": digest,
                "size_bytes": len(data),
                "width_px": photo.get("width_px"),
                "height_px": photo.get("height_px"),
            }
        )
    return prepared


def _attach_prepared_blobs(
    store: DeskStore,
    story_id: str,
    prepared_blobs: list[dict[str, Any]],
) -> None:
    for item in prepared_blobs:
        store.add_attachment(
            story_id,
            role=item["role"],
            original_filename=item["original_filename"],
            mime_type=item["mime_type"],
            sha256=item["sha256"],
            size_bytes=item["size_bytes"],
            width_px=item["width_px"],
            height_px=item["height_px"],
        )


def _extract_primary_from_bundle(
    *,
    docs: list[dict[str, Any]],
    clean_body_note: str,
    source_type: str,
    intake_cfg: dict[str, Any],
    bt_cfg: dict[str, Any],
) -> tuple[CandidateDocument | None, SelectionOutcome, str, bool]:
    """Write docs to an isolated temp dir, run primary selection, and apply body-only fallback."""
    has_docs = len(docs) > 0
    with tempfile.TemporaryDirectory(prefix="opendesk_intake_") as tmp_str:
        tmp_dir = Path(tmp_str)
        doc_paths: list[Path] = []
        for idx, item in enumerate(docs):
            fname = safe_filename(item["filename"], fallback=f"doc_{idx + 1}.bin")
            p = tmp_dir / f"{idx:02d}_{fname}"
            atomic_write_bytes(p, item["bytes"])
            doc_paths.append(p)

        outcome = extract_and_select_primary(
            doc_paths,
            prioritise_english=bool(intake_cfg.get("prioritise_english", True)),
            max_words_single_pr=int(bt_cfg.get("max_words_single_pr", 15000)),
            libreoffice_custom_path=str(intake_cfg.get("libreoffice_custom_path", "")),
        )
        selected = outcome.selected
        body_used_as_pr = False

        if selected is None and not has_docs:
            min_body_words = MIN_WORDS_VALID_PR if source_type == "upload" else 25
            allow_body = source_type == "upload" or bool(
                intake_cfg.get("accept_email_body_when_no_doc_attached", True)
            )
            if allow_body and count_words(clean_body_note) >= min_body_words:
                body_file = tmp_dir / "email_body_pr.txt"
                atomic_write_text(body_file, clean_body_note + "\n")
                fallback_outcome = extract_and_select_primary(
                    [body_file],
                    prioritise_english=bool(intake_cfg.get("prioritise_english", True)),
                    max_words_single_pr=int(bt_cfg.get("max_words_single_pr", 15000)),
                )
                selected = fallback_outcome.selected
                body_used_as_pr = selected is not None

        selected_orig_name = ""
        if selected is not None:
            if body_used_as_pr:
                selected_orig_name = "pasted_pr.txt" if source_type == "upload" else "email_body_pr.txt"
            else:
                try:
                    idx_match = doc_paths.index(selected.original_path)
                    selected_orig_name = docs[idx_match]["filename"]
                except ValueError:
                    selected_orig_name = selected.original_name

        return selected, outcome, selected_orig_name, body_used_as_pr


def _quarantine_unreadable_bundle(
    *,
    store: DeskStore,
    source_type: str,
    outer_sender: str,
    forwarded_sender: str | None,
    subject: str,
    recv_ts: str,
    clean_body_note: str,
    docs: list[dict[str, Any]],
    photos: list[dict[str, Any]],
    prepared_blobs: list[dict[str, Any]],
    outcome: SelectionOutcome,
    record_email: Callable[[str, str | None], None],
) -> dict[str, Any]:
    if not docs and not photos:
        record_email("NO_CONTENT", None)
        log_event("SKIP_EMPTY", f"No PR document or usable body from {outer_sender} | {subject}")
        return {
            "disposition": "NO_CONTENT",
            "story_id": None,
            "reason": (
                f"Need at least {MIN_WORDS_VALID_PR} words of readable press release text or a supported document."
                if source_type == "upload"
                else "No PR document or usable email body."
            ),
        }

    fallback_subj = (
        subject.strip()
        or (Path(docs[0]["filename"]).stem.replace("_", " ").strip() if docs else "Untitled PR")
    )
    reason_lines = [
        f"{Path(fname).name.split('_', 1)[-1] if '_' in fname else fname}: {rsn}"
        for fname, rsn in outcome.rejected_reasons
    ]
    quarantine_reason = (
        "; ".join(reason_lines)
        if reason_lines
        else "No readable English or UTF-8 Bengali document found (images only or text too short)."
    )
    story_id, seq_num, day_date = store.allocate_ticket_id()
    store.create_story(
        story_id=story_id,
        day_date=day_date,
        seq_num=seq_num,
        status="NEEDS_CHECK",
        source_type=source_type,
        sender=outer_sender,
        forwarded_from=forwarded_sender,
        subject=fallback_subj,
        received_at=recv_ts,
        primary_filename=docs[0]["filename"] if docs else None,
        detected_language="unknown",
        word_count=0,
        email_body_note=clean_body_note,
        raw_text="",
        quarantine_reason=quarantine_reason,
    )
    _attach_prepared_blobs(store, story_id, prepared_blobs)
    record_email("NEEDS_CHECK", story_id)
    store.log_activity("NEEDS_CHECK", f"{story_id} quarantined: {quarantine_reason}", story_id=story_id)
    log_event("NEEDS_CHECK", f"Quarantined '{fallback_subj}' -> {story_id} ({quarantine_reason})", also_print=True)
    return {"disposition": "NEEDS_CHECK", "story_id": story_id, "reason": quarantine_reason}


def _handle_duplicate_bundle(
    *,
    store: DeskStore,
    decision: Any,
    dedup_cfg: dict[str, Any],
    outer_sender: str,
    selected_orig_name: str,
    photos: list[dict[str, Any]],
    record_email: Callable[[str, str | None], None],
) -> dict[str, Any]:
    rescued = 0
    if (
        bool(dedup_cfg.get("rescue_new_photos_from_duplicates", True))
        and photos
        and decision.matched_status != "DELETED"
    ):
        rescued = store.rescue_photos_into_story(
            decision.matched_ticket_id,
            photos,
            rescued_from=f"{outer_sender} ({selected_orig_name})",
        )
    record_email("SKIPPED_DUP", decision.matched_ticket_id)
    store.log_activity(
        "SKIPPED_DUP",
        f"Skipped duplicate '{selected_orig_name}' ({decision.reason})",
        story_id=decision.matched_ticket_id,
    )
    log_event("SKIPPED_DUP", f"'{selected_orig_name}' from {outer_sender} -> {decision.reason}", also_print=True)
    return {
        "disposition": "SKIPPED_DUP",
        "story_id": decision.matched_ticket_id if decision.matched_status != "DELETED" else None,
        "matched_ticket_id": decision.matched_ticket_id,
        "rescued_photos": rescued,
        "reason": decision.reason,
    }


def _handle_same_event_bundle(
    *,
    store: DeskStore,
    decision: Any,
    source_type: str,
    outer_sender: str,
    forwarded_sender: str | None,
    effective_subject: str,
    recv_ts: str,
    selected: CandidateDocument,
    selected_orig_name: str,
    clean_body_note: str,
    body_used_as_pr: bool,
    norm_sha: str,
    shingles: list[str],
    anchors: dict[str, list[str]],
    prepared_blobs: list[dict[str, Any]],
    record_email: Callable[[str, str | None], None],
) -> dict[str, Any]:
    story_id, seq_num, day_date = store.allocate_ticket_id()
    store.create_story(
        story_id=story_id,
        day_date=day_date,
        seq_num=seq_num,
        status="RELATED",
        related_to_id=decision.matched_ticket_id,
        source_type=source_type,
        sender=outer_sender,
        forwarded_from=forwarded_sender,
        subject=effective_subject,
        received_at=recv_ts,
        primary_filename=selected_orig_name,
        detected_language=selected.language,
        word_count=selected.word_count,
        email_body_note=clean_body_note if not body_used_as_pr else "",
        raw_text=selected.extracted_text,
        quarantine_reason=decision.reason,
        file_sha256=selected.file_sha256,
        norm_text_sha256=norm_sha,
        shingles=shingles,
        anchors=anchors,
    )
    _attach_prepared_blobs(store, story_id, prepared_blobs)
    record_email("SAME_EVENT_CHECK", story_id)
    store.log_activity(
        "SAME_EVENT",
        f"Linked {story_id} ('{selected_orig_name}') to {decision.matched_ticket_id}: {decision.reason}",
        story_id=decision.matched_ticket_id,
    )
    log_event("SAME_EVENT_PARK", f"Linked '{selected_orig_name}' ({story_id}) -> {decision.matched_ticket_id}", also_print=True)
    return {
        "disposition": "SAME_EVENT_CHECK",
        "story_id": story_id,
        "related_to_id": decision.matched_ticket_id,
        "reason": decision.reason,
    }


def _queue_unique_bundle(
    *,
    store: DeskStore,
    source_type: str,
    outer_sender: str,
    forwarded_sender: str | None,
    effective_subject: str,
    recv_ts: str,
    selected: CandidateDocument,
    selected_orig_name: str,
    clean_body_note: str,
    body_used_as_pr: bool,
    intake_cfg: dict[str, Any],
    norm_sha: str,
    shingles: list[str],
    anchors: dict[str, list[str]],
    photos_count: int,
    prepared_blobs: list[dict[str, Any]],
    record_email: Callable[[str, str | None], None],
) -> dict[str, Any]:
    story_id, seq_num, day_date = store.allocate_ticket_id()
    note_min_words = int(intake_cfg.get("surface_email_body_notes_threshold_words", 8))
    email_note = (
        clean_body_note
        if (not body_used_as_pr and count_words(clean_body_note) >= note_min_words)
        else ""
    )
    store.create_story(
        story_id=story_id,
        day_date=day_date,
        seq_num=seq_num,
        status="QUEUED",
        source_type=source_type,
        sender=outer_sender,
        forwarded_from=forwarded_sender,
        subject=effective_subject,
        received_at=recv_ts,
        primary_filename=selected_orig_name,
        detected_language=selected.language,
        word_count=selected.word_count,
        email_body_note=email_note,
        raw_text=selected.extracted_text,
        file_sha256=selected.file_sha256,
        norm_text_sha256=norm_sha,
        shingles=shingles,
        anchors=anchors,
    )
    _attach_prepared_blobs(store, story_id, prepared_blobs)
    record_email("ACCEPTED", story_id)
    store.log_activity(
        "QUEUED_PR",
        f"{story_id} | {selected_orig_name} [{selected.language.upper()}, {selected.word_count}w, {photos_count} photo(s)]",
        story_id=story_id,
    )
    log_event(
        "QUEUED_PR",
        f"{story_id} | {selected_orig_name} [{selected.language.upper()}, {selected.word_count}w, {photos_count} photo(s)] | from {outer_sender}",
        also_print=True,
    )
    return {"disposition": "ACCEPTED", "story_id": story_id}


def ingest_bundle(
    *,
    source_type: str = "email",
    imap_key: str | None = None,
    message_id: str | None = None,
    outer_sender: str,
    forwarded_sender: str | None = None,
    subject: str,
    received_at: str | None = None,
    body_text: str = "",
    doc_items: list[dict[str, Any]] | None = None,
    photo_items: list[dict[str, Any]] | None = None,
    config: dict[str, Any],
    store: DeskStore,
) -> dict[str, Any]:
    """Process one press release bundle through extraction, 4-gate dedup, and SQLite persistence."""
    intake_cfg = config["intake_and_conversion"]
    dedup_cfg = config["deduplication"]
    bt_cfg = config["batch_trigger"]

    docs = list(doc_items or [])
    photos = list(photo_items or [])
    recv_ts = received_at or now_iso()
    clean_body_note = (
        clean_whitespace(body_text)
        if (source_type == "upload" and not docs)
        else strip_signature_for_note(body_text)
    )

    def _record_email(disposition: str, story_id: str | None = None) -> None:
        if source_type == "email" and imap_key:
            store.record_seen_email(
                imap_key=imap_key, message_id=message_id, sender=outer_sender,
                forwarded_from=forwarded_sender, subject=subject, received_at=recv_ts,
                disposition=disposition, story_id=story_id,
            )

    selected, outcome, selected_orig_name, body_used_as_pr = _extract_primary_from_bundle(
        docs=docs, clean_body_note=clean_body_note, source_type=source_type,
        intake_cfg=intake_cfg, bt_cfg=bt_cfg,
    )

    ingest_lock_path = get_paths().state_dir / "ingest.lock"
    ingest_lock_path.parent.mkdir(parents=True, exist_ok=True)
    cross_proc_lock = FileLock(str(ingest_lock_path), timeout=30.0)

    with _INGEST_LOCK, cross_proc_lock:
        if selected is None:
            prepared_blobs = _prepare_saved_blobs(docs, photos) if (docs or photos) else []
            with store.transaction():
                return _quarantine_unreadable_bundle(
                    store=store, source_type=source_type, outer_sender=outer_sender,
                    forwarded_sender=forwarded_sender, subject=subject, recv_ts=recv_ts,
                    clean_body_note=clean_body_note, docs=docs, photos=photos,
                    prepared_blobs=prepared_blobs, outcome=outcome, record_email=_record_email,
                )

        effective_subject = (
            subject.strip()
            or Path(selected_orig_name).stem.replace("_", " ").strip()
            or "Press Release"
        )
        decision, norm_sha, shingles, anchors = store.evaluate_duplication(
            file_sha256=selected.file_sha256,
            extracted_text=selected.extracted_text,
            dedup_cfg=dedup_cfg,
        )

        if decision.kind == "EXACT_OR_FORMAT_DUP" and decision.matched_ticket_id:
            # Pre-save photo blobs before entering DB write transaction when rescue is active
            if (
                bool(dedup_cfg.get("rescue_new_photos_from_duplicates", True))
                and photos
                and decision.matched_status != "DELETED"
            ):
                _prepare_saved_blobs([], photos)
            with store.transaction():
                return _handle_duplicate_bundle(
                    store=store, decision=decision, dedup_cfg=dedup_cfg,
                    outer_sender=outer_sender, selected_orig_name=selected_orig_name,
                    photos=photos, record_email=_record_email,
                )

        prepared_blobs = _prepare_saved_blobs(docs, photos)
        with store.transaction():
            if decision.kind == "SAME_EVENT_DIFF_ANGLE" and decision.matched_ticket_id:
                return _handle_same_event_bundle(
                    store=store, decision=decision, source_type=source_type,
                    outer_sender=outer_sender, forwarded_sender=forwarded_sender,
                    effective_subject=effective_subject, recv_ts=recv_ts,
                    selected=selected, selected_orig_name=selected_orig_name,
                    clean_body_note=clean_body_note, body_used_as_pr=body_used_as_pr,
                    norm_sha=norm_sha, shingles=shingles, anchors=anchors,
                    prepared_blobs=prepared_blobs, record_email=_record_email,
                )

            return _queue_unique_bundle(
                store=store, source_type=source_type, outer_sender=outer_sender,
                forwarded_sender=forwarded_sender, effective_subject=effective_subject,
                recv_ts=recv_ts, selected=selected, selected_orig_name=selected_orig_name,
                clean_body_note=clean_body_note, body_used_as_pr=body_used_as_pr,
                intake_cfg=intake_cfg, norm_sha=norm_sha, shingles=shingles, anchors=anchors,
                photos_count=len(photos), prepared_blobs=prepared_blobs, record_email=_record_email,
            )


def ingest_uploaded_pr(
    *,
    files: list[tuple[str, bytes]],
    raw_text: str = "",
    subject: str = "",
    sender: str = "manual-upload@desk.local",
    single_story: bool = False,
    config: dict[str, Any],
    store: DeskStore,
) -> dict[str, Any]:
    return ingest_uploaded_pr_impl(
        files=files,
        raw_text=raw_text,
        subject=subject,
        sender=sender,
        single_story=single_story,
        config=config,
        store=store,
        ingest_fn=ingest_bundle,
    )


def test_imap_connection(secrets: Secrets, imap_folder: str = "INBOX") -> tuple[bool, str]:
    return test_imap_connection_impl(secrets, imap_folder=imap_folder, imap_cls=imaplib.IMAP4_SSL)


def poll_mailbox(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    store: DeskStore,
) -> int:
    return poll_mailbox_impl(
        config=config,
        secrets=secrets,
        store=store,
        imap_cls=imaplib.IMAP4_SSL,
        ingest_fn=ingest_bundle,
    )
