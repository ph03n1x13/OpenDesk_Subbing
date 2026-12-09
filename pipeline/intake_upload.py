"""
pipeline/intake_upload.py — Manual Upload & Batch `.zip` PR Ingestion
=====================================================================
Unpacks `.zip` archives safely with streaming byte caps (blocking zip-bombs
with spoofed headers), preserves subfolder hierarchy so per-folder PRs never
collide on generic basenames (`Event_A/release.docx` vs `Event_B/release.docx`),
pairs camera-named photos (`IMG_*.jpg`) by folder or stem, and quarantines
any unmatched flat-upload photos so user uploads are never silently dropped.
"""

from __future__ import annotations

import difflib
import io
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable
import zipfile

from .intake_imap import _guess_mime, is_valid_press_photo
from .store import DeskStore
from .utils import safe_filename

MAX_ZIP_FILES = 200
MAX_ZIP_BYTES = 100 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024
_LANG_SUFFIX_RE = re.compile(r"_(?:en|eng|english|bn|bangla|bengali)$")
_GENERIC_DOC_STEMS = {"pr", "release", "press_release", "story", "news", "doc", "document"}


class UploadTooLargeError(ValueError):
    """Raised when uploaded or unpacked archive content exceeds `MAX_ZIP_BYTES`."""


def _normalize_stem(filename: str) -> str:
    stem = Path(filename).stem.strip().lower()
    stem = re.sub(r"[\s\-_]+", "_", stem).strip("_")
    stem = _LANG_SUFFIX_RE.sub("", stem).strip("_")
    return stem or "pr"


def _normalize_rel_parent(raw_path: str) -> str:
    norm = (raw_path or "").replace("\\", "/")
    p = PurePosixPath(norm)
    parts = [seg for seg in p.parent.parts if seg not in ("", ".", "..", "/")]
    return "/".join(parts)


