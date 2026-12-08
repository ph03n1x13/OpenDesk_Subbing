"""
pipeline/intake.py — Unified IMAP Poller & Manual Upload Ingestion
==================================================================
1. Read-only IMAP polling (`BODY.PEEK`) with batched header peeks, non-whitelisted
   UID caching, `Fwd:` header blacklist inspection, and PyMuPDF press photo filtering.
2. Unified `ingest_bundle()` used by both IMAP polling and Web UI manual uploads:
   - Extracts & picks best primary doc (English-first, UTF-8 Bengali fallback).
   - Stores raw docs & photos ONCE in content-addressed `blobs/`.
   - Runs 4-Gate Deduplication against `DeskStore`:
     * `EXACT_OR_FORMAT_DUP`: skips duplicate text, rescues unseen photos directly onto
       the primary story in SQLite!
     * `SAME_EVENT_DIFF_ANGLE`: creates a linked `RELATED` story row (`related_to_id`).
     * `NEEDS_CHECK`: quarantines Bijoy/scanned PDFs with attachments intact.
     * `UNIQUE`: creates a `QUEUED` story row ready for the next LLM batch.
"""

from __future__ import annotations

import datetime
import difflib
import email
from email.header import decode_header, make_header
from email.message import Message
import email.policy
import email.utils
import imaplib
import io
import mimetypes
from pathlib import Path
import re
import ssl
import tempfile
import threading
from typing import Any
import zipfile

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from .config import Secrets
from .extractor import (
    MIN_WORDS_VALID_PR,
    clean_whitespace,
    count_words,
    extract_and_select_primary,
    html_to_plain_text,
    trim_boilerplate,
)
from .store import DeskStore
from .utils import (
    atomic_write_bytes,
    atomic_write_text,
    log_event,
    now_iso,
    safe_filename,
    save_blob,
)

FORWARDED_FROM_RE = re.compile(
    r"(?:Forwarded message|Original Message)[\s\S]{0,250}?From\s*:\s*([^\n]+)",
    re.IGNORECASE,
)
_ANGLE_ADDR_RE = re.compile(r"<([^<>\s@]+@[^<>\s@]+)>")
_BARE_ADDR_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
HEADER_FETCH_BATCH_SIZE = 50
UID_IN_FETCH_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)
_INGEST_LOCK = threading.Lock()


def _parse_email_date_iso(raw_date: str) -> str:
    """Parse an RFC 2822 email Date header into consistent local ISO-8601 format."""
    val = (raw_date or "").strip()
    if not val:
        return now_iso()
    try:
        dt = email.utils.parsedate_to_datetime(val)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.replace(microsecond=0).isoformat()
    except Exception:
        return now_iso()


def _format_imap_date(d: datetime.date) -> str:
    return f"{d.day:02d}-{IMAP_MONTHS[d.month - 1]}-{d.year:04d}"


def _first_fetch_payload(data: Any) -> bytes | None:
    if not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _parse_batched_header_fetch(h_data: Any) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    if not h_data:
        return out
    for item in h_data:
        if (
            isinstance(item, tuple)
            and len(item) >= 2
            and isinstance(item[0], (bytes, bytearray))
            and isinstance(item[1], (bytes, bytearray))
        ):
            m = UID_IN_FETCH_RE.search(bytes(item[0]))
            if m:
                out[m.group(1).decode("ascii", errors="ignore")] = bytes(item[1])
    return out


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return value.strip()


def extract_email_addr(raw_from: str) -> str:
    text = raw_from or ""
    _, addr = email.utils.parseaddr(text)
    if addr and "@" in addr:
        return addr.strip().lower()
    angle = _ANGLE_ADDR_RE.search(text)
    if angle:
        return angle.group(1).strip().lower()
    bare = _BARE_ADDR_RE.search(text)
    if bare:
        return bare.group(0).strip().lower()
    return ""


def _extract_sender_from_header(hdr_msg: Message) -> str:
    from_hdr = hdr_msg.get("From")
    if from_hdr is None:
        return ""
    addresses = getattr(from_hdr, "addresses", None)
    if addresses:
        for addr_obj in addresses:
            spec = getattr(addr_obj, "addr_spec", "")
            if spec and "@" in spec:
                return spec.strip().lower()
    return extract_email_addr(decode_mime_header(str(from_hdr)))


