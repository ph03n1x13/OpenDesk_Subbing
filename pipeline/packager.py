"""
pipeline/packager.py — Batch Delimiter Parser, Story Folder Builder & Caution Updater
=====================================================================================
Handles deterministic post-LLM packaging (`0` LLM tokens):
1. Builds `state/.staging/batch_in.txt` & `batch_manifest.json` from queued PR bundles.
2. Parses `<<<OUT_START | id: NN | ticket: ...>>> ... <<<OUT_END...>>>` blocks.
3. Assembles human-ready story directories in `workspace/ready_for_cms/YYYY-MM-DD/`:
     `<NNN>_<Edited_Headline_Slug>/`
     ├── `<Edited_Headline_Slug>.docx`       (Newsroom A4 Word doc + Caution/Stats/Flags)
     ├── `<Edited_Headline_Slug>_clean.txt`  (Headline + Body ONLY for quick CMS paste)
     ├── `00_EMAIL_BODY_NOTE.txt`            (Included ONLY if sender wrote body captions/notes)
     ├── `photo_01_...jpg`                   (Exact unedited press photos at folder root)
     └── `source/`                           (`00_EMAIL_CONTEXT.txt` + original files + `edited_raw.txt`)
4. Self-heals partial batches: if 4 of 5 stories parse cleanly and 1 truncates,
   packages the 4 immediately and leaves only the 1 failed bundle in `unedited/` to retry.
5. Supports **Retroactive Pre-Heading Caution Updates**: if `B.docx` (same event, new angle)
   arrives hours *after* `A` was already packaged in `ready_for_cms/`, rebuilds `A`'s `.docx`
   in `< 50 ms` (`0` tokens) with the red `CAUTION` box above `A`'s Headline!
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from typing import Any

from .export_docx import upsert_caution_box_in_docx, write_story_outputs
from .ledger import ArchiveLedger
from .utils import (
    NEEDS_CHECK_DIR,
    PROJECT_ROOT,
    READY_FOR_CMS_DIR,
    STAGING_BATCH_DIR,
    atomic_write_text,
    get_paths,
    log_event,
    now_iso,
    safe_slug,
    today_str,
    unique_dir_path,
    unique_file_path,
)

BATCH_IN_FILE = STAGING_BATCH_DIR / "batch_in.txt"
BATCH_MANIFEST_FILE = STAGING_BATCH_DIR / "batch_manifest.json"
BATCH_OUT_FILE = STAGING_BATCH_DIR / "batch_out.txt"

MAX_ITEM_RETRIES = 5

OUT_BLOCK_RE = re.compile(
    r"<<<OUT_START\s*\|([^>]+)>>>\s*\n((?:(?!<<<OUT_START).)*?)\s*<<<OUT_END(?:\s*\|[^>]*)?>>>",
    re.DOTALL,
)


def _parse_header_meta(raw_meta: str) -> dict[str, str]:
    """Parse `id: 01 | ticket: PR-20261204-001` into a dictionary."""
    meta: dict[str, str] = {}
    for part in raw_meta.split("|"):
        if ":" in part:
            k, v = part.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    return meta


def _sanitize_for_batch_prompt(text: str) -> str:
    """Neutralize delimiter tokens inside untrusted PR copy before staging into `batch_in.txt`."""
    return text.replace("<<<", "«««").replace(">>>", "»»»")


def stage_batch_input(slice_records: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """
    Build `state/.staging/batch_in.txt` and `batch_manifest.json` from a slice of
    `READY_FOR_BATCH` PR records. Returns `(batch_prompt_text, valid_manifest_items)`.
    """
    paths = get_paths()
    paths.staging_batch_dir.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    manifest_items: list[dict[str, Any]] = []

    for idx, pr_rec in enumerate(slice_records, start=1):
        u_dir = Path(pr_rec["unedited_dir"] or "")
        extracted_file = u_dir / "primary_extracted.txt"
        if not u_dir.is_dir() or not extracted_file.is_file():
            continue

        text = extracted_file.read_text(encoding="utf-8").strip()
        if not text:
            continue

        item_id = f"{idx:02d}"
        ticket_id = pr_rec["ticket_id"]
        words = len(text.split())

        header = (
            f"<<<PR_START | id: {item_id} | ticket: {ticket_id} "
            f"| lang: {pr_rec['detected_language']} | words: {words}>>>"
        )
        footer = f"<<<PR_END | id: {item_id}>>>"
        blocks.append(f"{header}\n{_sanitize_for_batch_prompt(text)}\n{footer}")

        manifest_items.append(
            {
                "id": item_id,
                "ticket_id": ticket_id,
                "day_date": pr_rec["day_date"],
                "seq_num": int(pr_rec["seq_num"]),
                "subject": pr_rec["subject"],
                "unedited_dir": str(u_dir),
                "words": words,
            }
        )

    if not manifest_items:
        return "", []

    batch_prompt = "\n\n".join(blocks) + "\n"
    atomic_write_text(paths.batch_in_file, batch_prompt)
    atomic_write_text(
        paths.batch_manifest_file,
        json.dumps(
            {
                "created_at": now_iso(),
                "item_count": len(manifest_items),
                "total_words": sum(it["words"] for it in manifest_items),
                "items": manifest_items,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
    )
    return batch_prompt, manifest_items


def package_batch_output(
    raw_llm_output: str,
    manifest_items: list[dict[str, Any]],
    ledger: ArchiveLedger,
) -> tuple[int, int]:
    """
    Validate and package each `<<<OUT_START ...>>>` story block from `raw_llm_output`.
    Returns `(packaged_count, failed_count)`.
    """
    paths = get_paths()
    paths.staging_batch_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(paths.batch_out_file, raw_llm_output.strip() + "\n")

    normalized_out = raw_llm_output.replace("\r\n", "\n").replace("\r", "\n")
    by_ticket: dict[str, str] = {}
    by_id: dict[str, tuple[str | None, str]] = {}
    ambiguous_ids: set[str] = set()

    for match in OUT_BLOCK_RE.finditer(normalized_out):
        meta = _parse_header_meta(match.group(1))
        body = match.group(2).strip()
        block_ticket = meta.get("ticket") or None
        if block_ticket:
            by_ticket[block_ticket] = body
        if "id" in meta:
            norm_id = meta["id"].zfill(2)
            if norm_id in by_id:
                ambiguous_ids.add(norm_id)
            else:
                by_id[norm_id] = (block_ticket, body)

    # Fetch fresh caution notes from SQLite in case a `B.docx` arrived while the batch ran
    ready_lookup = {r["ticket_id"]: r for r in ledger.get_ready_prs()}
    manifest_tickets = {str(it["ticket_id"]) for it in manifest_items}

    packaged_count = 0
    failed_count = 0

    for item in manifest_items:
        item_id = str(item["id"]).zfill(2)
        ticket_id = item["ticket_id"]
        seq_num = int(item["seq_num"])
        day_date = item["day_date"]
        u_dir = Path(item["unedited_dir"])

        fresh_rec = ready_lookup.get(ticket_id)
        if fresh_rec is None:
            log_event(
                "PACKAGE_SKIP",
                f"{ticket_id} is no longer READY_FOR_BATCH; skipping.",
            )
            continue
        if not u_dir.is_dir():
            log_event(
                "PACKAGE_SKIP",
                f"{ticket_id} unedited directory missing ({u_dir}); skipping.",
                also_print=True,
            )
            continue

        edited_body = by_ticket.get(ticket_id)
        if not edited_body and item_id in by_id and item_id not in ambiguous_ids:
            block_ticket, candidate_body = by_id[item_id]
            if (
                block_ticket is None
                or block_ticket == ticket_id
                or block_ticket not in manifest_tickets
            ):
                edited_body = candidate_body

        if not edited_body or len(edited_body.split()) < 12:
            failed_count += 1
            retries = ledger.increment_retry(ticket_id)
            log_event(
                "PACKAGE_MISS",
                f"{ticket_id} missing/short in LLM batch output (retry {retries}/{MAX_ITEM_RETRIES})",
                also_print=True,
            )
            if retries >= MAX_ITEM_RETRIES and u_dir.is_dir():
                _quarantine_exhausted_bundle(u_dir, ticket_id, ledger)
            continue

        caution_notes: list[dict[str, str]] = json.loads(
            fresh_rec.get("caution_notes_json") or "[]"
        )

        try:
            final_dir, final_docx = _assemble_story_folder(
                unedited_dir=u_dir,
                day_date=day_date,
                seq_num=seq_num,
                fallback_subject=item["subject"],
                raw_edited_text=edited_body,
                caution_notes=caution_notes,
            )
            ledger.mark_packaged(
                ticket_id=ticket_id,
                output_dir=final_dir,
                output_docx_path=final_docx,
            )
            # Clean up original `unedited/` bundle only AFTER `final_docx` is verified on disk
            if u_dir.is_dir():
                shutil.rmtree(str(u_dir), ignore_errors=True)

            packaged_count += 1
            try:
                rel_folder = final_dir.relative_to(paths.root).as_posix()
            except ValueError:
                rel_folder = str(final_dir)
            log_event("PACKAGED_OK", f"{ticket_id} -> {rel_folder}", also_print=True)

        except Exception as exc:
            failed_count += 1
            retries = ledger.increment_retry(ticket_id)
            log_event(
                "PACKAGE_ERR",
                f"{ticket_id} failed folder assembly ({exc}) [retry {retries}/{MAX_ITEM_RETRIES}]",
                also_print=True,
            )
            if retries >= MAX_ITEM_RETRIES and u_dir.is_dir():
                _quarantine_exhausted_bundle(u_dir, ticket_id, ledger)

    # Remove `.staging/` temp files when every item in the slice succeeded
    if failed_count == 0:
        for tmp in (paths.batch_in_file, paths.batch_manifest_file, paths.batch_out_file):
            tmp.unlink(missing_ok=True)

    return packaged_count, failed_count


def _assemble_story_folder(
    *,
    unedited_dir: Path,
    day_date: str,
    seq_num: int,
    fallback_subject: str,
    raw_edited_text: str,
    caution_notes: list[dict[str, str]],
) -> tuple[Path, Path]:
    """
    Build the final human-review directory inside a temporary folder first, verify
    all outputs, and move it into `workspace/ready_for_cms/YYYY-MM-DD/<NNN>_<Headline_Slug>/`.
    """
    # Peek headline from first non-empty line to name the folder & `.docx` cleanly
    first_line = next(
        (ln.strip().lstrip("#").strip() for ln in raw_edited_text.splitlines() if ln.strip()),
        fallback_subject,
    )
    headline_slug = safe_slug(first_line, max_len=55, fallback=safe_slug(fallback_subject, max_len=55))
    folder_name = f"{seq_num:03d}_{headline_slug}"

    day_parent = get_paths().ready_for_cms_dir / day_date
    final_dir = unique_dir_path(day_parent, folder_name)
    staging_target = day_parent / f".building_{final_dir.name}"
    if staging_target.exists():
        shutil.rmtree(str(staging_target), ignore_errors=True)
    staging_target.mkdir(parents=True, exist_ok=True)

    try:
        docx_path = staging_target / f"{headline_slug}.docx"
        clean_txt_path = staging_target / f"{headline_slug}_clean.txt"

        # 1. Write styled `.docx` + clean CMS `.txt`
        write_story_outputs(
            raw_edited_text,
            docx_path=docx_path,
            clean_txt_path=clean_txt_path,
            caution_notes=caution_notes,
            fallback_title=first_line,
        )

        # 2. Copy unedited press photos directly into the story folder root
        photos_src = unedited_dir / "photos"
        if photos_src.is_dir():
            for photo in sorted(photos_src.iterdir()):
                if photo.is_file() and not photo.name.startswith("."):
                    dest_photo = unique_file_path(staging_target, photo.name)
                    shutil.copy2(str(photo), str(dest_photo))

        # 3. Surface `00_EMAIL_BODY_NOTE.txt` at root ONLY if meaningful body/caption note exists
        body_note = unedited_dir / "00_EMAIL_BODY_NOTE.txt"
        if body_note.is_file():
            shutil.copy2(str(body_note), str(staging_target / "00_EMAIL_BODY_NOTE.txt"))

        # 4. If `caution_notes` already exists at build time, place a visible root alert marker too
        if caution_notes:
            _write_root_caution_marker(staging_target, caution_notes)

        # 5. Copy `source/` subfolder + save `edited_raw.txt` for instant retroactive caution rebuilds
        dest_source = staging_target / "source"
        dest_source.mkdir(parents=True, exist_ok=True)
        src_source = unedited_dir / "source"
        if src_source.is_dir():
            for item in sorted(src_source.iterdir()):
                if item.is_file() and not item.name.startswith(".converted_"):
                    shutil.copy2(str(item), str(unique_file_path(dest_source, item.name)))
        atomic_write_text(dest_source / "edited_raw.txt", raw_edited_text.strip() + "\n")

        # 6. Atomic directory promotion
        staging_target.replace(final_dir)
        return final_dir, final_dir / docx_path.name

    except Exception:
        shutil.rmtree(str(staging_target), ignore_errors=True)
        raise


def _write_root_caution_marker(story_dir: Path, caution_notes: list[dict[str, str]]) -> None:
    """Write `00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt` at story root for instant visibility."""
    lines = [
        "CAUTION — RELATED SAME-EVENT PR PARKED IN needs_check/",
        "======================================================",
        "Another press release covering this same event from a different angle/wording",
        "was received and parked in `workspace/needs_check/` without auto-merging.",
        "Please review it for additional quotes, figures, or angles before CMS upload:",
        "",
    ]
    for idx, note in enumerate(caution_notes, start=1):
        lines.append(f"{idx}. File   : {note.get('related_filename', 'N/A')}")
        lines.append(f"   Sender : {note.get('sender', 'N/A')}")
        lines.append(f"   Subject: {note.get('subject', 'N/A')}")
        lines.append(f"   Folder : {note.get('needs_check_rel_path', 'N/A')}")
        lines.append("")
    atomic_write_text(story_dir / "00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt", "\n".join(lines))


def apply_retroactive_caution_to_packaged_pr(
    pr_row: Any,
    caution_notes: list[dict[str, str]],
) -> bool:
    """
    Called when `A` was ALREADY edited & moved to `workspace/ready_for_cms/` earlier
    in the day, and a related same-event `B.docx` arrives hours later!
    Prepends/updates the crimson `CAUTION` box directly inside `A`'s existing `.docx`
    to preserve human copy-edits, falling back to `source/edited_raw.txt` only if
    the `.docx` file is missing.
    """
    out_dir_str = pr_row["output_dir"] if pr_row else None
    out_docx_str = pr_row["output_docx_path"] if pr_row else None
    if not out_dir_str or not out_docx_str:
        return False

    out_dir = Path(out_dir_str)
    out_docx = Path(out_docx_str)
    raw_saved = out_dir / "source" / "edited_raw.txt"
    if not out_dir.is_dir() or (not out_docx.is_file() and not raw_saved.is_file()):
        # Editor may have already dragged `A`'s folder to `uploaded_to_cms/`
        return False

    try:
        if out_docx.is_file():
            upsert_caution_box_in_docx(out_docx, caution_notes)
        else:
            raw_edited_text = raw_saved.read_text(encoding="utf-8")
            write_story_outputs(
                raw_edited_text,
                docx_path=out_docx,
                clean_txt_path=None,  # Keep `_clean.txt` untouched & pure
                caution_notes=caution_notes,
                fallback_title=out_docx.stem,
            )
        _write_root_caution_marker(out_dir, caution_notes)
        log_event(
            "RETRO_CAUTION",
            f"Injected pre-heading CAUTION box into already-packaged {out_docx.name}",
            also_print=True,
        )
        return True
    except PermissionError:
        # Even if `A.docx` is currently locked open in Microsoft Word on Windows,
        # drop the root `00_CAUTION...txt` marker so the editor sees it in Explorer!
        _write_root_caution_marker(out_dir, caution_notes)
        log_event(
            "RETRO_LOCKED",
            f"{out_docx.name} open in Word; wrote 00_CAUTION marker in {out_dir.name}",
            also_print=True,
        )
        return False


def _quarantine_exhausted_bundle(
    unedited_dir: Path,
    ticket_id: str,
    ledger: ArchiveLedger,
) -> None:
    """Move a bundle that failed 5 consecutive LLM output attempts to `needs_check/`."""
    dest = unique_dir_path(
        get_paths().needs_check_dir / today_str(),
        f"LLM_RETRY_EXHAUSTED_{unedited_dir.name}",
    )
    shutil.move(str(unedited_dir), str(dest))
    atomic_write_text(
        dest / "00_WHY_FLAGGED.txt",
        f"Ticket ID : {ticket_id}\n"
        f"Reason    : Failed LLM output block validation {MAX_ITEM_RETRIES} times.\n"
        f"Timestamp : {now_iso()}\n",
    )
    ledger.mark_needs_check_from_retry(ticket_id)
    log_event("QUARANTINED", f"{ticket_id} moved to {dest.name} after {MAX_ITEM_RETRIES} retries", also_print=True)