def _read_bounded_stream(stream: io.BufferedIOBase | Any, budget_remaining: int) -> bytes:
    chunks: list[bytes] = []
    used = 0
    while True:
        chunk = stream.read(UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        used += len(chunk)
        if used > budget_remaining:
            raise UploadTooLargeError(
                f"Upload exceeds {MAX_ZIP_BYTES // (1024 * 1024)} MB uncompressed limit."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _expand_uploaded_entries(
    files: list[tuple[str, bytes]],
) -> tuple[list[tuple[str, str, bytes]], bool]:
    """Unpack uploads into `(rel_parent, basename, payload)` tuples with streaming size caps."""
    expanded: list[tuple[str, str, bytes]] = []
    saw_zip = False
    total_bytes = 0

    for orig_name, payload in files:
        if not payload:
            continue
        if len(payload) > MAX_ZIP_BYTES:
            raise UploadTooLargeError(
                f"Upload '{orig_name}' exceeds {MAX_ZIP_BYTES // (1024 * 1024)} MB limit."
            )
        if Path(orig_name).suffix.lower() == ".zip":
            saw_zip = True
            try:
                with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                    for info in sorted(zf.infolist(), key=lambda x: x.filename):
                        if info.is_dir():
                            continue
                        norm_entry = info.filename.replace("\\", "/")
                        parts = PurePosixPath(norm_entry).parts
                        if any(
                            p in ("__MACOSX", "..") or p.startswith("._") or p.startswith(".")
                            for p in parts
                        ):
                            continue
                        if len(expanded) >= MAX_ZIP_FILES:
                            break
                        budget = MAX_ZIP_BYTES - total_bytes
                        if info.file_size > budget:
                            raise UploadTooLargeError(
                                f"Archive '{orig_name}' exceeds {MAX_ZIP_BYTES // (1024 * 1024)} MB uncompressed limit."
                            )
                        with zf.open(info, "r") as entry_stream:
                            data = _read_bounded_stream(entry_stream, budget)
                        if data:
                            total_bytes += len(data)
                            rel_parent = _normalize_rel_parent(norm_entry)
                            basename = PurePosixPath(norm_entry).name
                            expanded.append((rel_parent, basename, data))
            except zipfile.BadZipFile:
                continue
        else:
            total_bytes += len(payload)
            if total_bytes > MAX_ZIP_BYTES:
                raise UploadTooLargeError(
                    f"Upload exceeds {MAX_ZIP_BYTES // (1024 * 1024)} MB total limit."
                )
            rel_parent = _normalize_rel_parent(orig_name)
            basename = PurePosixPath(orig_name.replace("\\", "/")).name or orig_name
            expanded.append((rel_parent, basename, payload))

    return expanded, saw_zip


def _expand_uploaded_files(files: list[tuple[str, bytes]]) -> tuple[list[tuple[str, bytes]], bool]:
    """Backward-compatible `(basename, payload)` wrapper around `_expand_uploaded_entries`."""
    entries, saw_zip = _expand_uploaded_entries(files)
    return [(basename, data) for _, basename, data in entries], saw_zip


def _classify_uploaded_entries(
    expanded_entries: list[tuple[str, str, bytes]],
    intake_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    """Split unpacked entries into `(doc_items, bijoy_docs, photo_items, skipped_photos)`."""
    doc_exts = set(intake_cfg.get("doc_extensions", []))
    img_exts = set(intake_cfg.get("image_extensions", []))
    upload_photo_cfg = {**intake_cfg, "skip_attachment_name_keywords": []}

    doc_items: list[dict[str, Any]] = []
    bijoy_docs: list[dict[str, Any]] = []
    photo_items: list[dict[str, Any]] = []
    skipped_photos = 0

    for rel_parent, orig_name, payload in expanded_entries:
        if not payload:
            continue
        clean_name = safe_filename(orig_name)
        ext = Path(clean_name).suffix.lower()
        stem = _normalize_stem(orig_name)
        group_key = (rel_parent, stem)
        if ext in doc_exts:
            item = {
                "filename": clean_name,
                "bytes": payload,
                "mime_type": _guess_mime(clean_name),
                "stem": stem,
                "rel_parent": rel_parent,
                "group_key": group_key,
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
                        "stem": stem,
                        "rel_parent": rel_parent,
                        "group_key": group_key,
                    }
                )
            else:
                skipped_photos += 1

    return doc_items, bijoy_docs, photo_items, skipped_photos


def _match_photo_to_group(
    ph: dict[str, Any],
    distinct_keys: list[tuple[str, str]],
    groups: dict[tuple[str, str], dict[str, list[dict[str, Any]]]],
) -> tuple[str, str] | None:
    """Match a photo by exact `(folder, stem)`, single-PR folder/ancestor, or fuzzy stem."""
    ph_parent: str = ph["rel_parent"]
    ph_stem: str = ph["stem"]
    exact_key = (ph_parent, ph_stem)
    if exact_key in groups:
        return exact_key

    # 1. Same-folder fuzzy stem match first
    same_folder_keys = [k for k in distinct_keys if k[0] == ph_parent]
    best_same: tuple[float, tuple[str, str] | None] = (0.0, None)
    for k in same_folder_keys:
        ratio = difflib.SequenceMatcher(None, ph_stem, k[1]).ratio()
        if ratio > best_same[0]:
            best_same = (ratio, k)
    if best_same[1] is not None and best_same[0] >= 0.80:
        return best_same[1]

    # 2. Subfolder / ancestor single-PR rule (pairs camera names like StoryA/IMG_4021.jpg)
    if ph_parent:
        if len(same_folder_keys) == 1:
            return same_folder_keys[0]
        parts = ph_parent.split("/")
        for depth in range(len(parts), 0, -1):
            prefix = "/".join(parts[:depth])
            under_prefix = [
                k for k in distinct_keys if k[0] == prefix or k[0].startswith(prefix + "/")
            ]
            if len(under_prefix) == 1:
                return under_prefix[0]

    # 3. Cross-folder exact or fuzzy stem match when unambiguous
    exact_stem_matches = [k for k in distinct_keys if k[1] == ph_stem]
    if len(exact_stem_matches) == 1:
        return exact_stem_matches[0]

    best_any: tuple[float, tuple[str, str] | None] = (0.0, None)
    for k in distinct_keys:
        ratio = difflib.SequenceMatcher(None, ph_stem, k[1]).ratio()
        if ratio > best_any[0]:
            best_any = (ratio, k)
    if best_any[1] is not None and best_any[0] >= 0.80:
        return best_any[1]

    return None


def _ingest_batched_groups(
    *,
    distinct_keys: list[tuple[str, str]],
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
    groups: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {
        k: {"docs": [], "bijoy": [], "photos": []} for k in distinct_keys
    }
    for d in doc_items:
        groups[d["group_key"]]["docs"].append(d)
    for d in bijoy_docs:
        groups[d["group_key"]]["bijoy"].append(d)

    unmatched_photos: list[dict[str, Any]] = []
    for ph in photo_items:
        target_key = _match_photo_to_group(ph, distinct_keys, groups)
        if target_key is not None:
            groups[target_key]["photos"].append(ph)
        else:
            unmatched_photos.append(ph)

    if raw_text.strip():
        warnings.append(
            "Pasted text was ignored in multi-PR batch mode (check 'Combine into one story' to include it)."
        )

    results: list[dict[str, Any]] = []
    counts = {"accepted": 0, "skipped_dup": 0, "needs_check": 0, "same_event": 0}
    first_story_id: str | None = None

    def _record_result(res: dict[str, Any]) -> None:
        nonlocal first_story_id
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
        if (
            first_story_id is None
            and res.get("story_id")
            and disp in ("ACCEPTED", "NEEDS_CHECK", "SAME_EVENT_CHECK")
        ):
            first_story_id = res["story_id"]

    for rel_parent, stem in distinct_keys:
        grp = groups[(rel_parent, stem)]
        eff_docs = grp["docs"] if grp["docs"] else grp["bijoy"]
        auto_subj = ""
        if rel_parent and stem in _GENERIC_DOC_STEMS:
            auto_subj = PurePosixPath(rel_parent).name.replace("_", " ").strip()
        res = ingest_fn(
            source_type="upload",
            outer_sender=clean_sender,
            subject=auto_subj,
            body_text="",
            doc_items=eff_docs,
            photo_items=grp["photos"],
            config=config,
            store=store,
        )
        _record_result(res)

    if unmatched_photos:
        q_res = ingest_fn(
            source_type="upload",
            outer_sender=clean_sender,
            subject=f"Unmatched uploaded press photos ({len(unmatched_photos)})",
            body_text="",
            doc_items=[],
            photo_items=unmatched_photos,
            config=config,
            store=store,
        )
        _record_result(q_res)
        warnings.append(
            f"{len(unmatched_photos)} photo(s) did not match a single document stem and were saved in Check."
        )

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
    expanded_entries, saw_zip = _expand_uploaded_entries(files)
    doc_items, bijoy_docs, photo_items, skipped_photos = _classify_uploaded_entries(
        expanded_entries, intake_cfg
    )

    warnings: list[str] = []
    if skipped_photos > 0:
        warnings.append(
            f"{skipped_photos} image(s) skipped (below minimum size/dimensions or unreadable)."
        )

    all_docs = doc_items + bijoy_docs
    distinct_keys = list(dict.fromkeys(d["group_key"] for d in all_docs))
    should_batch = (not single_story) and (saw_zip or len(distinct_keys) > 1) and len(all_docs) > 1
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
        distinct_keys=distinct_keys,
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