def is_blacklisted(
    *,
    outer_sender: str,
    forwarded_sender: str | None,
    subject: str,
    filtering_cfg: dict[str, Any],
) -> tuple[bool, str]:
    blocked_senders = set(filtering_cfg.get("blocked_senders", []))
    blocked_domains = set(filtering_cfg.get("blocked_domains", []))
    blocked_keywords = filtering_cfg.get("blocked_subject_keywords", [])

    candidates = [outer_sender]
    if forwarded_sender:
        candidates.append(forwarded_sender.lower())

    for addr in candidates:
        if not addr:
            continue
        if addr in blocked_senders:
            return True, f"Blocked sender address ({addr})"
        if "@" in addr:
            domain = addr.split("@", 1)[1]
            if any(domain == bd or domain.endswith(f".{bd}") for bd in blocked_domains):
                return True, f"Blocked sender domain ({domain})"

    subj_lower = (subject or "").lower()
    for kw in blocked_keywords:
        if kw in subj_lower:
            return True, f"Blocked subject keyword ('{kw}')"

    return False, ""


def is_valid_press_photo(
    *,
    filename: str,
    content_disposition: str,
    content_id: str,
    payload: bytes,
    html_body: str,
    intake_cfg: dict[str, Any],
) -> tuple[bool, str, int, int]:
    """Return `(is_valid, reason, width_px, height_px)`."""
    min_kb = int(intake_cfg.get("min_image_size_kb", 15))
    min_w = int(intake_cfg.get("min_image_width_px", 250))
    min_h = int(intake_cfg.get("min_image_height_px", 250))
    skip_words = intake_cfg.get("skip_attachment_name_keywords", [])

    lower_name = filename.lower()
    for kw in skip_words:
        if kw in lower_name:
            return False, f"Filename matches skipped keyword '{kw}'", 0, 0

    if len(payload) < min_kb * 1024:
        return False, f"Image smaller than {min_kb} KB ({len(payload) // 1024} KB)", 0, 0

    disp_lower = (content_disposition or "").lower()
    clean_cid = content_id.strip("<> ").lower()
    if (
        ("inline" in disp_lower or not disp_lower)
        and clean_cid
        and f"cid:{clean_cid}" in (html_body or "").lower()
        and len(payload) < 60 * 1024
    ):
        return False, "Inline HTML signature CID image", 0, 0

    try:
        pix = pymupdf.Pixmap(payload)
        width, height = int(pix.width), int(pix.height)
        if width < min_w or height < min_h:
            return False, f"Dimensions {width}x{height}px below {min_w}x{min_h}px minimum", width, height
        if height > 0 and (width / height) > 6.0:
            return False, f"Wide banner aspect ratio ({width}x{height}px)", width, height
    except Exception as exc:
        return False, f"Unreadable image header ({exc})", 0, 0

    return True, "OK", width, height


def extract_email_body(msg: Message) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        disp = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disp and part.get_filename():
            continue

        ctype = part.get_content_type().lower()
        if ctype not in ("text/plain", "text/html"):
            continue

        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            decoded = payload.decode(charset, errors="replace")
        except LookupError:
            decoded = payload.decode("utf-8", errors="replace")

        if ctype == "text/plain":
            plain_parts.append(decoded)
        else:
            html_parts.append(decoded)

    raw_html = "\n".join(html_parts)
    if plain_parts:
        body_text = clean_whitespace("\n\n".join(plain_parts))
    elif raw_html:
        body_text = html_to_plain_text(raw_html)
    else:
        body_text = ""

    return body_text, raw_html


def strip_signature_for_note(body_text: str) -> str:
    trimmed = trim_boilerplate(body_text)
    trimmed = re.split(
        r"\n--\s*\n|\nSent from my (?:iPhone|iPad|Samsung|Galaxy|Android)", trimmed
    )[0]
    return clean_whitespace(trimmed)


def _guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or fallback


