"""
pipeline/intake_upload.py — Manual Upload & Batch `.zip` PR Ingestion
=====================================================================
Unpacks `.zip` archives safely (skipping `__MACOSX`/hidden files and enforcing
file-count / uncompressed-size caps), classifies documents vs press photos,
and pairs photos to documents by normalized filename stem in multi-PR batch mode.
"""

from __future__ import annotations

import difflib
import io
from pathlib import Path
import re
from typing import Any, Callable
import zipfile

from .intake_imap import _guess_mime, is_valid_press_photo
from .store import DeskStore
from .utils import safe_filename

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


def _classify_uploaded_files(
    expanded_files: list[tuple[str, bytes]],
    intake_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    """Split uploaded files into `(doc_items, bijoy_docs, photo_items, skipped_photos)`."""
    doc_exts = set(intake_cfg.get("doc_extensions", []))
    img_exts = set(intake_cfg.get("image_extensions", []))
    upload_photo_cfg = {**intake_cfg, "skip_attachment_name_keywords": []}

    doc_items: list[dict[str, Any]] = []
    bijoy_docs: list[dict[str, Any]] = []
    photo_items: list[dict[str, Any]] = []
    skipped_photos = 0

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

    return doc_items, bijoy_docs, photo_items, skipped_photos


def _ingest_batched_groups(
    *,
    distinct_stems: list[str],
    doc_items: list[dict[str, Any]],
    bijoy_docs: list[dict[str, Any]],
    photo_items: list[dict[str, Any]],
    raw_text: str,
    clean_sender: str,
    warnings: list[str],
    config: dict[str, Any],
    store: DeskStore,
    ingest_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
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
        res = ingest_fn(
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


def ingest_uploaded_pr_impl(
    *,
    files: list[tuple[str, bytes]],
    raw_text: str = "",
    subject: str = "",
    sender: str = "manual-upload@desk.local",
    single_story: bool = False,
    config: dict[str, Any],
    store: DeskStore,
    ingest_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Ingest manually uploaded PR(s) (files, `.zip` archive, and/or pasted text)."""
    intake_cfg = config["intake_and_conversion"]
    expanded_files, saw_zip = _expand_uploaded_files(files)
    doc_items, bijoy_docs, photo_items, skipped_photos = _classify_uploaded_files(expanded_files, intake_cfg)

    warnings: list[str] = []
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
        res = ingest_fn(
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

    return _ingest_batched_groups(
        distinct_stems=distinct_stems,
        doc_items=doc_items,
        bijoy_docs=bijoy_docs,
        photo_items=photo_items,
        raw_text=raw_text,
        clean_sender=clean_sender,
        warnings=warnings,
        config=config,
        store=store,
        ingest_fn=ingest_fn,
    )
