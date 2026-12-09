"""
pipeline/store_schema.py — SQLite WAL Schema DDL, Migrations & Row Helpers
==========================================================================
Holds the `state/desk.db` schema definition, `PRAGMA user_version` migrations,
and row helpers used by `DeskStore`.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any

SCHEMA_VERSION = 2
VALID_STATUSES = {"QUEUED", "READY", "PUBLISHED", "NEEDS_CHECK", "RELATED", "ARCHIVED"}


class StoryConflictError(Exception):
    """Raised when an optimistic-concurrency `expected_revision` check fails."""

    def __init__(self, story_id: str, current_story: dict[str, Any] | None) -> None:
        super().__init__(f"Story '{story_id}' was modified in another session.")
        self.story_id = story_id
        self.current_story = current_story


SCHEMA_SQL = """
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
    revision             INTEGER NOT NULL DEFAULT 1,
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


def _loads_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except Exception:
        return []


def count_story_flags(flags_raw: str | None, checked_raw: str | None) -> tuple[int, int]:
    """Return `(real_flag_count, unchecked_flag_count)` ignoring blank or `none:` entries."""
    flags = _loads_list(flags_raw)
    checked = set(_loads_list(checked_raw))
    real_indices = [
        idx
        for idx, f in enumerate(flags)
        if str(f).strip() and not str(f).strip().lower().startswith("none:")
    ]
    unchecked = sum(1 for idx in real_indices if idx not in checked)
    return len(real_indices), unchecked


def sql_has_unchecked_flags(flags_raw: str | None, checked_raw: str | None) -> int:
    """Deterministic SQLite scalar returning `1` when a story has >=1 unchecked real flag."""
    _, unchecked = count_story_flags(flags_raw, checked_raw)
    return 1 if unchecked > 0 else 0


def _row_to_story_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["body_paragraphs"] = _loads_list(d.pop("body_paragraphs_json", "[]"))
    d["statistics"] = _loads_list(d.pop("statistics_json", "[]"))
    d["flags"] = _loads_list(d.pop("flags_json", "[]"))
    d["checked_flags"] = _loads_list(d.pop("checked_flags_json", "[]"))
    d["editor_edited"] = bool(d.get("editor_edited", 0))
    d["revision"] = int(d.get("revision", 1))
    return d


def init_database(conn: sqlite3.Connection) -> None:
    """Enable SQLite WAL mode, apply schema DDL, and run incremental `user_version` migrations."""
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(SCHEMA_SQL)

    current_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
    if current_ver < SCHEMA_VERSION:
        story_cols = {
            str(r[1]) for r in conn.execute("PRAGMA table_info(stories);").fetchall()
        }
        if "revision" not in story_cols:
            conn.execute("ALTER TABLE stories ADD COLUMN revision INTEGER NOT NULL DEFAULT 1;")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")


def import_v1_archive_ledger(conn: sqlite3.Connection, legacy_path: Path, now_ts: str) -> int:
    """One-time boot import of `seen_emails`, `daily_counters`, and fingerprints from `v1` `archive_ledger.db`."""
    if not legacy_path.is_file() or legacy_path.stat().st_size == 0:
        return 0
    if int(conn.execute("SELECT COUNT(*) FROM seen_emails").fetchone()[0]) > 0:
        return 0
    if conn.execute("SELECT 1 FROM kv_state WHERE key = 'v1_ledger_imported'").fetchone():
        return 0

    imported = 0
    leg = sqlite3.connect(str(legacy_path), timeout=10.0)
    leg.row_factory = sqlite3.Row
    try:
        tables = {str(r[0]) for r in leg.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "daily_counters" in tables:
            for r in leg.execute("SELECT day_date, last_seq FROM daily_counters").fetchall():
                conn.execute(
                    "INSERT INTO daily_counters (day_date, last_seq) VALUES (?, ?) "
                    "ON CONFLICT(day_date) DO UPDATE SET last_seq = MAX(daily_counters.last_seq, excluded.last_seq)",
                    (r["day_date"], int(r["last_seq"])),
                )
        if "seen_emails" in tables:
            cols = {str(r[1]) for r in leg.execute("PRAGMA table_info(seen_emails)").fetchall()}
            tcol = "pr_ticket_id" if "pr_ticket_id" in cols else "story_id"
            for r in leg.execute("SELECT * FROM seen_emails").fetchall():
                cur = conn.execute(
                    "INSERT OR IGNORE INTO seen_emails "
                    "(imap_key, message_id, sender, forwarded_from, subject, received_at, disposition, story_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        r["imap_key"], r["message_id"], r["sender"], r["forwarded_from"],
                        r["subject"], r["received_at"], r["disposition"],
                        r[tcol] if tcol in r.keys() else None, r["created_at"] or now_ts,
                    ),
                )
                imported += max(0, cur.rowcount)
        if "pr_records" in tables:
            for r in leg.execute("SELECT * FROM pr_records").fetchall():
                if str(r["status"] or "") not in ("NEEDS_CHECK", "RELATED") and (
                    r["file_sha256"] or r["norm_text_sha256"] or r["shingles_json"]
                ):
                    conn.execute(
                        "INSERT INTO deleted_fingerprints "
                        "(story_id, day_date, file_sha256, norm_text_sha256, shingles_json, deleted_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            r["ticket_id"], r["day_date"], r["file_sha256"],
                            r["norm_text_sha256"], r["shingles_json"],
                            r["packaged_at"] or r["queued_at"] or now_ts,
                        ),
                    )
        conn.execute(
            "INSERT OR REPLACE INTO kv_state (key, value_json, updated_at) VALUES ('v1_ledger_imported', ?, ?)",
            (json.dumps({"imported_emails": imported}), now_ts),
        )
    finally:
        leg.close()
    return imported