def _attach_files_to_story(
    store: DeskStore,
    story_id: str,
    doc_items: list[dict[str, Any]],
    photo_items: list[dict[str, Any]],
) -> None:
    for doc in doc_items:
        data: bytes = doc["bytes"]
        fname: str = doc["filename"]
        digest, _ = save_blob(data, Path(fname).suffix.lower())
        store.add_attachment(
            story_id,
            role="source_doc",
            original_filename=fname,
            mime_type=doc.get("mime_type") or _guess_mime(fname),
            sha256=digest,
            size_bytes=len(data),
        )
    for photo in photo_items:
        data = photo["bytes"]
        fname = photo["filename"]
        digest, _ = save_blob(data, Path(fname).suffix.lower())
        store.add_attachment(
            story_id,
            role="photo",
            original_filename=fname,
            mime_type=photo.get("mime_type") or _guess_mime(fname, "image/jpeg"),
            sha256=digest,
            size_bytes=len(data),
            width_px=photo.get("width_px"),
            height_px=photo.get("height_px"),
        )


# ---------------------------------------------------------------------------
# UNIFIED BUNDLE INGESTION (IMAP + WEB UPLOAD)
# ---------------------------------------------------------------------------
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
    """
    Process one press release bundle (from IMAP or Web upload) through extraction,
    4-gate deduplication, content-addressed blob storage, and SQLite persistence.
    """
    intake_cfg = config["intake_and_conversion"]
    dedup_cfg = config["deduplication"]
    bt_cfg = config["batch_trigger"]

    docs = list(doc_items or [])
    photos = list(photo_items or [])
    recv_ts = received_at or now_iso()
    has_docs = len(docs) > 0
    if source_type == "upload" and not has_docs:
        # Preserve manually pasted PR copy intact (do not split on `--` signature dividers)
        clean_body_note = clean_whitespace(body_text)
    else:
        clean_body_note = strip_signature_for_note(body_text)

    def _record_email(disposition: str, story_id: str | None = None) -> None:
        if source_type == "email" and imap_key:
            store.record_seen_email(
                imap_key=imap_key,
                message_id=message_id,
                sender=outer_sender,
                forwarded_from=forwarded_sender,
                subject=subject,
                received_at=recv_ts,
                disposition=disposition,
                story_id=story_id,
            )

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

        # Restore original clean filename (without our `00_` temp prefix)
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

        # Serialize dedup evaluation + SQLite persistence across concurrent poll/upload threads
        with _INGEST_LOCK:
            # Step B: Unreadable / Bijoy / Scanned PDF / Empty
            if selected is None:
                if not has_docs and not photos:
                    _record_email("NO_CONTENT")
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
                _attach_files_to_story(store, story_id, docs, photos)
                _record_email("NEEDS_CHECK", story_id)
                store.log_activity("NEEDS_CHECK", f"{story_id} quarantined: {quarantine_reason}", story_id=story_id)
                log_event("NEEDS_CHECK", f"Quarantined '{fallback_subj}' -> {story_id} ({quarantine_reason})", also_print=True)
                return {"disposition": "NEEDS_CHECK", "story_id": story_id, "reason": quarantine_reason}

            effective_subject = (
                subject.strip()
                or Path(selected_orig_name).stem.replace("_", " ").strip()
                or "Press Release"
            )

            # Step C: 4-Gate Deduplication
            decision, norm_sha, shingles, anchors = store.evaluate_duplication(
                file_sha256=selected.file_sha256,
                extracted_text=selected.extracted_text,
                dedup_cfg=dedup_cfg,
            )

            # Gate 3 / 4A: Exact or Cross-Format Duplicate
            if decision.kind == "EXACT_OR_FORMAT_DUP" and decision.matched_ticket_id:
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
                _record_email("SKIPPED_DUP", decision.matched_ticket_id)
                store.log_activity(
                    "SKIPPED_DUP",
                    f"Skipped duplicate '{selected_orig_name}' ({decision.reason})",
                    story_id=decision.matched_ticket_id,
                )
                log_event(
                    "SKIPPED_DUP",
                    f"'{selected_orig_name}' from {outer_sender} -> {decision.reason}",
                    also_print=True,
                )
                return {
                    "disposition": "SKIPPED_DUP",
                    "story_id": decision.matched_ticket_id if decision.matched_status != "DELETED" else None,
                    "matched_ticket_id": decision.matched_ticket_id,
                    "rescued_photos": rescued,
                    "reason": decision.reason,
                }

            # Gate 4B: Same Event, Different Angle -> create linked RELATED story
            if decision.kind == "SAME_EVENT_DIFF_ANGLE" and decision.matched_ticket_id:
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
                _attach_files_to_story(store, story_id, docs, photos)
                _record_email("SAME_EVENT_CHECK", story_id)
                store.log_activity(
                    "SAME_EVENT",
                    f"Linked {story_id} ('{selected_orig_name}') to {decision.matched_ticket_id}: {decision.reason}",
                    story_id=decision.matched_ticket_id,
                )
                log_event(
                    "SAME_EVENT_PARK",
                    f"Linked '{selected_orig_name}' ({story_id}) -> {decision.matched_ticket_id}",
                    also_print=True,
                )
                return {
                    "disposition": "SAME_EVENT_CHECK",
                    "story_id": story_id,
                    "related_to_id": decision.matched_ticket_id,
                    "reason": decision.reason,
                }

            # UNIQUE PR: Queue for batch LLM editing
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
            _attach_files_to_story(store, story_id, docs, photos)
            _record_email("ACCEPTED", story_id)
            store.log_activity(
                "QUEUED_PR",
                f"{story_id} | {selected_orig_name} [{selected.language.upper()}, {selected.word_count}w, {len(photos)} photo(s)]",
                story_id=story_id,
            )
            log_event(
                "QUEUED_PR",
                f"{story_id} | {selected_orig_name} [{selected.language.upper()}, {selected.word_count}w, {len(photos)} photo(s)] | from {outer_sender}",
                also_print=True,
            )
            return {"disposition": "ACCEPTED", "story_id": story_id}


