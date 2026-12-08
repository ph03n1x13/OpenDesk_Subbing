"""
pipeline/mail_intake.py — Read-Only IMAP Fetcher, Sender Gate & Bundle Builder
==============================================================================
Stage 1-3 Intake Orchestrator (`0` LLM tokens):
1. Connects to IMAP in read-only `BODY.PEEK` mode (`leave_untouched_in_inbox = true`
   by default so human staff using the same inbox never lose unread markers).
2. Peeks ONLY lightweight email headers first (`FROM`, `SUBJECT`, `DATE`, `MESSAGE-ID`)
   to enforce Gate 1 (`UID`), Gate 2 (`Message-ID`), `allowed_senders`, and subject
   blacklists before downloading large attachments.
3. Inspects inner `Fwd:` headers when `inspect_forwarded_headers = true` so blacklisted
   agencies/domains cannot bypass filters when forwarded by a whitelisted colleague.
4. Filters press photos via `pymupdf.Pixmap` (rejecting tiny `< 15 KB` / `< 250x250 px`
   email signature icons, banners, and social badges).
5. Runs `extract_and_select_primary()` (English-first) and 4-Gate Deduplication:
   - `UNIQUE` -> queues isolated bundle in `workspace/unedited/`
   - `EXACT_OR_FORMAT_DUP` (`A.docx` vs `C.pdf`) -> skips text, rescues new photos!
   - `SAME_EVENT_DIFF_ANGLE` (`A.docx` vs `B.docx`) -> parks `B` in `needs_check/` and
     stamps a pre-heading `CAUTION` box on `A` (even retroactively!)
   - `UNREADABLE / BIJOY_ONLY` -> parks raw files + photos in `needs_check/`
"""

from __future__ import annotations

import datetime
import email
from email.header import decode_header, make_header
from email.message import Message
import email.policy
import email.utils
import imaplib
from pathlib import Path
import re
import shutil
import ssl
import uuid
from typing import Any

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from .config_loader import Secrets
from .converter_extractor import (
    clean_whitespace,
    count_words,
    extract_and_select_primary,
    html_to_plain_text,
    trim_boilerplate,
)
from .ledger import ArchiveLedger
from .packager import apply_retroactive_caution_to_packaged_pr
from .utils import (
    NEEDS_CHECK_DIR,
    PROJECT_ROOT,
    STAGING_MAIL_DIR,
    UNEDITED_DIR,
    atomic_write_bytes,
    atomic_write_text,
    get_paths,
    log_event,
    now_iso,
    safe_filename,
    safe_slug,
    sha256_bytes,
    today_str,
    unique_dir_path,
    unique_file_path,
)

# Regex extracting original From header line inside `---------- Forwarded message ---------` blocks
FORWARDED_FROM_RE = re.compile(
    r"(?:Forwarded message|Original Message)[\s\S]{0,250}?"
    r"From\s*:\s*([^\n]+)",
    re.IGNORECASE,
)
_ANGLE_ADDR_RE = re.compile(r"<([^<>\s@]+@[^<>\s@]+)>")
_BARE_ADDR_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
HEADER_FETCH_BATCH_SIZE = 50
UID_IN_FETCH_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)


def _format_imap_date(d: datetime.date) -> str:
    """Format an RFC 3501 IMAP `SINCE` date (`DD-Mon-YYYY`) independent of OS locale."""
    return f"{d.day:02d}-{IMAP_MONTHS[d.month - 1]}-{d.year:04d}"


def _first_fetch_payload(data: Any) -> bytes | None:
    """Scan an IMAP FETCH response list for the first payload tuple of length >= 2."""
    if not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def _parse_batched_header_fetch(h_data: Any) -> dict[str, bytes]:
    """Map UID strings to raw header bytes from a batched IMAP `(UID BODY.PEEK[HEADER...])` reply."""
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


# ---------------------------------------------------------------------------
# 1. MIME DECODING, SENDER FILTERING & PHOTO LOGO REJECTION
# ---------------------------------------------------------------------------
def decode_mime_header(value: str | None) -> str:
    """Safely decode RFC 2047 encoded email headers (`Subject`, `From`, filenames)."""
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return value.strip()


