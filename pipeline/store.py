"""
pipeline/store.py — SQLite WAL Single Source of Truth (`state/desk.db`)
=======================================================================
Stores all stories, attachments metadata, deduplication fingerprints,
batch scheduling state, LLM usage telemetry, and activity logs in one
SQLite WAL database alongside content-addressed `blobs/`.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from .dedup import (
    DedupDecision,
    compute_anchor_overlap,
    compute_shingles,
    extract_event_anchors,
    normalize_for_shingles,
    shingle_containment,
)
from .extractor import detect_language
from .utils import (
    find_blob_path,
    get_paths,
    log_event,
    now_iso,
    save_blob,
    sha256_text,
    today_str,
)

VALID_STATUSES = {"QUEUED", "READY", "PUBLISHED", "NEEDS_CHECK", "RELATED", "ARCHIVED"}


def _loads_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except Exception:
        return []


def _row_to_story_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["body_paragraphs"] = _loads_list(d.pop("body_paragraphs_json", "[]"))
    d["statistics"] = _loads_list(d.pop("statistics_json", "[]"))
    d["flags"] = _loads_list(d.pop("flags_json", "[]"))
    d["checked_flags"] = _loads_list(d.pop("checked_flags_json", "[]"))
    d["editor_edited"] = bool(d.get("editor_edited", 0))
    return d


class DeskStore:
    """Single source of truth for stories, attachments, dedup fingerprints, and state."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path if db_path is not None else get_paths().db_file
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv_state (
                    key             TEXT PRIMARY KEY,
                    value_json      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_counters (
                    day_date        TEXT PRIMARY KEY,
                    last_seq        INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS seen_emails (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    imap_key        TEXT NOT NULL UNIQUE,
                    message_id      TEXT,
                    sender          TEXT NOT NULL,
                    forwarded_from  TEXT,
                    subject         TEXT,
                    received_at     TEXT NOT NULL,
                    disposition     TEXT NOT NULL,
                    story_id        TEXT,
                    created_at      TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_emails_msgid ON seen_emails(message_id);

                CREATE TABLE IF NOT EXISTS stories (
                    id                   TEXT PRIMARY KEY,
                    day_date             TEXT NOT NULL,
                    seq_num              INTEGER NOT NULL,
                    status               TEXT NOT NULL,
                    related_to_id        TEXT REFERENCES stories(id) ON DELETE SET NULL,
                    source_type          TEXT NOT NULL DEFAULT 'email',
                    sender               TEXT NOT NULL,
                    forwarded_from       TEXT,
                    subject              TEXT NOT NULL,
                    received_at          TEXT NOT NULL,
                    primary_filename     TEXT,
                    detected_language    TEXT,
                    word_count           INTEGER NOT NULL DEFAULT 0,
                    email_body_note      TEXT NOT NULL DEFAULT '',
                    raw_text             TEXT NOT NULL DEFAULT '',
                    quarantine_reason    TEXT NOT NULL DEFAULT '',
                    file_sha256          TEXT,
                    norm_text_sha256     TEXT,
                    shingles_json        TEXT,
                    anchors_json         TEXT,
                    headline             TEXT NOT NULL DEFAULT '',
                    subhead              TEXT NOT NULL DEFAULT '',
                    body_paragraphs_json TEXT NOT NULL DEFAULT '[]',
                    statistics_json      TEXT NOT NULL DEFAULT '[]',
                    flags_json           TEXT NOT NULL DEFAULT '[]',
                    checked_flags_json   TEXT NOT NULL DEFAULT '[]',
                    editor_edited        INTEGER NOT NULL DEFAULT 0,
                    retry_count          INTEGER NOT NULL DEFAULT 0,
                    llm_provider         TEXT NOT NULL DEFAULT '',
                    llm_model            TEXT NOT NULL DEFAULT '',
                    created_at           TEXT NOT NULL,
                    edited_at            TEXT,
                    published_at         TEXT,
                    updated_at           TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_stories_status     ON stories(status);
                CREATE INDEX IF NOT EXISTS idx_stories_day_date   ON stories(day_date);
                CREATE INDEX IF NOT EXISTS idx_stories_related    ON stories(related_to_id);
                CREATE INDEX IF NOT EXISTS idx_stories_file_sha   ON stories(file_sha256);
                CREATE INDEX IF NOT EXISTS idx_stories_norm_sha   ON stories(norm_text_sha256);

                CREATE TABLE IF NOT EXISTS story_attachments (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    story_id          TEXT NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
                    role              TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    mime_type         TEXT NOT NULL,
                    sha256            TEXT NOT NULL,
                    size_bytes        INTEGER NOT NULL,
                    width_px          INTEGER,
                    height_px         INTEGER,
                    rescued_from      TEXT NOT NULL DEFAULT '',
                    created_at        TEXT NOT NULL,
                    UNIQUE(story_id, role, sha256)
                );
                CREATE INDEX IF NOT EXISTS idx_att_story ON story_attachments(story_id);
                CREATE INDEX IF NOT EXISTS idx_att_sha   ON story_attachments(sha256);

                CREATE TABLE IF NOT EXISTS llm_batches (
                    batch_id        TEXT PRIMARY KEY,
                    provider        TEXT NOT NULL,
                    model           TEXT NOT NULL,
                    pr_count        INTEGER NOT NULL,
                    input_words     INTEGER NOT NULL,
                    est_input_tok   INTEGER NOT NULL,
                    est_output_tok  INTEGER NOT NULL,
                    http_status     INTEGER NOT NULL,
                    duration_ms     INTEGER NOT NULL,
                    success         INTEGER NOT NULL DEFAULT 1,
                    error_message   TEXT NOT NULL DEFAULT '',
                    created_at      TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    stage           TEXT NOT NULL,
                    message         TEXT NOT NULL,
                    story_id        TEXT,
                    created_at      TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deleted_fingerprints (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    story_id         TEXT NOT NULL,
                    day_date         TEXT NOT NULL,
                    file_sha256      TEXT,
                    norm_text_sha256 TEXT,
                    shingles_json    TEXT,
                    deleted_at       TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_del_fp_file_sha ON deleted_fingerprints(file_sha256);
                CREATE INDEX IF NOT EXISTS idx_del_fp_norm_sha ON deleted_fingerprints(norm_text_sha256);
                CREATE INDEX IF NOT EXISTS idx_del_fp_day      ON deleted_fingerprints(day_date);
                """
            )

    # ---------------- KV State ----------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_state WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

    def kv_set(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), now_iso()),
            )

    def kv_delete(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM kv_state WHERE key = ?", (key,))

    # ---------------- Ticket Allocation ----------------
    def allocate_ticket_id(self, day_date: str | None = None) -> tuple[str, int, str]:
        target_day = day_date or today_str()
        compact = target_day.replace("-", "")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO daily_counters (day_date, last_seq) VALUES (?, 0) ON CONFLICT(day_date) DO NOTHING",
                (target_day,),
            )
            conn.execute(
                "UPDATE daily_counters SET last_seq = last_seq + 1 WHERE day_date = ?",
                (target_day,),
            )
            row = conn.execute(
                "SELECT last_seq FROM daily_counters WHERE day_date = ?",
                (target_day,),
            ).fetchone()
            seq_num = int(row["last_seq"])
        return f"PR-{compact}-{seq_num:03d}", seq_num, target_day

    # ---------------- Gate 1 & 2: Seen Emails ----------------
    def is_email_seen(
        self,
        imap_key: str,
        message_id: str | None = None,
        *,
        ignore_non_whitelist: bool = False,
    ) -> bool:
        extra = " AND disposition != 'NON_WHITELIST'" if ignore_non_whitelist else ""
        with self._connect() as conn:
            if conn.execute(
                f"SELECT 1 FROM seen_emails WHERE imap_key = ?{extra}", (imap_key,)
            ).fetchone():
                return True
            if message_id:
                if conn.execute(
                    f"SELECT 1 FROM seen_emails WHERE message_id = ?{extra}", (message_id,)
                ).fetchone():
                    return True
        return False

    def get_known_imap_keys(
        self, prefix: str, *, allowed_senders: set[str] | None = None
    ) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT imap_key, disposition, sender FROM seen_emails WHERE imap_key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        allowed = {s.lower() for s in (allowed_senders or set())}
        known: set[str] = set()
        for r in rows:
            if r["disposition"] == "NON_WHITELIST" and str(r["sender"] or "").lower() in allowed:
                continue
            known.add(str(r["imap_key"]))
        return known

    def record_seen_email(
        self,
        *,
        imap_key: str,
        message_id: str | None,
        sender: str,
        forwarded_from: str | None,
        subject: str,
        received_at: str,
        disposition: str,
        story_id: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO seen_emails
                    (imap_key, message_id, sender, forwarded_from, subject,
                     received_at, disposition, story_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(imap_key) DO UPDATE SET
                    message_id = COALESCE(excluded.message_id, seen_emails.message_id),
                    forwarded_from = COALESCE(excluded.forwarded_from, seen_emails.forwarded_from),
                    disposition = excluded.disposition,
                    story_id = COALESCE(excluded.story_id, seen_emails.story_id)
                WHERE seen_emails.disposition = 'NON_WHITELIST'
                """,
                (
                    imap_key,
                    message_id,
                    sender,
                    forwarded_from,
                    subject,
                    received_at,
                    disposition,
                    story_id,
                    now_iso(),
                ),
            )

    # ---------------- Gate 3 & 4: Deduplication ----------------
    def evaluate_duplication(
        self,
        *,
        file_sha256: str,
        extracted_text: str,
        dedup_cfg: dict[str, Any],
    ) -> tuple[DedupDecision, str, list[str], dict[str, list[str]]]:
        k = int(dedup_cfg.get("shingle_size_words", 4))
        dup_thresh = float(dedup_cfg.get("exact_or_format_dup_threshold", 0.85))
        event_thresh = float(dedup_cfg.get("same_event_anchor_threshold", 0.55))
        shingle_days = int(dedup_cfg.get("shingle_lookback_days", 30))
        event_days = int(dedup_cfg.get("same_event_lookback_days", 3))

        norm_tokens = normalize_for_shingles(extracted_text)
        norm_sha = sha256_text(" ".join(norm_tokens))
        shingles = compute_shingles(extracted_text, k=k)
        anchors = extract_event_anchors(extracted_text)

        shingle_cutoff = (
            datetime.date.today() - datetime.timedelta(days=shingle_days)
        ).isoformat()
        event_cutoff = (
            datetime.date.today() - datetime.timedelta(days=event_days)
        ).isoformat()

        with self._connect() as conn:
            # Gate 3: Exact file hash or normalized text hash (includes ARCHIVED & deleted tombstones)
            exact = conn.execute(
                """
                SELECT id, seq_num, status
                FROM stories
                WHERE status NOT IN ('NEEDS_CHECK', 'RELATED')
                  AND (file_sha256 = ? OR norm_text_sha256 = ?)
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (file_sha256, norm_sha),
            ).fetchone()
            if exact:
                return (
                    DedupDecision(
                        kind="EXACT_OR_FORMAT_DUP",
                        matched_ticket_id=exact["id"],
                        matched_seq_num=int(exact["seq_num"]),
                        matched_status=exact["status"],
                        score=1.0,
                        reason=f"Exact SHA-256 match with {exact['id']}",
                    ),
                    norm_sha,
                    shingles,
                    anchors,
                )

            exact_del = conn.execute(
                """
                SELECT story_id
                FROM deleted_fingerprints
                WHERE file_sha256 = ? OR norm_text_sha256 = ?
                ORDER BY deleted_at ASC
                LIMIT 1
                """,
                (file_sha256, norm_sha),
            ).fetchone()
            if exact_del:
                return (
                    DedupDecision(
                        kind="EXACT_OR_FORMAT_DUP",
                        matched_ticket_id=exact_del["story_id"],
                        matched_seq_num=None,
                        matched_status="DELETED",
                        score=1.0,
                        reason=f"Exact SHA-256 match with previously deleted {exact_del['story_id']}",
                    ),
                    norm_sha,
                    shingles,
                    anchors,
                )

            # Gate 4A: 4-word shingle containment (includes ARCHIVED & deleted tombstones)
            best_shingle: tuple[float, dict[str, Any] | None] = (0.0, None)
            rows_4a = conn.execute(
                """
                SELECT id, seq_num, status, shingles_json
                FROM stories
                WHERE day_date >= ?
                  AND status NOT IN ('NEEDS_CHECK', 'RELATED')
                  AND shingles_json IS NOT NULL
                ORDER BY created_at ASC
                """,
                (shingle_cutoff,),
            ).fetchall()
            for row in rows_4a:
                cand_shingles = _loads_list(row["shingles_json"])
                score = shingle_containment(shingles, cand_shingles)
                if score > best_shingle[0]:
                    best_shingle = (score, dict(row))

            del_rows_4a = conn.execute(
                """
                SELECT story_id AS id, NULL AS seq_num, 'DELETED' AS status, shingles_json
                FROM deleted_fingerprints
                WHERE day_date >= ?
                  AND shingles_json IS NOT NULL
                ORDER BY deleted_at ASC
                """,
                (shingle_cutoff,),
            ).fetchall()
            for row in del_rows_4a:
                cand_shingles = _loads_list(row["shingles_json"])
                score = shingle_containment(shingles, cand_shingles)
                if score > best_shingle[0]:
                    best_shingle = (score, dict(row))

            if best_shingle[1] is not None and best_shingle[0] >= dup_thresh:
                m = best_shingle[1]
                suffix = " (previously deleted)" if m["status"] == "DELETED" else ""
                return (
                    DedupDecision(
                        kind="EXACT_OR_FORMAT_DUP",
                        matched_ticket_id=m["id"],
                        matched_seq_num=int(m["seq_num"]) if m["seq_num"] is not None else None,
                        matched_status=m["status"],
                        score=round(best_shingle[0], 4),
                        reason=f"{best_shingle[0]:.0%} {k}-word shingle containment match with {m['id']}{suffix}",
                    ),
                    norm_sha,
                    shingles,
                    anchors,
                )

            # Gate 4B: Same event, different angle
            best_event: tuple[float, int, sqlite3.Row | None] = (0.0, 0, None)
            rows_4b = conn.execute(
                """
                SELECT id, seq_num, status, anchors_json
                FROM stories
                WHERE day_date >= ?
                  AND status NOT IN ('NEEDS_CHECK', 'RELATED', 'ARCHIVED')
                  AND anchors_json IS NOT NULL
                ORDER BY created_at ASC
                """,
                (event_cutoff,),
            ).fetchall()
            for row in rows_4b:
                try:
                    cand_anchors = json.loads(row["anchors_json"] or "{}")
                except Exception:
                    continue
                ev_score, shared_ents = compute_anchor_overlap(anchors, cand_anchors)
                if ev_score > best_event[0]:
                    best_event = (ev_score, shared_ents, row)

            if best_event[2] is not None and best_event[0] >= event_thresh:
                m = best_event[2]
                return (
                    DedupDecision(
                        kind="SAME_EVENT_DIFF_ANGLE",
                        matched_ticket_id=m["id"],
                        matched_seq_num=int(m["seq_num"]),
                        matched_status=m["status"],
                        score=best_event[0],
                        reason=(
                            f"Same-event anchor overlap {best_event[0]:.0%} "
                            f"({best_event[1]} shared entities) with {m['id']}"
                        ),
                    ),
                    norm_sha,
                    shingles,
                    anchors,
                )

        return DedupDecision(kind="UNIQUE"), norm_sha, shingles, anchors

    # ---------------- Stories CRUD ----------------
    def create_story(
        self,
        *,
        story_id: str,
        day_date: str,
        seq_num: int,
        status: str,
        sender: str,
        subject: str,
        received_at: str,
        source_type: str = "email",
        forwarded_from: str | None = None,
        related_to_id: str | None = None,
        primary_filename: str | None = None,
        detected_language: str | None = None,
        word_count: int = 0,
        email_body_note: str = "",
        raw_text: str = "",
        quarantine_reason: str = "",
        file_sha256: str | None = None,
        norm_text_sha256: str | None = None,
        shingles: list[str] | None = None,
        anchors: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        ts = now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stories (
                    id, day_date, seq_num, status, related_to_id, source_type,
                    sender, forwarded_from, subject, received_at,
                    primary_filename, detected_language, word_count,
                    email_body_note, raw_text, quarantine_reason,
                    file_sha256, norm_text_sha256, shingles_json, anchors_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    story_id,
                    day_date,
                    seq_num,
                    status,
                    related_to_id,
                    source_type,
                    sender,
                    forwarded_from,
                    subject,
                    received_at,
                    primary_filename,
                    detected_language,
                    word_count,
                    email_body_note,
                    raw_text,
                    quarantine_reason,
                    file_sha256,
                    norm_text_sha256,
                    json.dumps(shingles) if shingles is not None else None,
                    json.dumps(anchors, ensure_ascii=False) if anchors is not None else None,
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
        return _row_to_story_dict(row)

    def add_attachment(
        self,
        story_id: str,
        *,
        role: str,
        original_filename: str,
        mime_type: str,
        sha256: str,
        size_bytes: int,
        width_px: int | None = None,
        height_px: int | None = None,
        rescued_from: str = "",
    ) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO story_attachments (
                    story_id, role, original_filename, mime_type,
                    sha256, size_bytes, width_px, height_px, rescued_from, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    story_id,
                    role,
                    original_filename,
                    mime_type,
                    sha256,
                    size_bytes,
                    width_px,
                    height_px,
                    rescued_from,
                    now_iso(),
                ),
            )
            return cur.rowcount > 0

    def rescue_photos_into_story(
        self,
        target_story_id: str,
        candidate_photos: list[dict[str, Any]],
        *,
        rescued_from: str = "",
    ) -> int:
        """Save unseen photos from a cross-format duplicate directly onto `target_story_id`."""
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM stories WHERE id = ?", (target_story_id,)
            ).fetchone()
        if not exists:
            return 0

        rescued = 0
        for photo in candidate_photos:
            data: bytes = photo["bytes"]
            fname: str = photo["filename"]
            ext = Path(fname).suffix.lower()
            digest, _ = save_blob(data, ext)
            added = self.add_attachment(
                target_story_id,
                role="photo",
                original_filename=fname,
                mime_type=photo.get("mime_type", "image/jpeg"),
                sha256=digest,
                size_bytes=len(data),
                width_px=photo.get("width_px"),
                height_px=photo.get("height_px"),
                rescued_from=rescued_from,
            )
            if added:
                rescued += 1
        if rescued > 0:
            self.log_activity(
                "PHOTO_RESCUED",
                f"Rescued {rescued} unseen photo(s) into {target_story_id}",
                story_id=target_story_id,
            )
            log_event("PHOTO_RESCUED", f"Rescued {rescued} new photo(s) into {target_story_id}", also_print=True)
        return rescued

    def get_queued_stories(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM stories
                WHERE status = 'QUEUED'
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall()
        return [_row_to_story_dict(r) for r in rows]

    def list_stories(
        self,
        *,
        view: str = "inbox",
        day_date: str | None = None,
        search: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        v = (view or "inbox").strip().lower()
        if v == "inbox":
            clauses.append("s.status IN ('READY', 'NEEDS_CHECK', 'QUEUED')")
        elif v == "ready":
            clauses.append("s.status = 'READY'")
        elif v == "queued":
            clauses.append("s.status = 'QUEUED'")
        elif v == "needs_check":
            clauses.append("s.status IN ('NEEDS_CHECK', 'RELATED')")
        elif v == "published":
            clauses.append("s.status = 'PUBLISHED'")
        elif v == "archived":
            clauses.append("s.status = 'ARCHIVED'")

        if day_date == "today":
            clauses.append("s.day_date = ?")
            params.append(today_str())
        elif day_date == "7d":
            cutoff = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
            clauses.append("s.day_date >= ?")
            params.append(cutoff)
        elif day_date and len(day_date) == 10:
            clauses.append("s.day_date = ?")
            params.append(day_date)

        q = (search or "").strip()
        if q:
            escaped_q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped_q}%"
            clauses.append(
                "(s.headline LIKE ? ESCAPE '\\' OR s.subject LIKE ? ESCAPE '\\' "
                "OR s.sender LIKE ? ESCAPE '\\' OR s.raw_text LIKE ? ESCAPE '\\' "
                "OR s.id LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like, like, like])

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT
                s.id, s.day_date, s.seq_num, s.status, s.related_to_id,
                s.source_type, s.sender, s.subject, s.received_at,
                s.primary_filename, s.detected_language, s.word_count,
                s.headline, s.subhead, s.flags_json, s.checked_flags_json,
                s.quarantine_reason, s.editor_edited, s.created_at, s.edited_at,
                s.published_at, s.updated_at,
                (SELECT COUNT(*) FROM story_attachments a WHERE a.story_id = s.id AND a.role = 'photo') AS photo_count,
                (SELECT COUNT(*) FROM stories r WHERE r.related_to_id = s.id) AS related_count
            FROM stories s
            {where_sql}
            ORDER BY
                CASE s.status
                    WHEN 'READY' THEN 0
                    WHEN 'NEEDS_CHECK' THEN 1
                    WHEN 'QUEUED' THEN 2
                    WHEN 'RELATED' THEN 3
                    WHEN 'PUBLISHED' THEN 4
                    ELSE 5
                END ASC,
                s.created_at DESC
            LIMIT ?
        """
        params.append(max(1, min(limit, 500)))

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            flags = _loads_list(r["flags_json"])
            checked = set(_loads_list(r["checked_flags_json"]))
            real_flags = [
                f for f in flags
                if str(f).strip() and not str(f).strip().lower().startswith("none:")
            ]
            unchecked = sum(1 for idx, f in enumerate(flags) if idx not in checked and f in real_flags)
            results.append(
                {
                    "id": r["id"],
                    "day_date": r["day_date"],
                    "seq_num": int(r["seq_num"]),
                    "status": r["status"],
                    "related_to_id": r["related_to_id"],
                    "source_type": r["source_type"],
                    "sender": r["sender"],
                    "subject": r["subject"],
                    "received_at": r["received_at"],
                    "primary_filename": r["primary_filename"],
                    "detected_language": r["detected_language"],
                    "word_count": int(r["word_count"]),
                    "headline": r["headline"],
                    "subhead": r["subhead"],
                    "quarantine_reason": r["quarantine_reason"],
                    "editor_edited": bool(r["editor_edited"]),
                    "photo_count": int(r["photo_count"]),
                    "flag_count": len(real_flags),
                    "unchecked_flag_count": unchecked,
                    "related_count": int(r["related_count"]),
                    "created_at": r["created_at"],
                    "edited_at": r["edited_at"],
                    "published_at": r["published_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return results

    def get_story_detail(self, story_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
            if row is None:
                return None
            story = _row_to_story_dict(row)
            # Remove bulky dedup JSON blobs from API response
            story.pop("shingles_json", None)
            story.pop("anchors_json", None)

            atts = conn.execute(
                """
                SELECT id, role, original_filename, mime_type, sha256,
                       size_bytes, width_px, height_px, rescued_from, created_at
                FROM story_attachments
                WHERE story_id = ?
                ORDER BY role ASC, id ASC
                """,
                (story_id,),
            ).fetchall()
            story["attachments"] = [dict(a) for a in atts]

            rel_rows = conn.execute(
                """
                SELECT id, seq_num, status, sender, subject, primary_filename,
                       detected_language, word_count, raw_text, quarantine_reason,
                       received_at, created_at
                FROM stories
                WHERE related_to_id = ?
                ORDER BY created_at ASC
                """,
                (story_id,),
            ).fetchall()
            story["related_stories"] = [dict(rr) for rr in rel_rows]

            parent = None
            if story.get("related_to_id"):
                prow = conn.execute(
                    "SELECT id, seq_num, status, headline, subject FROM stories WHERE id = ?",
                    (story["related_to_id"],),
                ).fetchone()
                if prow:
                    parent = dict(prow)
            story["parent_story"] = parent
            return story

    def find_attachment_by_sha(self, sha256: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT original_filename, mime_type, role
                FROM story_attachments
                WHERE sha256 = ?
                LIMIT 1
                """,
                (sha256.lower(),),
            ).fetchone()
        return dict(row) if row else None

    def save_edited_story(
        self,
        story_id: str,
        *,
        headline: str,
        subhead: str,
        body_paragraphs: list[str],
        statistics: list[str],
        flags: list[str],
        provider: str,
        model: str,
        expected_status: str | None = "QUEUED",
        expected_updated_at: str | None = None,
        force_overwrite: bool = False,
    ) -> bool:
        """Persist LLM output. Guards against overwriting editor-modified or non-queued stories unless `force_overwrite=True`."""
        ts = now_iso()
        where_clauses = ["id = ?"]
        where_params: list[Any] = [story_id]
        if not force_overwrite:
            where_clauses.append("editor_edited = 0")
            if expected_status is not None:
                where_clauses.append("status = ?")
                where_params.append(expected_status)
            if expected_updated_at is not None:
                where_clauses.append("updated_at = ?")
                where_params.append(expected_updated_at)

        with self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE stories
                SET status = 'READY',
                    headline = ?,
                    subhead = ?,
                    body_paragraphs_json = ?,
                    statistics_json = ?,
                    flags_json = ?,
                    checked_flags_json = '[]',
                    editor_edited = 0,
                    retry_count = 0,
                    llm_provider = ?,
                    llm_model = ?,
                    edited_at = ?,
                    updated_at = ?
                WHERE {' AND '.join(where_clauses)}
                """,
                (
                    headline.strip(),
                    subhead.strip(),
                    json.dumps(body_paragraphs, ensure_ascii=False),
                    json.dumps(statistics, ensure_ascii=False),
                    json.dumps(flags, ensure_ascii=False),
                    provider,
                    model,
                    ts,
                    ts,
                    *where_params,
                ),
            )
            return cur.rowcount > 0

    def update_story_manual(
        self,
        story_id: str,
        *,
        headline: str | None = None,
        subhead: str | None = None,
        body_paragraphs: list[str] | None = None,
        statistics: list[str] | None = None,
        flags: list[str] | None = None,
        checked_flags: list[int] | None = None,
        raw_text: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status!r}")

        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso()]
        copy_changed = False

        if headline is not None:
            sets.append("headline = ?")
            params.append(headline.strip())
            copy_changed = True
        if subhead is not None:
            sets.append("subhead = ?")
            params.append(subhead.strip())
            copy_changed = True
        if body_paragraphs is not None:
            sets.append("body_paragraphs_json = ?")
            params.append(json.dumps(body_paragraphs, ensure_ascii=False))
            copy_changed = True
        if statistics is not None:
            sets.append("statistics_json = ?")
            params.append(json.dumps(statistics, ensure_ascii=False))
        if flags is not None:
            sets.append("flags_json = ?")
            params.append(json.dumps(flags, ensure_ascii=False))
        if checked_flags is not None:
            sets.append("checked_flags_json = ?")
            params.append(json.dumps(sorted({int(i) for i in checked_flags if int(i) >= 0})))
        if raw_text is not None:
            clean_raw = raw_text.strip()
            norm_tokens = normalize_for_shingles(clean_raw)
            norm_sha = sha256_text(" ".join(norm_tokens)) if norm_tokens else None
            shingles = compute_shingles(clean_raw) if clean_raw else None
            anchors = extract_event_anchors(clean_raw) if clean_raw else None
            sets.append("raw_text = ?")
            params.append(clean_raw)
            sets.append("word_count = ?")
            params.append(len(clean_raw.split()))
            sets.append("detected_language = ?")
            params.append(detect_language(clean_raw) if clean_raw else "unknown")
            sets.append("norm_text_sha256 = ?")
            params.append(norm_sha)
            sets.append("shingles_json = ?")
            params.append(json.dumps(shingles) if shingles is not None else None)
            sets.append("anchors_json = ?")
            params.append(json.dumps(anchors, ensure_ascii=False) if anchors is not None else None)
        if copy_changed:
            sets.append("editor_edited = 1")
        if status is not None:
            sets.append("status = ?")
            params.append(status)
            if status == "PUBLISHED":
                sets.append("published_at = ?")
                params.append(now_iso())
            elif status == "QUEUED":
                sets.append("quarantine_reason = ''")
                sets.append("retry_count = 0")

        params.append(story_id)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE stories SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
        return self.get_story_detail(story_id)

    def increment_retry(self, story_id: str) -> int:
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET retry_count = retry_count + 1, updated_at = ? WHERE id = ?",
                (now_iso(), story_id),
            )
            row = conn.execute(
                "SELECT retry_count FROM stories WHERE id = ?", (story_id,)
            ).fetchone()
        return int(row["retry_count"]) if row else 0

    def mark_needs_check(self, story_id: str, reason: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE stories
                SET status = 'NEEDS_CHECK', quarantine_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason, now_iso(), story_id),
            )

    def delete_story(self, story_id: str) -> bool:
        orphan_shas: list[str] = []
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT day_date, status, file_sha256, norm_text_sha256, shingles_json
                FROM stories
                WHERE id = ?
                """,
                (story_id,),
            ).fetchone()
            if row is None:
                return False

            att_shas = [
                r["sha256"]
                for r in conn.execute(
                    "SELECT DISTINCT sha256 FROM story_attachments WHERE story_id = ?",
                    (story_id,),
                ).fetchall()
            ]

            if row["status"] not in ("NEEDS_CHECK", "RELATED") and (
                row["file_sha256"] or row["norm_text_sha256"] or row["shingles_json"]
            ):
                conn.execute(
                    """
                    INSERT INTO deleted_fingerprints
                        (story_id, day_date, file_sha256, norm_text_sha256, shingles_json, deleted_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        story_id,
                        row["day_date"],
                        row["file_sha256"],
                        row["norm_text_sha256"],
                        row["shingles_json"],
                        now_iso(),
                    ),
                )

            cur = conn.execute("DELETE FROM stories WHERE id = ?", (story_id,))
            deleted = cur.rowcount > 0

            if deleted and att_shas:
                for sha in att_shas:
                    still_ref = conn.execute(
                        "SELECT 1 FROM story_attachments WHERE sha256 = ? LIMIT 1",
                        (sha,),
                    ).fetchone()
                    if still_ref is None:
                        orphan_shas.append(sha)

        for sha in orphan_shas:
            blob_path = find_blob_path(sha)
            if blob_path is not None:
                blob_path.unlink(missing_ok=True)

        if deleted:
            self.log_activity("STORY_DELETED", f"Deleted {story_id}", story_id=story_id)
        return deleted

    # ---------------- Telemetry & Activity ----------------
    def record_llm_batch(
        self,
        *,
        batch_id: str,
        provider: str,
        model: str,
        pr_count: int,
        input_words: int,
        est_input_tok: int,
        est_output_tok: int,
        http_status: int,
        duration_ms: int,
        success: bool = True,
        error_message: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO llm_batches (
                    batch_id, provider, model, pr_count, input_words,
                    est_input_tok, est_output_tok, http_status, duration_ms,
                    success, error_message, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    provider,
                    model,
                    pr_count,
                    input_words,
                    est_input_tok,
                    est_output_tok,
                    http_status,
                    duration_ms,
                    1 if success else 0,
                    error_message[:500],
                    now_iso(),
                ),
            )

    def log_activity(self, stage: str, message: str, *, story_id: str | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO activity_log (stage, message, story_id, created_at) VALUES (?, ?, ?, ?)",
                (stage, message[:500], story_id, now_iso()),
            )
            # Keep table bounded to last 500 entries
            conn.execute(
                """
                DELETE FROM activity_log
                WHERE id NOT IN (SELECT id FROM activity_log ORDER BY id DESC LIMIT 500)
                """
            )

    def list_activity(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, stage, message, story_id, created_at FROM activity_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_status_summary(self) -> dict[str, Any]:
        today = today_str()
        with self._connect() as conn:
            queued = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(word_count), 0) AS words, MIN(created_at) AS oldest "
                "FROM stories WHERE status = 'QUEUED'"
            ).fetchone()
            counts_by_status = {
                r["status"]: int(r["cnt"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM stories GROUP BY status"
                ).fetchall()
            }
            ready_today = conn.execute(
                "SELECT COUNT(*) AS cnt FROM stories WHERE status IN ('READY', 'PUBLISHED') AND substr(edited_at, 1, 10) = ?",
                (today,),
            ).fetchone()["cnt"]
            dups_today = conn.execute(
                "SELECT COUNT(*) AS cnt FROM seen_emails WHERE disposition = 'SKIPPED_DUP' AND substr(created_at, 1, 10) = ?",
                (today,),
            ).fetchone()["cnt"]
            needs_check_today = conn.execute(
                "SELECT COUNT(*) AS cnt FROM stories WHERE status IN ('NEEDS_CHECK', 'RELATED') AND day_date = ?",
                (today,),
            ).fetchone()["cnt"]
            batches_today = conn.execute(
                """
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(est_input_tok), 0) AS in_tok,
                       COALESCE(SUM(est_output_tok), 0) AS out_tok
                FROM llm_batches
                WHERE substr(created_at, 1, 10) = ?
                """,
                (today,),
            ).fetchone()

        oldest_wait_min = 0.0
        if queued["oldest"]:
            try:
                oldest_dt = datetime.datetime.fromisoformat(queued["oldest"])
                oldest_wait_min = max(0.0, (datetime.datetime.now() - oldest_dt).total_seconds() / 60.0)
            except ValueError:
                oldest_wait_min = 0.0

        return {
            "date": today,
            "queued_count": int(queued["cnt"]),
            "queued_words": int(queued["words"]),
            "oldest_wait_minutes": round(oldest_wait_min, 1),
            "ready_count": counts_by_status.get("READY", 0),
            "published_count": counts_by_status.get("PUBLISHED", 0),
            "needs_check_count": counts_by_status.get("NEEDS_CHECK", 0)
            + counts_by_status.get("RELATED", 0),
            "inbox_count": counts_by_status.get("READY", 0)
            + counts_by_status.get("NEEDS_CHECK", 0)
            + counts_by_status.get("QUEUED", 0),
            "ready_today": int(ready_today),
            "duplicates_skipped_today": int(dups_today),
            "needs_check_today": int(needs_check_today),
            "api_calls_today": int(batches_today["calls"]),
            "est_input_tokens_today": int(batches_today["in_tok"]),
            "est_output_tokens_today": int(batches_today["out_tok"]),
        }