MAX_ZIP_FILES = 200
MAX_ZIP_BYTES = 100 * 1024 * 1024
_LANG_SUFFIX_RE = re.compile(r"_(?:en|eng|english|bn|bangla|bengali)$")


def _normalize_stem(filename: str) -> str:
    stem = Path(filename).stem.strip().lower()
    stem = re.sub(r"[\s\-_]+", "_", stem).strip("_")
    stem = _LANG_SUFFIX_RE.sub("", stem).strip("_")
    return stem or "pr"


def _expand_uploaded_files(files: list[tuple[str, bytes]]) -> tuple[list[tuple[str, bytes]], bool]:
    """Unpack any `.zip` uploads safely (skipping `__MACOSX` and hidden AppleDouble files)."""
    expanded: list[tuple[str, bytes]] = []
    saw_zip = False
    total_bytes = 0

    for orig_name, payload in files:
        if not payload:
            continue
        if Path(orig_name).suffix.lower() == ".zip":
            saw_zip = True
            try:
                with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                    for info in sorted(zf.infolist(), key=lambda x: x.filename):
                        if info.is_dir():
                            continue
                        parts = Path(info.filename).parts
                        if any(p == "__MACOSX" or p.startswith("._") or p.startswith(".") for p in parts):
                            continue
                        if len(expanded) >= MAX_ZIP_FILES:
                            break
                        if info.file_size > MAX_ZIP_BYTES or (total_bytes + info.file_size) > MAX_ZIP_BYTES:
                            continue
                        data = zf.read(info.filename)
                        if data:
                            total_bytes += len(data)
                            expanded.append((Path(info.filename).name, data))
            except zipfile.BadZipFile:
                continue
        else:
            expanded.append((orig_name, payload))
    return expanded, saw_zip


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
    """
    Ingest manually uploaded PR(s) (files, `.zip` archive, and/or pasted text).
    Automatically splits `.zip` or multi-document uploads into separate stories by
    matching each document with its press photo(s) via filename stem unless
    `single_story=True`.
    """
    intake_cfg = config["intake_and_conversion"]
    doc_exts = set(intake_cfg.get("doc_extensions", []))
    img_exts = set(intake_cfg.get("image_extensions", []))

    expanded_files, saw_zip = _expand_uploaded_files(files)
    doc_items: list[dict[str, Any]] = []
    bijoy_docs: list[dict[str, Any]] = []
    photo_items: list[dict[str, Any]] = []
    warnings: list[str] = []
    skipped_photos = 0
    # Do not reject manually selected photos solely for email-signature filename keywords
    upload_photo_cfg = {**intake_cfg, "skip_attachment_name_keywords": []}

    for orig_name, payload in expanded_files:
        if not payload:
            continue
        clean_name = safe_filename(orig_name)
        ext = Path(clean_name).suffix.lower()
        if ext in doc_exts:
            item = {
                "filename": clean_name,
                "bytes": payload,
                "mime_type": _guess_mime(clean_name),
                "stem": _normalize_stem(orig_name),
            }
            if any(kw in clean_name.lower() for kw in ("bijoy", "sutonny")):
                bijoy_docs.append(item)
            else:
                doc_items.append(item)
        elif ext in img_exts:
            ok, _, w, h = is_valid_press_photo(
                filename=clean_name,
                content_disposition="attachment",
                content_id="",
                payload=payload,
                html_body="",
                intake_cfg=upload_photo_cfg,
            )
            if ok:
                photo_items.append(
                    {
                        "filename": clean_name,
                        "bytes": payload,
                        "mime_type": _guess_mime(clean_name, "image/jpeg"),
                        "width_px": w,
                        "height_px": h,
                        "stem": _normalize_stem(orig_name),
                    }
                )
            else:
                skipped_photos += 1

    if skipped_photos > 0:
        warnings.append(
            f"{skipped_photos} image(s) skipped (below minimum size/dimensions or unreadable)."
        )

    all_docs = doc_items + bijoy_docs
    distinct_stems = list(dict.fromkeys(d["stem"] for d in all_docs))
    should_batch = (not single_story) and (saw_zip or len(distinct_stems) > 1) and len(all_docs) > 1

    clean_sender = sender.strip() or "manual-upload@desk.local"

    if not should_batch:
        effective_docs = doc_items if doc_items else bijoy_docs
        res = ingest_bundle(
            source_type="upload",
            outer_sender=clean_sender,
            subject=subject.strip(),
            body_text=raw_text or "",
            doc_items=effective_docs,
            photo_items=photo_items,
            config=config,
            store=store,
        )
        if warnings:
            res["warnings"] = warnings
        return res

    # Batch mode: group docs by normalized stem and pair photos by exact/fuzzy stem match
    groups: dict[str, dict[str, list[dict[str, Any]]]] = {
        st: {"docs": [], "bijoy": [], "photos": []} for st in distinct_stems
    }
    for d in doc_items:
        groups[d["stem"]]["docs"].append(d)
    for d in bijoy_docs:
        groups[d["stem"]]["bijoy"].append(d)

    unmatched_photos = 0
    for ph in photo_items:
        p_stem = ph["stem"]
        if p_stem in groups:
            groups[p_stem]["photos"].append(ph)
            continue
        best_stem = ""
        best_ratio = 0.0
        for g_stem in distinct_stems:
            ratio = difflib.SequenceMatcher(None, p_stem, g_stem).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_stem = g_stem
        if best_stem and best_ratio >= 0.80:
            groups[best_stem]["photos"].append(ph)
        else:
            unmatched_photos += 1

    if unmatched_photos > 0:
        warnings.append(
            f"{unmatched_photos} photo(s) did not match any document filename stem and were not attached."
        )
    if raw_text.strip():
        warnings.append(
            "Pasted text was ignored in multi-PR batch mode (check 'Combine into one story' to include it)."
        )

    results: list[dict[str, Any]] = []
    counts = {"accepted": 0, "skipped_dup": 0, "needs_check": 0, "same_event": 0}
    first_story_id: str | None = None

    for st in distinct_stems:
        grp = groups[st]
        eff_docs = grp["docs"] if grp["docs"] else grp["bijoy"]
        res = ingest_bundle(
            source_type="upload",
            outer_sender=clean_sender,
            subject="",
            body_text="",
            doc_items=eff_docs,
            photo_items=grp["photos"],
            config=config,
            store=store,
        )
        results.append(res)
        disp = res.get("disposition", "")
        if disp == "ACCEPTED":
            counts["accepted"] += 1
        elif disp == "SKIPPED_DUP":
            counts["skipped_dup"] += 1
        elif disp == "NEEDS_CHECK":
            counts["needs_check"] += 1
        elif disp == "SAME_EVENT_CHECK":
            counts["same_event"] += 1
        if first_story_id is None and res.get("story_id") and disp in ("ACCEPTED", "NEEDS_CHECK", "SAME_EVENT_CHECK"):
            first_story_id = res["story_id"]

    out: dict[str, Any] = {
        "batch": True,
        "disposition": "BATCH",
        "total_bundles": len(results),
        **counts,
        "story_id": first_story_id,
        "results": results,
    }
    if warnings:
        out["warnings"] = warnings
    return out