def extract_email_addr(raw_from: str) -> str:
    """Return lowercase email address from `Name <user@domain.com>`, including unquoted commas."""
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
    """Extract lowercase sender address using `email.policy.default` structured headers first."""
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
    """
    Check whether outer sender, inner forwarded sender, domain, or subject matches
    configured blacklists. **Blacklist always overrides whitelist.**
    """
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
) -> tuple[bool, str]:
    """
    Distinguish genuine high-resolution event/press photos from HTML email
    signature icons, social media badges, and thin decorative banners (`0` tokens).
    """
    min_kb = int(intake_cfg.get("min_image_size_kb", 15))
    min_w = int(intake_cfg.get("min_image_width_px", 250))
    min_h = int(intake_cfg.get("min_image_height_px", 250))
    skip_words = intake_cfg.get("skip_attachment_name_keywords", [])

    lower_name = filename.lower()
    for kw in skip_words:
        if kw in lower_name:
            return False, f"Filename matches skipped keyword '{kw}'"

    if len(payload) < min_kb * 1024:
        return False, f"Image smaller than {min_kb} KB ({len(payload) // 1024} KB; likely icon)"

    # Inline (or dispositionless) CID images under 60 KB referenced inside HTML `cid:...` are signature logos
    disp_lower = (content_disposition or "").lower()
    clean_cid = content_id.strip("<> ").lower()
    if (
        ("inline" in disp_lower or not disp_lower)
        and clean_cid
        and f"cid:{clean_cid}" in (html_body or "").lower()
        and len(payload) < 60 * 1024
    ):
        return False, "Inline HTML signature CID image"

    # Inspect actual pixel dimensions via PyMuPDF without needing Pillow
    try:
        pix = pymupdf.Pixmap(payload)
        width, height = pix.width, pix.height
        if width < min_w or height < min_h:
            return False, f"Dimensions {width}x{height}px below {min_w}x{min_h}px minimum"
        if height > 0 and (width / height) > 6.0:
            return False, f"Wide banner aspect ratio ({width}x{height}px)"
    except Exception as exc:
        return False, f"Unreadable image header ({exc})"

    return True, "OK"


def extract_email_body(msg: Message) -> tuple[str, str]:
    """
    Extract `(plain_body_text, raw_html_body)` from a parsed MIME `Message`.
    Falls back to stdlib HTML-to-text conversion if the sender sent HTML-only mail.
    """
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
    """Trim standard `-- ` email signatures and `Fwd:` blocks to isolate real body notes."""
    trimmed = trim_boilerplate(body_text)
    # Cut at standard RFC `--` signature separator or mobile `Sent from my iPhone/Galaxy`
    trimmed = re.split(r"\n--\s*\n|\nSent from my (?:iPhone|iPad|Samsung|Galaxy|Android)", trimmed)[0]
    return clean_whitespace(trimmed)


