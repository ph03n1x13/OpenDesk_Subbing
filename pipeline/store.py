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
import threading
import time
from typing import Any, Iterator, Literal

from .config import parse_collect_since
from .dedup import (
    DedupDecision,
    compute_anchor_overlap,
    compute_shingles,
    extract_event_anchors,
    normalize_for_shingles,
    shingle_containment,
)
from .store_schema import (
    StoryConflictError,
    VALID_STATUSES,
    count_story_flags,
    init_database,
    loads_json_list,
    row_to_story_dict,
    sql_has_unchecked_flags,
)
from .utils import (
    detect_language,
    find_blob_path,
    get_paths,
    log_event,
    now_iso,
    save_blob,
    sha256_text,
    today_str,
)


class DeskStore:
    """Single source of truth for stories, attachments, dedup fingerprints, and state."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path if db_path is not None else get_paths().db_file
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    def _open_connection(
        self,
        *,
        isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
    ) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=isolation_level)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.create_function("has_unchecked_flags", 2, sql_has_unchecked_flags, deterministic=True)
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute multiple store operations atomically on a single write connection."""
        active = getattr(self._local, "conn", None)
        if active is not None:
            yield active
            return
        conn = self._open_connection(isolation_level=None)
        conn.execute("BEGIN IMMEDIATE;")
        self._local.conn = conn
        try:
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._local.conn = None
            conn.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        active = getattr(self._local, "conn", None)
        if active is not None:
            yield active
            return
        conn = self._open_connection()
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
            init_database(conn)

    # ---------------- KV State & Cross-Process Story Leases ----------------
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

    def claim_stories(self, story_ids: list[str], *, ttl_seconds: float = 600.0) -> list[str]:
        """Atomically claim `story_ids` not currently leased in SQLite (coordinates across processes)."""
        now_ts = time.time()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_state WHERE key = 'active_story_leases'"
            ).fetchone()
            raw_leases = json.loads(row["value_json"]) if row else {}
            leases = {
                str(k): float(exp)
                for k, exp in (raw_leases.items() if isinstance(raw_leases, dict) else ())
                if float(exp) > now_ts
            }
            claimed = [sid for sid in story_ids if sid and sid not in leases]
            exp_ts = now_ts + ttl_seconds
            for sid in claimed:
                leases[sid] = exp_ts
            conn.execute(
                """
                INSERT INTO kv_state (key, value_json, updated_at)
                VALUES ('active_story_leases', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (json.dumps(leases), now_iso()),
            )
            return claimed

    def release_stories(self, story_ids: list[str]) -> None:
        if not story_ids:
            return
        now_ts = time.time()
        drop = set(story_ids)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_state WHERE key = 'active_story_leases'"
            ).fetchone()
            if row is None:
                return
            raw_leases = json.loads(row["value_json"])
            leases = {
                str(k): float(exp)
                for k, exp in (raw_leases.items() if isinstance(raw_leases, dict) else ())
                if k not in drop and float(exp) > now_ts
            }
            conn.execute(
                "UPDATE kv_state SET value_json = ?, updated_at = ? WHERE key = 'active_story_leases'",
                (json.dumps(leases), now_iso()),
            )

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
        extra = (
            " AND disposition NOT IN ('NON_WHITELIST', 'BEFORE_CUTOFF')"
            if ignore_non_whitelist
            else ""
        )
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
        self,
        prefix: str,
        *,
        allowed_senders: set[str] | None = None,
        collect_since: str = "",
    ) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT imap_key, disposition, sender, received_at FROM seen_emails WHERE imap_key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        allowed = {s.lower() for s in (allowed_senders or set())}
        cutoff_dt = parse_collect_since(collect_since) if collect_since else None
        cutoff = cutoff_dt.isoformat(timespec="seconds") if cutoff_dt is not None else ""
        known: set[str] = set()
        for r in rows:
            recv = str(r["received_at"] or "")
            if cutoff and recv and recv < cutoff:
                known.add(str(r["imap_key"]))
                continue
            if (
                r["disposition"] in ("NON_WHITELIST", "BEFORE_CUTOFF")
                and str(r["sender"] or "").lower() in allowed
            ):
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
                    received_at = excluded.received_at,
                    disposition = excluded.disposition,
                    story_id = COALESCE(excluded.story_id, seen_emails.story_id)
                WHERE seen_emails.disposition IN ('NON_WHITELIST', 'BEFORE_CUTOFF')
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
    @staticmethod
    def _check_gate3_exact(
        conn: sqlite3.Connection, file_sha256: str, norm_sha: str
    ) -> DedupDecision | None:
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
            return DedupDecision(
                kind="EXACT_OR_FORMAT_DUP",
                matched_ticket_id=exact["id"],
                matched_seq_num=int(exact["seq_num"]),
                matched_status=exact["status"],
                score=1.0,
                reason=f"Exact SHA-256 match with {exact['id']}",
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
            return DedupDecision(
                kind="EXACT_OR_FORMAT_DUP",
                matched_ticket_id=exact_del["story_id"],
                matched_seq_num=None,
                matched_status="DELETED",
                score=1.0,
                reason=f"Exact SHA-256 match with previously deleted {exact_del['story_id']}",
            )
        return None

    @staticmethod
    def _check_gate4a_shingles(
        conn: sqlite3.Connection,
        shingles: list[str],
        shingle_cutoff: str,
        dup_thresh: float,
        k: int,
    ) -> DedupDecision | None:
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
        for row in (*rows_4a, *del_rows_4a):
            score = shingle_containment(shingles, loads_json_list(row["shingles_json"]))
            if score > best_shingle[0]:
                best_shingle = (score, dict(row))

        if best_shingle[1] is not None and best_shingle[0] >= dup_thresh:
            m = best_shingle[1]
            suffix = " (previously deleted)" if m["status"] == "DELETED" else ""
            return DedupDecision(
                kind="EXACT_OR_FORMAT_DUP",
                matched_ticket_id=m["id"],
                matched_seq_num=int(m["seq_num"]) if m["seq_num"] is not None else None,
                matched_status=m["status"],
                score=round(best_shingle[0], 4),
                reason=f"{best_shingle[0]:.0%} {k}-word shingle containment match with {m['id']}{suffix}",
            )
        return None

    @staticmethod
    def _check_gate4b_anchors(
        conn: sqlite3.Connection,
        anchors: dict[str, list[str]],
        event_cutoff: str,
        event_thresh: float,
    ) -> DedupDecision | None:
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
            return DedupDecision(
                kind="SAME_EVENT_DIFF_ANGLE",
                matched_ticket_id=m["id"],
                matched_seq_num=int(m["seq_num"]),
                matched_status=m["status"],
                score=best_event[0],
                reason=(
                    f"Same-event anchor overlap {best_event[0]:.0%} "
                    f"({best_event[1]} shared entities) with {m['id']}"
                ),
            )
        return None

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

        shingle_cutoff = (datetime.date.today() - datetime.timedelta(days=shingle_days)).isoformat()
        event_cutoff = (datetime.date.today() - datetime.timedelta(days=event_days)).isoformat()

        with self._connect() as conn:
            for decision in (
                self._check_gate3_exact(conn, file_sha256, norm_sha),
                self._check_gate4a_shingles(conn, shingles, shingle_cutoff, dup_thresh, k),
                self._check_gate4b_anchors(conn, anchors, event_cutoff, event_thresh),
            ):
                if decision is not None:
                    return decision, norm_sha, shingles, anchors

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
        return row_to_story_dict(row)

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
        return [row_to_story_dict(r) for r in rows]

    @staticmethod
    def _build_list_where_clause(
        view: str, day_date: str | None, search: str
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        v = (view or "inbox").strip().lower()
        view_clauses = {
            "inbox": "s.status IN ('READY', 'NEEDS_CHECK', 'QUEUED')",
            "ready": "s.status = 'READY'",
            "queued": "s.status = 'QUEUED'",
            "needs_check": (
                "(s.status IN ('NEEDS_CHECK', 'RELATED') "
                "OR (s.status = 'READY' AND has_unchecked_flags(s.flags_json, s.checked_flags_json) = 1))"
            ),
            "published": "s.status = 'PUBLISHED'",
            "archived": "s.status = 'ARCHIVED'",
        }
        if v in view_clauses:
            clauses.append(view_clauses[v])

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
        return where_sql, params

    @staticmethod
    def _hydrate_story_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for r in rows:
            flag_cnt, unchecked = count_story_flags(r["flags_json"], r["checked_flags_json"])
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
                    "revision": int(r["revision"]),
                    "photo_count": int(r["photo_count"]),
                    "flag_count": flag_cnt,
                    "unchecked_flag_count": unchecked,
                    "related_count": int(r["related_count"]),
                    "created_at": r["created_at"],
                    "edited_at": r["edited_at"],
                    "published_at": r["published_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return results

    def list_stories(
        self,
        *,
        view: str = "inbox",
        day_date: str | None = None,
        search: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._build_list_where_clause(view, day_date, search)
        sql = f"""
            SELECT
                s.id, s.day_date, s.seq_num, s.status, s.related_to_id,
                s.source_type, s.sender, s.subject, s.received_at,
                s.primary_filename, s.detected_language, s.word_count,
                s.headline, s.subhead, s.flags_json, s.checked_flags_json,
                s.quarantine_reason, s.editor_edited, s.revision,
                s.created_at, s.edited_at, s.published_at, s.updated_at,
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
        return self._hydrate_story_rows(rows)

    def get_story_detail(self, story_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
            if row is None:
                return None
            story = row_to_story_dict(row)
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
                SELECT id, seq_num, status, revision, sender, subject, primary_filename,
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
        expected_revision: int | None = None,
        force_overwrite: bool = False,
    ) -> bool:
        """Persist LLM output. Guards against overwriting editor-modified or non-queued stories unless `force_overwrite=True`."""
        ts = now_iso()
        where_clauses = ["id = ?"]
        where_params: list[Any] = [story_id]
        if expected_revision is not None:
            where_clauses.append("revision = ?")
            where_params.append(int(expected_revision))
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
                    revision = revision + 1,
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
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status!r}")

        sets: list[str] = ["updated_at = ?", "revision = revision + 1"]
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

        where_sql = "id = ?"
        params.append(story_id)
        if expected_revision is not None:
            where_sql += " AND revision = ?"
            params.append(int(expected_revision))

        conflict = False
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE stories SET {', '.join(sets)} WHERE {where_sql}",
                params,
            )
            if cur.rowcount == 0:
                if expected_revision is not None:
                    exists = conn.execute(
                        "SELECT 1 FROM stories WHERE id = ?", (story_id,)
                    ).fetchone()
                    if exists is not None:
                        conflict = True
                    else:
                        return None
                else:
                    return None
        if conflict:
            raise StoryConflictError(story_id, self.get_story_detail(story_id))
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
            needs_check_total = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM stories s
                WHERE s.status IN ('NEEDS_CHECK', 'RELATED')
                   OR (s.status = 'READY' AND has_unchecked_flags(s.flags_json, s.checked_flags_json) = 1)
                """
            ).fetchone()["cnt"]
            needs_check_today = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM stories s
                WHERE (s.status IN ('NEEDS_CHECK', 'RELATED')
                       OR (s.status = 'READY' AND has_unchecked_flags(s.flags_json, s.checked_flags_json) = 1))
                  AND s.day_date = ?
                """,
                (today,),
            ).fetchone()["cnt"]
            state_meta = conn.execute(
                """
                SELECT COUNT(*) AS story_cnt,
                       COALESCE(MAX(updated_at), '') AS max_upd,
                       COALESCE(SUM(revision), 0) AS sum_rev,
                       (SELECT COUNT(*) FROM story_attachments) AS att_cnt
                FROM stories
                """
            ).fetchone()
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

        state_token = (
            f"{int(state_meta['story_cnt'])}:{int(state_meta['sum_rev'])}:"
            f"{int(state_meta['att_cnt'])}:{state_meta['max_upd']}"
        )

        return {
            "date": today,
            "queued_count": int(queued["cnt"]),
            "queued_words": int(queued["words"]),
            "oldest_wait_minutes": round(oldest_wait_min, 1),
            "ready_count": counts_by_status.get("READY", 0),
            "published_count": counts_by_status.get("PUBLISHED", 0),
            "needs_check_count": int(needs_check_total),
            "inbox_count": counts_by_status.get("READY", 0)
            + counts_by_status.get("NEEDS_CHECK", 0)
            + counts_by_status.get("QUEUED", 0),
            "ready_today": int(ready_today),
            "duplicates_skipped_today": int(dups_today),
            "needs_check_today": int(needs_check_today),
            "api_calls_today": int(batches_today["calls"]),
            "est_input_tokens_today": int(batches_today["in_tok"]),
            "est_output_tokens_today": int(batches_today["out_tok"]),
            "state_token": state_token,
        }