# ---------------------------------------------------------------------------
# LIVE IMAP POLLER & CONNECTION TEST
# ---------------------------------------------------------------------------
def test_imap_connection(secrets: Secrets, imap_folder: str = "INBOX") -> tuple[bool, str]:
    """Read-only IMAP login & folder select test for the Settings UI."""
    if not secrets.has_valid_imap():
        return False, "IMAP host, email address, or password is missing or still set to placeholders."
    ctx = ssl.create_default_context()
    if not secrets.imap_ssl_verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(secrets.imap_host, secrets.imap_port, ssl_context=ctx, timeout=15)
        imap.login(secrets.email_address, secrets.email_password)
        status, data = imap.select(f'"{imap_folder}"', readonly=True)
        if status != "OK":
            return False, f"Logged in, but could not open folder '{imap_folder}'."
        count = data[0].decode("ascii", errors="ignore") if (data and data[0]) else "?"
        return True, f"Connected to {secrets.imap_host} ({imap_folder}: {count} messages, read-only)."
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass


def poll_mailbox(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    store: DeskStore,
) -> int:
    """Poll IMAP over SSL (`BODY.PEEK`) and ingest new whitelisted press releases."""
    if not secrets.has_valid_imap():
        log_event(
            "IMAP_SKIP",
            "IMAP credentials in .env are missing or set to placeholders.",
            also_print=True,
        )
        return 0

    mb_cfg = config["mailbox"]
    filt_cfg = config["filtering"]
    intake_cfg = config["intake_and_conversion"]

    allowed_senders = set(filt_cfg.get("allowed_senders", []))
    if not allowed_senders:
        log_event(
            "WHITELIST_WARN",
            "filtering.allowed_senders is empty; no emails will be accepted.",
            also_print=True,
        )
        return 0

    folder = mb_cfg.get("imap_folder", "INBOX")
    readonly = bool(mb_cfg.get("leave_untouched_in_inbox", True))
    move_folder = "" if readonly else str(mb_cfg.get("optional_move_to_folder", "")).strip()
    lookback_days = max(1, int(mb_cfg.get("lookback_days", 5)))

    doc_exts = set(intake_cfg.get("doc_extensions", []))
    img_exts = set(intake_cfg.get("image_extensions", []))

    ctx = ssl.create_default_context()
    if not secrets.imap_ssl_verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    imap: imaplib.IMAP4_SSL | None = None
    accepted_count = 0
    uids_to_move: list[bytes] = []

    try:
        imap = imaplib.IMAP4_SSL(
            secrets.imap_host, secrets.imap_port, ssl_context=ctx, timeout=30
        )
        imap.login(secrets.email_address, secrets.email_password)

        sel_status, _ = imap.select(f'"{folder}"', readonly=readonly)
        if sel_status != "OK":
            raise RuntimeError(f"Cannot select IMAP folder '{folder}'")

        uidvalidity_raw = imap.response("UIDVALIDITY")[1]
        uidvalidity = (uidvalidity_raw[0] if uidvalidity_raw and uidvalidity_raw[0] else b"0").decode()

        since_str = _format_imap_date(
            datetime.date.today() - datetime.timedelta(days=lookback_days)
        )
        status, data = imap.uid("SEARCH", None, "SINCE", since_str)
        if status != "OK":
            log_event("IMAP_SEARCH_ERR", f"IMAP SEARCH SINCE {since_str} failed ({status!r})", also_print=True)
            return accepted_count

        uids = data[0].split() if (data and data[0]) else []
        key_prefix = f"{folder}:{uidvalidity}:"
        seen_keys = store.get_known_imap_keys(key_prefix, allowed_senders=allowed_senders)
        unseen_uids = [
            uid_b
            for uid_b in uids
            if f"{key_prefix}{uid_b.decode('ascii', errors='ignore')}" not in seen_keys
        ]

        for idx in range(0, len(unseen_uids), HEADER_FETCH_BATCH_SIZE):
            chunk = unseen_uids[idx : idx + HEADER_FETCH_BATCH_SIZE]
            h_status, h_data = imap.uid(
                "FETCH",
                b",".join(chunk),
                "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
            )
            if h_status != "OK":
                log_event("IMAP_HEADER_FETCH_ERR", f"Batched header FETCH failed ({h_status!r})")
                continue
            headers_by_uid = _parse_batched_header_fetch(h_data)

            for uid_bytes in chunk:
                uid_str = uid_bytes.decode("ascii", errors="ignore")
                imap_key = f"{key_prefix}{uid_str}"
                hdr_payload = headers_by_uid.get(uid_str)
                if hdr_payload is None:
                    continue

                msg_id = ""
                outer_sender = ""
                subject = ""
                date_hdr = now_iso()
                try:
                    hdr_msg = email.message_from_bytes(hdr_payload, policy=email.policy.default)
                    msg_id = decode_mime_header(str(hdr_msg.get("Message-ID") or ""))
                    outer_sender = _extract_sender_from_header(hdr_msg)
                    subject = decode_mime_header(str(hdr_msg.get("Subject") or ""))
                    date_hdr = _parse_email_date_iso(decode_mime_header(str(hdr_msg.get("Date") or "")))

                    if store.is_email_seen(imap_key, msg_id, ignore_non_whitelist=True):
                        store.record_seen_email(
                            imap_key=imap_key,
                            message_id=msg_id,
                            sender=outer_sender or "unknown",
                            forwarded_from=None,
                            subject=subject,
                            received_at=date_hdr,
                            disposition="SKIPPED_DUP",
                        )
                        seen_keys.add(imap_key)
                        continue

                    if outer_sender not in allowed_senders:
                        store.record_seen_email(
                            imap_key=imap_key,
                            message_id=msg_id,
                            sender=outer_sender,
                            forwarded_from=None,
                            subject=subject,
                            received_at=date_hdr,
                            disposition="NON_WHITELIST",
                        )
                        seen_keys.add(imap_key)
                        continue

                    blocked, block_reason = is_blacklisted(
                        outer_sender=outer_sender,
                        forwarded_sender=None,
                        subject=subject,
                        filtering_cfg=filt_cfg,
                    )
                    if blocked:
                        store.record_seen_email(
                            imap_key=imap_key,
                            message_id=msg_id,
                            sender=outer_sender,
                            forwarded_from=None,
                            subject=subject,
                            received_at=date_hdr,
                            disposition="BLOCKED",
                        )
                        log_event("MAIL_BLOCKED", f"{outer_sender} | {block_reason} | {subject}")
                        continue

                    f_status, f_data = imap.uid("FETCH", uid_bytes, "(BODY.PEEK[])")
                    full_payload = _first_fetch_payload(f_data) if f_status == "OK" else None
                    if full_payload is None:
                        continue

                    full_msg = email.message_from_bytes(full_payload)
                    body_text, raw_html = extract_email_body(full_msg)

                    forwarded_sender: str | None = None
                    if bool(filt_cfg.get("inspect_forwarded_headers", True)) and body_text:
                        fwd_match = FORWARDED_FROM_RE.search(body_text[:2500])
                        if fwd_match:
                            forwarded_sender = extract_email_addr(fwd_match.group(1)) or None

                    if forwarded_sender:
                        blocked_inner, inner_reason = is_blacklisted(
                            outer_sender=outer_sender,
                            forwarded_sender=forwarded_sender,
                            subject=subject,
                            filtering_cfg=filt_cfg,
                        )
                        if blocked_inner:
                            store.record_seen_email(
                                imap_key=imap_key,
                                message_id=msg_id,
                                sender=outer_sender,
                                forwarded_from=forwarded_sender,
                                subject=subject,
                                received_at=date_hdr,
                                disposition="BLOCKED",
                            )
                            log_event("FWD_BLOCKED", f"Fwd from {forwarded_sender} | {inner_reason}")
                            continue

                    doc_items: list[dict[str, Any]] = []
                    bijoy_docs: list[dict[str, Any]] = []
                    photo_items: list[dict[str, Any]] = []

                    for part in full_msg.walk():
                        if part.get_content_maintype() == "multipart":
                            continue
                        raw_fname = decode_mime_header(part.get_filename())
                        ctype = part.get_content_type().lower()

                        if not raw_fname and ctype in ("image/jpeg", "image/png", "image/webp"):
                            ext_guess = ".jpg" if "jpeg" in ctype else f".{ctype.split('/')[1]}"
                            raw_fname = f"inline_photo{ext_guess}"
                        if not raw_fname:
                            continue

                        clean_fname = safe_filename(raw_fname)
                        ext = Path(clean_fname).suffix.lower()
                        payload = part.get_payload(decode=True)
                        if not payload:
                            continue

                        if ext in doc_exts:
                            item = {"filename": clean_fname, "bytes": payload, "mime_type": ctype or _guess_mime(clean_fname)}
                            if any(kw in clean_fname.lower() for kw in ("bijoy", "sutonny")):
                                bijoy_docs.append(item)
                            else:
                                doc_items.append(item)
                        elif ext in img_exts:
                            disp = (part.get("Content-Disposition") or "").lower()
                            cid = part.get("Content-ID") or ""
                            ok_photo, _, w, h = is_valid_press_photo(
                                filename=clean_fname,
                                content_disposition=disp,
                                content_id=cid,
                                payload=payload,
                                html_body=raw_html,
                                intake_cfg=intake_cfg,
                            )
                            if ok_photo:
                                photo_items.append(
                                    {
                                        "filename": clean_fname,
                                        "bytes": payload,
                                        "mime_type": ctype or _guess_mime(clean_fname, "image/jpeg"),
                                        "width_px": w,
                                        "height_px": h,
                                    }
                                )

                    effective_docs = doc_items if doc_items else bijoy_docs
                    res = ingest_bundle(
                        source_type="email",
                        imap_key=imap_key,
                        message_id=msg_id,
                        outer_sender=outer_sender,
                        forwarded_sender=forwarded_sender,
                        subject=subject,
                        received_at=date_hdr,
                        body_text=body_text,
                        doc_items=effective_docs,
                        photo_items=photo_items,
                        config=config,
                        store=store,
                    )
                    disp_code = res["disposition"]
                    if disp_code == "ACCEPTED":
                        accepted_count += 1
                    if move_folder and disp_code in ("ACCEPTED", "SKIPPED_DUP", "SAME_EVENT_CHECK", "NEEDS_CHECK"):
                        uids_to_move.append(uid_bytes)
                except (imaplib.IMAP4.abort, OSError):
                    # Connection-level transport drop should abort the poll cleanly
                    raise
                except Exception as msg_exc:
                    err_detail = f"UID {uid_str} ({subject[:60] or 'untitled'}): {type(msg_exc).__name__}: {msg_exc}"
                    log_event("IMAP_MSG_ERR", err_detail, also_print=True)
                    store.log_activity("IMAP_MSG_ERR", err_detail)
                    try:
                        store.record_seen_email(
                            imap_key=imap_key,
                            message_id=msg_id or None,
                            sender=outer_sender or "unknown",
                            forwarded_from=None,
                            subject=subject,
                            received_at=date_hdr,
                            disposition="ERROR",
                        )
                        seen_keys.add(imap_key)
                    except Exception:
                        pass
                    continue

        if move_folder and uids_to_move and not readonly:
            imap.create(f'"{move_folder}"')
            imap.subscribe(f'"{move_folder}"')
            copied_uids: list[bytes] = []
            for uid_b in uids_to_move:
                cp_stat, _ = imap.uid("COPY", uid_b, f'"{move_folder}"')
                if cp_stat == "OK":
                    st_stat, _ = imap.uid("STORE", uid_b, "+FLAGS", "\\Deleted")
                    if st_stat == "OK":
                        copied_uids.append(uid_b)
            if copied_uids:
                caps = {
                    (
                        c.decode("ascii", errors="ignore")
                        if isinstance(c, (bytes, bytearray))
                        else str(c)
                    ).upper()
                    for c in (getattr(imap, "capabilities", ()) or ())
                }
                if "UIDPLUS" in caps:
                    imap.uid("EXPUNGE", b",".join(copied_uids))
                else:
                    log_event(
                        "IMAP_UIDPLUS_MISSING",
                        f"UIDPLUS unsupported; skipping selective EXPUNGE of {len(copied_uids)} moved message(s)",
                    )

        store.kv_set(
            "last_poll_state",
            {"last_poll_at": now_iso(), "status": "ok", "accepted": accepted_count},
        )
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        store.kv_set("last_poll_state", {"last_poll_at": now_iso(), "status": "error", "message": err_msg})
        store.log_activity("IMAP_ERROR", err_msg)
        log_event("IMAP_ERROR", err_msg, also_print=True)
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass

    return accepted_count