# ---------------------------------------------------------------------------
# 2. CORE BUNDLE INGESTION PIPELINE (USED BY BOTH IMAP & OFFLINE TESTS)
# ---------------------------------------------------------------------------
def ingest_staged_email_bundle(
    *,
    imap_key: str,
    message_id: str | None,
    outer_sender: str,
    forwarded_sender: str | None,
    subject: str,
    received_at: str,
    body_text: str,
    doc_files: list[Path],
    photo_files: list[Path],
    staging_dir: Path,
    config: dict[str, Any],
    ledger: ArchiveLedger,
) -> str:
    """
    Process one staged email directory through Stages 2 & 3:
    1. Multi-format text extraction + English-First selection (or body-only fallback)
    2. Bijoy / scanned-PDF quarantine into `workspace/needs_check/`
    3. 4-Gate Deduplication (`UNIQUE` vs `EXACT_OR_FORMAT_DUP` photo rescue vs
       `SAME_EVENT_DIFF_ANGLE` routing + pre-heading `CAUTION` banner!)

    Returns final disposition code (`ACCEPTED`, `SKIPPED_DUP`, `SAME_EVENT_CHECK`,
    `NEEDS_CHECK`, or `NO_CONTENT`). Always cleans up `staging_dir`.
    """
    intake_cfg = config["intake_and_conversion"]
    dedup_cfg = config["deduplication"]
    bt_cfg = config["batch_trigger"]
    paths = get_paths()

    clean_body_note = strip_signature_for_note(body_text)
    has_doc_attachments = len(doc_files) > 0

    try:
        # Step A: Select best primary document (or promote body-only PR when zero docs attached)
        outcome = extract_and_select_primary(
            doc_files,
            prioritise_english=bool(intake_cfg.get("prioritise_english", True)),
            max_words_single_pr=int(bt_cfg.get("max_words_single_pr", 15000)),
            libreoffice_custom_path=str(intake_cfg.get("libreoffice_custom_path", "")),
        )

        selected = outcome.selected
        body_used_as_pr = False

        if selected is None and not has_doc_attachments:
            if (
                bool(intake_cfg.get("accept_email_body_when_no_doc_attached", True))
                and count_words(clean_body_note) >= 25
            ):
                body_file = staging_dir / "email_body_pr.txt"
                atomic_write_text(body_file, clean_body_note + "\n")
                fallback_outcome = extract_and_select_primary(
                    [body_file],
                    prioritise_english=bool(intake_cfg.get("prioritise_english", True)),
                    max_words_single_pr=int(bt_cfg.get("max_words_single_pr", 15000)),
                )
                selected = fallback_outcome.selected
                body_used_as_pr = selected is not None

        # Step B: Handle emails with zero usable English/UTF-8 text
        if selected is None:
            if not has_doc_attachments and not photo_files:
                ledger.record_seen_email(
                    imap_key=imap_key,
                    message_id=message_id,
                    sender=outer_sender,
                    forwarded_from=forwarded_sender,
                    subject=subject,
                    received_at=received_at,
                    disposition="NO_CONTENT",
                )
                log_event("SKIP_EMPTY", f"No PR document or usable body from {outer_sender} | {subject}")
                return "NO_CONTENT"

            # Quarantine Bijoy-only / scanned PDF / corrupt files WITH their photos intact!
            q_slug = safe_slug(subject or (doc_files[0].stem if doc_files else "Unreadable_PR"))
            q_dir = unique_dir_path(paths.needs_check_dir / today_str(), f"CHECK_{q_slug}")
            _copy_raw_package_to_dir(
                dest_dir=q_dir,
                doc_files=doc_files,
                photo_files=photo_files,
                context_text=_format_email_context(
                    ticket_id="UNASSIGNED (NEEDS_CHECK)",
                    outer_sender=outer_sender,
                    forwarded_sender=forwarded_sender,
                    subject=subject,
                    received_at=received_at,
                    doc_files=doc_files,
                    photo_files=photo_files,
                    body_text=body_text,
                ),
            )
            reasons_str = "\n".join(
                f"  - {fname}: {rsn}" for fname, rsn in outcome.rejected_reasons
            ) or "  - No readable English or UTF-8 Bengali document found (only images or short body)."
            atomic_write_text(
                q_dir / "00_WHY_FLAGGED.txt",
                f"FLAGGED FOR HUMAN CHECK\n"
                f"=======================\n"
                f"Sender    : {outer_sender}\n"
                f"Subject   : {subject}\n"
                f"Received  : {received_at}\n\n"
                f"Reasons:\n{reasons_str}\n",
            )
            ledger.record_seen_email(
                imap_key=imap_key,
                message_id=message_id,
                sender=outer_sender,
                forwarded_from=forwarded_sender,
                subject=subject,
                received_at=received_at,
                disposition="NEEDS_CHECK",
            )
            log_event("NEEDS_CHECK", f"Quarantined '{subject}' -> {q_dir.name}", also_print=True)
            return "NEEDS_CHECK"

        # Step C: Evaluate 4-Gate Deduplication (`Gate 3` + `Gate 4A` + `Gate 4B`)
        decision, norm_sha, shingles, anchors = ledger.evaluate_duplication(
            file_sha256=selected.file_sha256,
            extracted_text=selected.extracted_text,
            dedup_cfg=dedup_cfg,
        )

        # --- Gate 3 / Gate 4A: Exact or Cross-Format Duplicate (`A.docx` vs `C.pdf`) ---
        if decision.kind == "EXACT_OR_FORMAT_DUP" and decision.matched_ticket_id:
            if bool(dedup_cfg.get("rescue_new_photos_from_duplicates", True)) and photo_files:
                ledger.rescue_photos_into_existing_pr(
                    target_ticket_id=decision.matched_ticket_id,
                    candidate_photo_paths=photo_files,
                )
            ledger.record_seen_email(
                imap_key=imap_key,
                message_id=message_id,
                sender=outer_sender,
                forwarded_from=forwarded_sender,
                subject=subject,
                received_at=received_at,
                disposition="SKIPPED_DUP",
                pr_ticket_id=decision.matched_ticket_id,
            )
            log_event(
                "SKIPPED_DUP",
                f"'{selected.original_name}' from {outer_sender} -> {decision.reason}",
                also_print=True,
            )
            return "SKIPPED_DUP"

        # --- Gate 4B: Same Event, Different Angle (`A.docx` vs `B.docx`) ---
        if decision.kind == "SAME_EVENT_DIFF_ANGLE" and decision.matched_ticket_id:
            seq_tag = f"{(decision.matched_seq_num or 0):03d}"
            b_slug = safe_slug(subject or selected.original_path.stem)
            rel_dir = unique_dir_path(
                paths.needs_check_dir / today_str(),
                f"RELATED_TO_{seq_tag}_{b_slug}",
            )
            _copy_raw_package_to_dir(
                dest_dir=rel_dir,
                doc_files=doc_files,
                photo_files=photo_files,
                context_text=_format_email_context(
                    ticket_id=f"RELATED_TO_{decision.matched_ticket_id}",
                    outer_sender=outer_sender,
                    forwarded_sender=forwarded_sender,
                    subject=subject,
                    received_at=received_at,
                    doc_files=doc_files,
                    photo_files=photo_files,
                    body_text=body_text,
                ),
            )
            try:
                rel_nc_path = rel_dir.relative_to(paths.root).as_posix()
            except ValueError:
                rel_nc_path = str(rel_dir)

            atomic_write_text(
                rel_dir / "00_WHY_FLAGGED.txt",
                f"RELATED SAME-EVENT PR (DIFFERENT ANGLE / REWRITE)\n"
                f"=================================================\n"
                f"Primary PR Ticket : {decision.matched_ticket_id} (Story #{seq_tag})\n"
                f"Match Detail      : {decision.reason}\n"
                f"Incoming File     : {selected.original_name}\n"
                f"Incoming Sender   : {outer_sender}\n"
                f"Incoming Subject  : {subject}\n\n"
                f"Action Taken:\n"
                f"  - Kept unmerged here with its original attachments and photos.\n"
                f"  - Added a top-of-page CAUTION banner above the headline of Story #{seq_tag}.\n",
            )

            caution_entry = {
                "related_filename": selected.original_name,
                "sender": outer_sender,
                "subject": subject,
                "needs_check_rel_path": rel_nc_path,
                "received_at": received_at,
            }
            updated_notes, updated_pr_row = ledger.add_caution_note_to_pr(
                target_ticket_id=decision.matched_ticket_id,
                caution_entry=caution_entry,
            )
            if updated_pr_row and updated_pr_row["status"] == "PACKAGED":
                apply_retroactive_caution_to_packaged_pr(updated_pr_row, updated_notes)

            ledger.record_seen_email(
                imap_key=imap_key,
                message_id=message_id,
                sender=outer_sender,
                forwarded_from=forwarded_sender,
                subject=subject,
                received_at=received_at,
                disposition="SAME_EVENT_CHECK",
                pr_ticket_id=decision.matched_ticket_id,
            )
            log_event(
                "SAME_EVENT_PARK",
                f"Parked '{selected.original_name}' -> {rel_nc_path} & flagged {decision.matched_ticket_id}",
                also_print=True,
            )
            return "SAME_EVENT_CHECK"

        # --- UNIQUE PR: Allocate Sequential Ticket ID & Build `workspace/unedited/` Bundle ---
        ticket_id, seq_num, day_date = ledger.allocate_ticket_id()
        bundle_slug = safe_slug(subject or selected.original_path.stem, max_len=45)
        bundle_dir = unique_dir_path(paths.unedited_dir, f"{ticket_id}__{bundle_slug}")
        photos_dest = bundle_dir / "photos"
        source_dest = bundle_dir / "source"
        photos_dest.mkdir(parents=True, exist_ok=True)
        source_dest.mkdir(parents=True, exist_ok=True)

        # 1. Save clean extracted primary text
        atomic_write_text(bundle_dir / "primary_extracted.txt", selected.extracted_text + "\n")

        # 2. Save filtered high-res press photos with sequential prefixes (`photo_01_...`)
        saved_photo_records: list[tuple[str, str]] = []
        seen_batch_img_hashes: set[str] = set()
        for idx, p_file in enumerate(photo_files, start=1):
            raw_img = p_file.read_bytes()
            img_sha = sha256_bytes(raw_img)
            if img_sha in seen_batch_img_hashes:
                continue
            seen_batch_img_hashes.add(img_sha)
            out_photo = unique_file_path(photos_dest, f"photo_{idx:02d}_{p_file.name}")
            atomic_write_bytes(out_photo, raw_img)
            saved_photo_records.append((img_sha, out_photo.name))

        # 3. Save all original document attachments + `00_EMAIL_CONTEXT.txt` inside `source/`
        for d_file in doc_files:
            if d_file.is_file():
                shutil.copy2(str(d_file), str(unique_file_path(source_dest, d_file.name)))
        if body_used_as_pr:
            atomic_write_text(source_dest / "email_body_pr.txt", clean_body_note + "\n")

        context_str = _format_email_context(
            ticket_id=ticket_id,
            outer_sender=outer_sender,
            forwarded_sender=forwarded_sender,
            subject=subject,
            received_at=received_at,
            doc_files=doc_files,
            photo_files=photo_files,
            body_text=body_text,
            selected_name=selected.original_name,
            selected_lang=selected.language,
        )
        atomic_write_text(source_dest / "00_EMAIL_CONTEXT.txt", context_str)

        # 4. Surface `00_EMAIL_BODY_NOTE.txt` at root ONLY when meaningful body notes exist alongside docs
        note_min_words = int(intake_cfg.get("surface_email_body_notes_threshold_words", 8))
        if not body_used_as_pr and count_words(clean_body_note) >= note_min_words:
            atomic_write_text(
                bundle_dir / "00_EMAIL_BODY_NOTE.txt",
                f"EMAIL BODY NOTE / CAPTION ({ticket_id})\n"
                f"Sender  : {outer_sender}\n"
                f"Subject : {subject}\n"
                f"----------------------------------------\n"
                f"{clean_body_note}\n",
            )

        # 5. Commit to SQLite ledger
        ledger.register_ready_pr(
            ticket_id=ticket_id,
            day_date=day_date,
            seq_num=seq_num,
            sender=outer_sender,
            subject=subject,
            primary_filename=selected.original_name,
            detected_language=selected.language,
            word_count=selected.word_count,
            file_sha256=selected.file_sha256,
            norm_text_sha256=norm_sha,
            shingles=shingles,
            anchors=anchors,
            unedited_dir=bundle_dir,
            saved_photos=saved_photo_records,
        )
        ledger.record_seen_email(
            imap_key=imap_key,
            message_id=message_id,
            sender=outer_sender,
            forwarded_from=forwarded_sender,
            subject=subject,
            received_at=received_at,
            disposition="ACCEPTED",
            pr_ticket_id=ticket_id,
        )
        log_event(
            "QUEUED_PR",
            f"{ticket_id} | {selected.original_name} [{selected.language.upper()}, {selected.word_count}w, "
            f"{len(saved_photo_records)} photo(s)] | from {outer_sender}",
            also_print=True,
        )
        return "ACCEPTED"

    finally:
        shutil.rmtree(str(staging_dir), ignore_errors=True)


