"""
pipeline/intake_imap.py — MIME Header/Body Helpers & Read-Only IMAP Poller
==========================================================================
Provides RFC 2047 header decoding, sender/forwarded-header extraction,
blacklist & press-photo filtering, and the read-only `BODY.PEEK` IMAP poller.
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
import ssl
from typing import Any, Callable

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from .config import Secrets, parse_collect_since
from .extractor import clean_whitespace, html_to_plain_text, trim_boilerplate
from .store import DeskStore
from .utils import guess_mime, log_event, now_iso, safe_filename

FORWARDED_FROM_RE = re.compile(
    r"(?:Forwarded message|Original Message)[\s\S]{0,250}?From\s*:\s*([^\n]+)",
    re.IGNORECASE,
)
_ANGLE_ADDR_RE = re.compile(r"<([^<>\s@]+@[^<>\s@]+)>")
_BARE_ADDR_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
HEADER_FETCH_BATCH_SIZE = 50
UID_IN_FETCH_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)


def _parse_email_date(raw_date: str) -> datetime.datetime:
    """Parse an RFC 2822/5322 email Date header into a local naive seconds-precision `datetime`."""
    val = (raw_date or "").strip()
    if not val:
        return datetime.datetime.now().replace(microsecond=0)
    try:
        dt = email.utils.parsedate_to_datetime(val)
        if dt.tzinfo is not None:
            return dt.astimezone().replace(tzinfo=None, microsecond=0)
        parsed_tz = email.utils.parsedate_tz(val)
        if parsed_tz is not None and parsed_tz[9] == 0:
            return (
                dt.replace(tzinfo=datetime.timezone.utc)
                .astimezone()
                .replace(tzinfo=None, microsecond=0)
            )
        return dt.replace(microsecond=0)
    except Exception:
        return datetime.datetime.now().replace(microsecond=0)


def _parse_email_date_iso(raw_date: str) -> str:
    """Parse an RFC 2822/5322 email Date header into consistent local ISO-8601 format."""
    return _parse_email_date(raw_date).isoformat(timespec="seconds")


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
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            continue
        raw_bytes = bytes(payload)
        charset = part.get_content_charset() or "utf-8"
        try:
            decoded = raw_bytes.decode(charset, errors="replace")
        except LookupError:
            decoded = raw_bytes.decode("utf-8", errors="replace")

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


def _build_ssl_context(secrets: Secrets) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not secrets.imap_ssl_verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def test_imap_connection_impl(
    secrets: Secrets,
    imap_folder: str = "INBOX",
    *,
    imap_cls: Any = imaplib.IMAP4_SSL,
) -> tuple[bool, str]:
    """Read-only IMAP login & folder select test for the Settings UI."""
    if not secrets.has_valid_imap():
        return False, "IMAP host, email address, or password is missing or still set to placeholders."
    ctx = _build_ssl_context(secrets)
    imap: Any = None
    try:
        imap = imap_cls(secrets.imap_host, secrets.imap_port, ssl_context=ctx, timeout=15)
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


def _extract_mime_attachments(
    full_msg: Message,
    raw_html: str,
    doc_exts: set[str],
    img_exts: set[str],
    intake_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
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
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            continue
        payload_bytes = bytes(payload)

        if ext in doc_exts:
            item = {"filename": clean_fname, "bytes": payload_bytes, "mime_type": ctype or guess_mime(clean_fname)}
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
                payload=payload_bytes,
                html_body=raw_html,
                intake_cfg=intake_cfg,
            )
            if ok_photo:
                photo_items.append(
                    {
                        "filename": clean_fname,
                        "bytes": payload_bytes,
                        "mime_type": ctype or guess_mime(clean_fname, "image/jpeg"),
                        "width_px": w,
                        "height_px": h,
                    }
                )

    return (doc_items if doc_items else bijoy_docs), photo_items


def _move_processed_uids(imap: Any, move_folder: str, uids_to_move: list[bytes]) -> None:
    imap.create(f'"{move_folder}"')
    imap.subscribe(f'"{move_folder}"')
    copied_uids: list[bytes] = []
    for uid_b in uids_to_move:
        cp_stat, _ = imap.uid("COPY", uid_b, f'"{move_folder}"')
        if cp_stat == "OK":
            st_stat, _ = imap.uid("STORE", uid_b, "+FLAGS", "\\Deleted")
            if st_stat == "OK":
                copied_uids.append(uid_b)
    if not copied_uids:
        return
    caps = {
        (c.decode("ascii", errors="ignore") if isinstance(c, (bytes, bytearray)) else str(c)).upper()
        for c in (getattr(imap, "capabilities", ()) or ())
    }
    if "UIDPLUS" in caps:
        imap.uid("EXPUNGE", b",".join(copied_uids))
    else:
        log_event(
            "IMAP_UIDPLUS_MISSING",
            f"UIDPLUS unsupported; skipping selective EXPUNGE of {len(copied_uids)} moved message(s)",
        )


def _process_unseen_uid(
    *,
    imap: Any,
    uid_bytes: bytes,
    imap_key: str,
    hdr_payload: bytes,
    allowed_senders: set[str],
    doc_exts: set[str],
    img_exts: set[str],
    config: dict[str, Any],
    store: DeskStore,
    seen_keys: set[str],
    ingest_fn: Callable[..., dict[str, Any]],
    readonly: bool = True,
    collect_since_dt: datetime.datetime | None = None,
) -> str | None:
    """Process one unseen IMAP UID; return final disposition if ingested, else None."""
    filt_cfg = config["filtering"]
    intake_cfg = config["intake_and_conversion"]

    hdr_msg = email.message_from_bytes(hdr_payload, policy=email.policy.default)
    msg_id = decode_mime_header(str(hdr_msg.get("Message-ID") or ""))
    outer_sender = _extract_sender_from_header(hdr_msg)
    subject = decode_mime_header(str(hdr_msg.get("Subject") or ""))
    msg_dt = _parse_email_date(decode_mime_header(str(hdr_msg.get("Date") or "")))
    date_hdr = msg_dt.isoformat(timespec="seconds")

    if collect_since_dt is not None and msg_dt < collect_since_dt:
        store.record_seen_email(
            imap_key=imap_key, message_id=msg_id, sender=outer_sender,
            forwarded_from=None, subject=subject, received_at=date_hdr, disposition="BEFORE_CUTOFF",
        )
        seen_keys.add(imap_key)
        return None

    if store.is_email_seen(imap_key, msg_id, ignore_non_whitelist=True):
        store.record_seen_email(
            imap_key=imap_key, message_id=msg_id, sender=outer_sender or "unknown",
            forwarded_from=None, subject=subject, received_at=date_hdr, disposition="SKIPPED_DUP",
        )
        seen_keys.add(imap_key)
        return None

    if outer_sender not in allowed_senders:
        store.record_seen_email(
            imap_key=imap_key, message_id=msg_id, sender=outer_sender,
            forwarded_from=None, subject=subject, received_at=date_hdr, disposition="NON_WHITELIST",
        )
        seen_keys.add(imap_key)
        return None

    blocked, block_reason = is_blacklisted(
        outer_sender=outer_sender, forwarded_sender=None, subject=subject, filtering_cfg=filt_cfg,
    )
    if blocked:
        store.record_seen_email(
            imap_key=imap_key, message_id=msg_id, sender=outer_sender,
            forwarded_from=None, subject=subject, received_at=date_hdr, disposition="BLOCKED",
        )
        log_event("MAIL_BLOCKED", f"{outer_sender} | {block_reason} | {subject}")
        return None

    fetch_spec = "(BODY.PEEK[])" if readonly else "(BODY[])"
    f_status, f_data = imap.uid("FETCH", uid_bytes, fetch_spec)
    full_payload = _first_fetch_payload(f_data) if f_status == "OK" else None
    if full_payload is None:
        return None

    full_msg = email.message_from_bytes(full_payload)
    body_text, raw_html = extract_email_body(full_msg)

    forwarded_sender: str | None = None
    if bool(filt_cfg.get("inspect_forwarded_headers", True)) and body_text:
        fwd_match = FORWARDED_FROM_RE.search(body_text[:2500])
        if fwd_match:
            forwarded_sender = extract_email_addr(fwd_match.group(1)) or None

    if forwarded_sender:
        blocked_inner, inner_reason = is_blacklisted(
            outer_sender=outer_sender, forwarded_sender=forwarded_sender,
            subject=subject, filtering_cfg=filt_cfg,
        )
        if blocked_inner:
            store.record_seen_email(
                imap_key=imap_key, message_id=msg_id, sender=outer_sender,
                forwarded_from=forwarded_sender, subject=subject, received_at=date_hdr, disposition="BLOCKED",
            )
            log_event("FWD_BLOCKED", f"Fwd from {forwarded_sender} | {inner_reason}")
            return None

    effective_docs, photo_items = _extract_mime_attachments(full_msg, raw_html, doc_exts, img_exts, intake_cfg)
    res = ingest_fn(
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
    return res["disposition"]


def poll_mailbox_impl(
    *,
    config: dict[str, Any],
    secrets: Secrets,
    store: DeskStore,
    imap_cls: Any,
    ingest_fn: Callable[..., dict[str, Any]],
) -> int:
    """Poll IMAP over SSL (`BODY.PEEK`) and ingest new whitelisted press releases."""
    if not secrets.has_valid_imap():
        log_event("IMAP_SKIP", "IMAP credentials in .env are missing or set to placeholders.", also_print=True)
        return 0

    mb_cfg = config["mailbox"]
    allowed_senders = set(config["filtering"].get("allowed_senders", []))
    if not allowed_senders:
        log_event("WHITELIST_WARN", "filtering.allowed_senders is empty; no emails will be accepted.", also_print=True)
        return 0

    folder = mb_cfg.get("imap_folder", "INBOX")
    readonly = bool(mb_cfg.get("leave_untouched_in_inbox", True))
    move_folder = "" if readonly else str(mb_cfg.get("optional_move_to_folder", "")).strip()
    lookback_days = max(1, int(mb_cfg.get("lookback_days", 5)))
    doc_exts = set(config["intake_and_conversion"].get("doc_extensions", []))
    img_exts = set(config["intake_and_conversion"].get("image_extensions", []))

    imap: Any = None
    accepted_count = 0
    uids_to_move: list[bytes] = []

    try:
        collect_since_dt = parse_collect_since(str(mb_cfg.get("collect_since", "") or ""))
        collect_since_iso = (
            collect_since_dt.isoformat(timespec="seconds") if collect_since_dt is not None else ""
        )

        imap = imap_cls(secrets.imap_host, secrets.imap_port, ssl_context=_build_ssl_context(secrets), timeout=30)
        imap.login(secrets.email_address, secrets.email_password)

        sel_status, _ = imap.select(f'"{folder}"', readonly=readonly)
        if sel_status != "OK":
            raise RuntimeError(f"Cannot select IMAP folder '{folder}'")

        uidvalidity_raw = imap.response("UIDVALIDITY")[1]
        uidvalidity = (uidvalidity_raw[0] if uidvalidity_raw and uidvalidity_raw[0] else b"0").decode()
        if collect_since_dt is not None:
            since_date = collect_since_dt.date() - datetime.timedelta(days=1)
        else:
            since_date = datetime.date.today() - datetime.timedelta(days=lookback_days)
        since_str = _format_imap_date(since_date)
        status, data = imap.uid("SEARCH", None, "SINCE", since_str)
        if status != "OK":
            log_event("IMAP_SEARCH_ERR", f"IMAP SEARCH SINCE {since_str} failed ({status!r})", also_print=True)
            return accepted_count

        uids = data[0].split() if (data and data[0]) else []
        key_prefix = f"{folder}:{uidvalidity}:"
        seen_keys = store.get_known_imap_keys(
            key_prefix,
            allowed_senders=allowed_senders,
            collect_since=collect_since_iso,
        )
        unseen_uids = [
            u for u in uids if f"{key_prefix}{u.decode('ascii', errors='ignore')}" not in seen_keys
        ]

        for idx in range(0, len(unseen_uids), HEADER_FETCH_BATCH_SIZE):
            chunk = unseen_uids[idx : idx + HEADER_FETCH_BATCH_SIZE]
            h_status, h_data = imap.uid(
                "FETCH", b",".join(chunk), "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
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
                try:
                    disp_code = _process_unseen_uid(
                        imap=imap, uid_bytes=uid_bytes, imap_key=imap_key, hdr_payload=hdr_payload,
                        allowed_senders=allowed_senders, doc_exts=doc_exts, img_exts=img_exts,
                        config=config, store=store, seen_keys=seen_keys, ingest_fn=ingest_fn,
                        readonly=readonly, collect_since_dt=collect_since_dt,
                    )
                    if disp_code == "ACCEPTED":
                        accepted_count += 1
                    if move_folder and disp_code in ("ACCEPTED", "SKIPPED_DUP", "SAME_EVENT_CHECK", "NEEDS_CHECK"):
                        uids_to_move.append(uid_bytes)
                except (imaplib.IMAP4.abort, OSError):
                    raise
                except Exception as msg_exc:
                    err_detail = f"UID {uid_str}: {type(msg_exc).__name__}: {msg_exc}"
                    log_event("IMAP_MSG_ERR", err_detail, also_print=True)
                    store.log_activity("IMAP_MSG_ERR", err_detail)
                    try:
                        store.record_seen_email(
                            imap_key=imap_key, message_id=None, sender="unknown",
                            forwarded_from=None, subject="", received_at=now_iso(), disposition="ERROR",
                        )
                        seen_keys.add(imap_key)
                    except Exception:
                        pass

        if move_folder and uids_to_move and not readonly:
            _move_processed_uids(imap, move_folder, uids_to_move)

        store.kv_set("last_poll_state", {"last_poll_at": now_iso(), "status": "ok", "accepted": accepted_count})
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