def _copy_raw_package_to_dir(
    *,
    dest_dir: Path,
    doc_files: list[Path],
    photo_files: list[Path],
    context_text: str,
) -> None:
    """Copy raw attachments, filtered photos, and `00_EMAIL_CONTEXT.txt` into `needs_check/`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(dest_dir / "00_EMAIL_CONTEXT.txt", context_text)
    for f in doc_files:
        if f.is_file():
            shutil.copy2(str(f), str(unique_file_path(dest_dir, f.name)))
    for idx, p in enumerate(photo_files, start=1):
        if p.is_file():
            shutil.copy2(str(p), str(unique_file_path(dest_dir, f"photo_{idx:02d}_{p.name}")))


def _format_email_context(
    *,
    ticket_id: str,
    outer_sender: str,
    forwarded_sender: str | None,
    subject: str,
    received_at: str,
    doc_files: list[Path],
    photo_files: list[Path],
    body_text: str,
    selected_name: str = "N/A",
    selected_lang: str = "N/A",
) -> str:
    """Format a human-friendly `00_EMAIL_CONTEXT.txt` record for `source/`."""
    docs_list = ", ".join(f.name for f in doc_files) or "(none)"
    photos_list = ", ".join(p.name for p in photo_files) or "(none)"
    fwd_line = f"Forwarded From : {forwarded_sender}\n" if forwarded_sender else ""
    return (
        f"OPENDESK_SUBBING EMAIL TRACEABILITY RECORD\n"
        f"=====================================\n"
        f"Ticket ID      : {ticket_id}\n"
        f"Sender (From)  : {outer_sender}\n"
        f"{fwd_line}"
        f"Subject        : {subject}\n"
        f"Received At    : {received_at}\n"
        f"Primary Chosen : {selected_name} (lang={selected_lang})\n"
        f"Doc Files      : {docs_list}\n"
        f"Press Photos   : {photos_list}\n"
        f"=====================================\n\n"
        f"RAW EMAIL BODY:\n"
        f"---------------\n"
        f"{body_text or '(empty email body)'}\n"
    )


# ---------------------------------------------------------------------------
# 3. LIVE IMAP MAILBOX POLLER
# ---------------------------------------------------------------------------
def poll_mailbox(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    ledger: ArchiveLedger,
) -> int:
    """
    Connect to IMAP over SSL, inspect recent emails (`lookback_days`), filter by
    sender whitelist/blacklist, and stage new PR bundles into `workspace/unedited/`.
    Returns the number of newly accepted PR bundles queued in `unedited/`.
    """
    if not secrets.has_valid_imap():
        log_event(
            "IMAP_SKIP",
            "IMAP credentials in .env are missing or still set to example placeholders.",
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
            "config.json `filtering.allowed_senders` has no real email addresses configured; "
            "no emails will be accepted until you add whitelisted sender addresses.",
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
            log_event(
                "IMAP_SEARCH_ERR",
                f"IMAP SEARCH SINCE {since_str} failed with status={status!r}",
                also_print=True,
            )
            return accepted_count
        uids = data[0].split() if (data and data[0]) else []
        key_prefix = f"{folder}:{uidvalidity}:"
        seen_keys = ledger.get_seen_imap_keys(key_prefix, allowed_senders=allowed_senders)
        unseen_uids = [
            uid_b
            for uid_b in uids
            if f"{key_prefix}{uid_b.decode('ascii', errors='ignore')}" not in seen_keys
        ]

        for idx in range(0, len(unseen_uids), HEADER_FETCH_BATCH_SIZE):
            chunk = unseen_uids[idx : idx + HEADER_FETCH_BATCH_SIZE]
            # Step 1: Batched Lightweight Header Peek (`0` attachment download cost)
            h_status, h_data = imap.uid(
                "FETCH",
                b",".join(chunk),
                "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
            )
            if h_status != "OK":
                log_event(
                    "IMAP_HEADER_FETCH_ERR",
                    f"Batched header FETCH failed for {len(chunk)} UID(s) (status={h_status!r})",
                )
                continue
            headers_by_uid = _parse_batched_header_fetch(h_data)

            for uid_bytes in chunk:
                uid_str = uid_bytes.decode("ascii", errors="ignore")
                imap_key = f"{key_prefix}{uid_str}"
                hdr_payload = headers_by_uid.get(uid_str)
                if hdr_payload is None:
                    continue

                hdr_msg = email.message_from_bytes(hdr_payload, policy=email.policy.default)
                msg_id = decode_mime_header(str(hdr_msg.get("Message-ID") or ""))
                outer_sender = _extract_sender_from_header(hdr_msg)
                subject = decode_mime_header(str(hdr_msg.get("Subject") or ""))
                date_hdr = decode_mime_header(str(hdr_msg.get("Date") or "")) or now_iso()

                if ledger.is_email_seen(imap_key, msg_id, ignore_non_whitelist=True):
                    ledger.record_seen_email(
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

                # Enforce strict sender whitelist before downloading full MIME body!
                if outer_sender not in allowed_senders:
                    ledger.record_seen_email(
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

                # Quick outer blacklist check before downloading full body
                blocked, block_reason = is_blacklisted(
                    outer_sender=outer_sender,
                    forwarded_sender=None,
                    subject=subject,
                    filtering_cfg=filt_cfg,
                )
                if blocked:
                    ledger.record_seen_email(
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

                # Step 2: Download full `BODY.PEEK[]` (never flips \Seen unread flag!)
                f_status, f_data = imap.uid("FETCH", uid_bytes, "(BODY.PEEK[])")
                full_payload = _first_fetch_payload(f_data) if f_status == "OK" else None
                if full_payload is None:
                    continue

                full_msg = email.message_from_bytes(full_payload)
                body_text, raw_html = extract_email_body(full_msg)

                # Inspect inner `Fwd:` original sender if enabled
                forwarded_sender: str | None = None
                if bool(filt_cfg.get("inspect_forwarded_headers", True)) and body_text:
                    fwd_match = FORWARDED_FROM_RE.search(body_text[:2500])
                    if fwd_match:
                        parsed_fwd = extract_email_addr(fwd_match.group(1))
                        forwarded_sender = parsed_fwd or None

                if forwarded_sender:
                    blocked_inner, inner_reason = is_blacklisted(
                        outer_sender=outer_sender,
                        forwarded_sender=forwarded_sender,
                        subject=subject,
                        filtering_cfg=filt_cfg,
                    )
                    if blocked_inner:
                        ledger.record_seen_email(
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

                # Step 3: Extract attachments into isolated `.staging_mail/` directory
                staging_dir = get_paths().staging_mail_dir / f"mail_{uid_str}_{uuid.uuid4().hex[:8]}"
                staging_docs_dir = staging_dir / "docs"
                staging_photos_dir = staging_dir / "photos"
                staging_docs_dir.mkdir(parents=True, exist_ok=True)
                staging_photos_dir.mkdir(parents=True, exist_ok=True)

                doc_files: list[Path] = []
                photo_files: list[Path] = []
                bijoy_skipped_files: list[Path] = []

                for part in full_msg.walk():
                    if part.get_content_maintype() == "multipart":
                        continue
                    raw_fname = decode_mime_header(part.get_filename())
                    ctype = part.get_content_type().lower()

                    # Synthesize filename for unnamed inline image parts if needed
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
                        # If filename explicitly mentions `bijoy`/`sutonny`, keep a copy ONLY in case
                        # zero other readable files exist (so `needs_check/` receives it!).
                        if any(kw in clean_fname.lower() for kw in ("bijoy", "sutonny")):
                            bj_path = unique_file_path(staging_docs_dir, clean_fname)
                            atomic_write_bytes(bj_path, payload)
                            bijoy_skipped_files.append(bj_path)
                            continue

                        d_path = unique_file_path(staging_docs_dir, clean_fname)
                        atomic_write_bytes(d_path, payload)
                        doc_files.append(d_path)

                    elif ext in img_exts:
                        disp = (part.get("Content-Disposition") or "").lower()
                        cid = part.get("Content-ID") or ""
                        ok_photo, _ = is_valid_press_photo(
                            filename=clean_fname,
                            content_disposition=disp,
                            content_id=cid,
                            payload=payload,
                            html_body=raw_html,
                            intake_cfg=intake_cfg,
                        )
                        if ok_photo:
                            p_path = unique_file_path(staging_photos_dir, clean_fname)
                            atomic_write_bytes(p_path, payload)
                            photo_files.append(p_path)

                # If an email ONLY had Bijoy files (zero non-Bijoy docs), pass them so Step B
                # quarantines the Bijoy file + its photos into `needs_check/`!
                effective_docs = doc_files if doc_files else bijoy_skipped_files

                disposition = ingest_staged_email_bundle(
                    imap_key=imap_key,
                    message_id=msg_id,
                    outer_sender=outer_sender,
                    forwarded_sender=forwarded_sender,
                    subject=subject,
                    received_at=date_hdr,
                    body_text=body_text,
                    doc_files=effective_docs,
                    photo_files=photo_files,
                    staging_dir=staging_dir,
                    config=config,
                    ledger=ledger,
                )

                if disposition == "ACCEPTED":
                    accepted_count += 1
                if move_folder and disposition in ("ACCEPTED", "SKIPPED_DUP", "SAME_EVENT_CHECK", "NEEDS_CHECK"):
                    uids_to_move.append(uid_bytes)

        # Optional folder move ONLY when user explicitly sets `leave_untouched_in_inbox = false`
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

    except Exception as exc:
        log_event("IMAP_ERROR", f"{type(exc).__name__}: {exc}", also_print=True)
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass

    return accepted_count
