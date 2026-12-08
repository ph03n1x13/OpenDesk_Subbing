"""
pipeline/ledger.py — Permanent SQLite Archive Ledger & 4-Gate Deduplication Engine
==================================================================================
Provides crash-safe, deletion-proof state tracking in `state/archive_ledger.db`
(SQLite WAL mode, ~300 KB/year) and executes all 4 deduplication gates at `0` LLM tokens:

- Gate 1 : IMAP UID (`mailbox:uidvalidity:uid`)
- Gate 2 : RFC 5322 `Message-ID` header
- Gate 3 : Raw primary document `SHA-256` & normalized text `SHA-256`
- Gate 4A: 4-word sliding Shingle Containment (>= 0.85) — catches cross-format
           duplicates (`A.docx` vs `C.pdf`) and rescues any new attached photos!
- Gate 4B: Hard-Anchor Event Overlap (>= 0.55 on Entities + Numbers + Dates, with
           Bengali digit `০-৯` -> `0-9` normalization) — catches rewritten/re-angled
           PRs covering the same event (`A.docx` vs `B.docx`), parks `B` in
           `needs_check/`, and records a pre-heading `⚠️ CAUTION` banner on `A`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import hashlib
import json
import re
import shutil
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Iterator

from .utils import (
    LEDGER_DB_FILE,
    get_paths,
    log_event,
    now_iso,
    sha256_bytes,
    sha256_text,
    today_str,
    unique_file_path,
)

# Translation table converting Bengali numerals (০-৯) to ASCII numerals (0-9)
# so `৫,০০০ কোটি` and `5,000 crore` produce the exact same numeric anchor `5000`!
BANGLA_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

# Common English stopwords / calendar words excluded from Title-Case entity anchors
ENTITY_STOPWORDS = {
    "The", "This", "That", "These", "Those", "Press", "Release", "News",
    "Media", "Date", "Subject", "From", "Sent", "Monday", "Tuesday",
    "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "January",
    "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
    "Today", "Yesterday", "Dear", "Sir", "Madam", "For", "Immediate",
    "However", "Meanwhile", "Speaking", "According", "Officials",
    "Addressing", "During", "After", "Under", "Also",
}

# Location words dropped only when standalone (so "Bangladesh Bank" != "Dhaka Bank")
STANDALONE_ENTITY_STOPWORDS = {"Bangladesh", "Dhaka"}

# Leading Bengali function words stripped from captured institutional spans
BANGLA_LEADING_STOPWORDS = {
    unicodedata.normalize("NFC", w)
    for w in {
        "এবং", "ও", "তারিখে", "থেকে", "জন্য", "এর",
        "অনুষ্ঠানে", "প্রধান", "বিশেষ", "মধ্যে", "একটি", "এই", "গত", "আজ",
    }
}

# Bengali institutional / designation markers used to capture key Bengali proper nouns
BANGLA_ENTITY_SUFFIX_RE = re.compile(
    unicodedata.normalize(
        "NFC",
        r"((?:[\u0980-\u09FF]{2,}\s+){1,3}"
        r"(?:ব্যাংক|লিমিটেড|মন্ত্রণালয়|বিভাগ|কমিশন|কর্পোরেশন|বিশ্ববিদ্যালয়|ফাউন্ডেশন|অ্যাসোসিয়েশন|গ্রুপ|কোম্পানি))",
    )
)

# Multi-word Title-Case English Proper Nouns (e.g. `Prime Bank`, `Toyo Auto`, `Md Shafiqul Islam`)
ENGLISH_PROPER_SPAN_RE = re.compile(r"\b([A-Z][a-zA-Z&'.]{1,}(?:\s+[A-Z][a-zA-Z&'.]{1,}){0,4})\b")

# All-caps organizational/financial acronyms (3-8 letters, e.g. `BMU`, `PKSF`, `NBR`, `MoU`, `CSR`)
ACRONYM_RE = re.compile(r"\b([A-Z]{3,8}|MoU|SME|CSR|CEO|AGM|IPO)\b")

# Numeric figures (currencies, percentages, counts >= 2 digits, excluding bare 4-digit current years)
NUMBER_TOKEN_RE = re.compile(r"\b\d+(?:,\d+)*(?:\.\d+)?\b")

# Month names (English & Bengali) mapped to month numbers `01..12` for canonical date anchors
_RAW_MONTH_MAP = {
    "jan": "01", "january": "01", "জানুয়ারি": "01", "জানুয়ারি": "01",
    "feb": "02", "february": "02", "ফেব্রুয়ারি": "02", "ফেব্রুয়ারি": "02",
    "mar": "03", "march": "03", "মার্চ": "03",
    "apr": "04", "april": "04", "এপ্রিল": "04",
    "may": "05", "মে": "05",
    "jun": "06", "june": "06", "জুন": "06",
    "jul": "07", "july": "07", "জুলাই": "07",
    "aug": "08", "august": "08", "আগস্ট": "08",
    "sep": "09", "sept": "09", "september": "09", "সেপ্টেম্বর": "09",
    "oct": "10", "october": "10", "অক্টোবর": "10",
    "nov": "11", "november": "11", "নভেম্বর": "11",
    "dec": "12", "december": "12", "ডিসেম্বর": "12",
}
MONTH_MAP = {unicodedata.normalize("NFC", k): v for k, v in _RAW_MONTH_MAP.items()}


# ---------------------------------------------------------------------------
# 1. TEXT FINGERPRINTING HELPERS (SHINGLES & HARD EVENT ANCHORS)
# ---------------------------------------------------------------------------
def normalize_for_shingles(text: str) -> list[str]:
    """
    Normalize text into clean word tokens for cross-format shingle matching:
    - Converts Bengali digits to ASCII digits
    - Strips URLs, email addresses, and `Page X of Y` markers
    - Lowercases Latin text while keeping UTF-8 Bengali intact
    """
    cleaned = text.translate(BANGLA_DIGIT_MAP)
    cleaned = re.sub(r"https?://\S+|www\.\S+|\S+@\S+", " ", cleaned)
    cleaned = re.sub(r"\bpage\s+\d+\s+of\s+\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.lower()
    cleaned = re.sub(r"[^\w\u0980-\u09FF\s]", " ", cleaned, flags=re.UNICODE)
    return [tok for tok in cleaned.split() if tok]


DEFAULT_MAX_SHINGLES = 500
MAX_UINT64_HEX = "ffffffffffffffff"


def compute_shingles(text: str, k: int = 4, max_shingles: int = DEFAULT_MAX_SHINGLES) -> list[str]:
    """
    Compute deterministic 64-bit `blake2b` hex hashes of sliding `k`-word phrases.
    If a very long PR has more than `max_shingles`, keeps the smallest `max_shingles`
    hashes (bottom-k MinHash sketch) so containment remains unbiased and fast.
    """
    words = normalize_for_shingles(text)
    if not words:
        return []
    if len(words) < k:
        digest = hashlib.blake2b(" ".join(words).encode("utf-8"), digest_size=8).hexdigest()
        return [digest]

    hashes: set[str] = set()
    for idx in range(len(words) - k + 1):
        phrase = " ".join(words[idx : idx + k])
        digest = hashlib.blake2b(phrase.encode("utf-8"), digest_size=8).hexdigest()
        hashes.add(digest)

    sorted_hashes = sorted(hashes)
    return sorted_hashes[:max_shingles]


def shingle_containment(
    shingles_a: list[str],
    shingles_b: list[str],
    *,
    max_shingles: int = DEFAULT_MAX_SHINGLES,
) -> float:
    """
    Return unbiased bottom-k containment overlap `|A_sub ∩ B_sub| / min(|A_sub|, |B_sub|)`
    by restricting both sketches to their common hash-space prefix `[0, min(bound_a, bound_b)]`.
    """
    if not shingles_a or not shingles_b:
        return 0.0
    bound_a = max(shingles_a) if len(shingles_a) >= max_shingles else MAX_UINT64_HEX
    bound_b = max(shingles_b) if len(shingles_b) >= max_shingles else MAX_UINT64_HEX
    common_bound = min(bound_a, bound_b)

    sub_a = {h for h in shingles_a if h <= common_bound}
    sub_b = {h for h in shingles_b if h <= common_bound}
    denom = min(len(sub_a), len(sub_b))
    if denom == 0:
        return 0.0
    return len(sub_a & sub_b) / denom


def extract_event_anchors(text: str) -> dict[str, list[str]]:
    """
    Extract language-resilient Hard Event Anchors (`entities`, `numbers`, `dates`)
    used by Gate 4B to detect when two differently written PRs (`A.docx` vs `B.docx`)
    describe the exact same real-world event.
    """
    digit_norm = unicodedata.normalize("NFC", text).translate(BANGLA_DIGIT_MAP)

    # 1. Entities (Multi-word English Proper Nouns + Acronyms + Bengali Org Spans)
    latin_entities: set[str] = set()
    bn_entities: set[str] = set()
    for match in ENGLISH_PROPER_SPAN_RE.finditer(digit_norm):
        raw_span = match.group(1).strip(" .,'")
        parts = [p for p in raw_span.split() if p not in ENTITY_STOPWORDS]
        if not parts or (len(parts) == 1 and parts[0] in STANDALONE_ENTITY_STOPWORDS):
            continue
        norm_ent = " ".join(parts).lower()
        if len(norm_ent) >= 4:
            latin_entities.add(norm_ent)

    for match in ACRONYM_RE.finditer(digit_norm):
        acr = match.group(1)
        if acr not in {"THE", "AND", "FOR", "PDF", "DOC"}:
            latin_entities.add(acr.lower())

    for match in BANGLA_ENTITY_SUFFIX_RE.finditer(digit_norm):
        tokens = match.group(1).split()
        while len(tokens) > 1 and tokens[0] in BANGLA_LEADING_STOPWORDS:
            tokens.pop(0)
        if len(tokens) < 2:
            continue
        bn_ent = " ".join(tokens)
        if len(bn_ent) >= 5:
            bn_entities.add(bn_ent)

    latin_sorted = sorted(latin_entities)
    bn_sorted = sorted(bn_entities)
    if len(latin_sorted) <= 30:
        capped_entities = latin_sorted + bn_sorted[: 60 - len(latin_sorted)]
    elif len(bn_sorted) <= 30:
        capped_entities = latin_sorted[: 60 - len(bn_sorted)] + bn_sorted
    else:
        capped_entities = latin_sorted[:30] + bn_sorted[:30]

    # 2. Canonical Day-Month Date Pairs (extracted first so date tokens don't double as numbers)
    dates: set[str] = set()
    date_spans: list[tuple[int, int]] = []
    lower_norm = digit_norm.lower()
    # Pattern A: `26 November` or `২৬ জানুয়ারি` or `৫ মে`
    for m in re.finditer(
        r"(?<![\w\u0980-\u09FF])(\d{1,2})\s*(?:st|nd|rd|th)?\s+([a-z\u0980-\u09FF]{2,15})(?![\w\u0980-\u09FF])",
        lower_norm,
    ):
        day = int(m.group(1))
        mon_word = m.group(2)
        if 1 <= day <= 31 and mon_word in MONTH_MAP:
            dates.add(f"{day:02d}-{MONTH_MAP[mon_word]}")
            date_spans.append(m.span())
    # Pattern B: `November 26`
    for m in re.finditer(r"\b([a-z]{3,10})\s+(\d{1,2})(?:st|nd|rd|th)?\b", lower_norm):
        mon_word = m.group(1)
        day = int(m.group(2))
        if 1 <= day <= 31 and mon_word in MONTH_MAP:
            dates.add(f"{day:02d}-{MONTH_MAP[mon_word]}")
            date_spans.append(m.span())
    # Pattern C: `26.11.2026` or `26/11/2026`
    for m in re.finditer(r"\b(\d{1,2})[./-](\d{1,2})[./-]20\d{2}\b", lower_norm):
        d1, d2 = int(m.group(1)), int(m.group(2))
        if 1 <= d1 <= 31 and 1 <= d2 <= 12:
            dates.add(f"{d1:02d}-{d2:02d}")
            date_spans.append(m.span())

    # 3. Significant Numbers (blank out matched date spans first; skip current & adjacent years)
    chars = list(digit_norm)
    for start, end in date_spans:
        chars[start:end] = [" "] * (end - start)
    num_scan_text = "".join(chars)

    curr_year = datetime.date.today().year
    skip_years = {str(y) for y in range(curr_year - 1, curr_year + 2)}
    numbers: set[str] = set()
    for match in NUMBER_TOKEN_RE.finditer(num_scan_text):
        num = match.group(0).replace(",", "")
        if num in skip_years:
            continue
        if len(num.replace(".", "")) >= 2:
            numbers.add(num)

    return {
        "entities": capped_entities,
        "numbers": sorted(numbers)[:40],
        "dates": sorted(dates)[:15],
    }


def compute_anchor_overlap(anchors_a: dict[str, list[str]], anchors_b: dict[str, list[str]]) -> tuple[float, int]:
    """
    Compare two Hard Event Anchor sets and return `(weighted_score, shared_entity_count)`.
    Requires at least 2 shared named entities/acronyms so two unrelated stories
    that happen to share a date or number never false-trigger!
    """
    ent_a = set(anchors_a.get("entities", []))
    ent_b = set(anchors_b.get("entities", []))
    shared_entities = len(ent_a & ent_b)
    if shared_entities < 2:
        return 0.0, shared_entities

    ent_denom = max(min(len(ent_a), len(ent_b)), 1)
    ent_ratio = shared_entities / ent_denom

    num_a = set(anchors_a.get("numbers", [])) | set(anchors_a.get("dates", []))
    num_b = set(anchors_b.get("numbers", [])) | set(anchors_b.get("dates", []))
    if num_a and num_b:
        num_ratio = len(num_a & num_b) / max(min(len(num_a), len(num_b)), 1)
        score = (0.65 * ent_ratio) + (0.35 * num_ratio)
    else:
        # If one PR contains zero numbers/dates, rely strictly on stronger entity overlap
        score = 0.85 * ent_ratio

    return round(score, 4), shared_entities


# ---------------------------------------------------------------------------
# 2. DEDUPLICATION RESULT DATACLASS
# ---------------------------------------------------------------------------
@dataclass
class DedupDecision:
    """Result returned by Gate 3 + Gate 4A + Gate 4B evaluation."""

    kind: str  # "UNIQUE" | "EXACT_OR_FORMAT_DUP" | "SAME_EVENT_DIFF_ANGLE"
    matched_ticket_id: str | None = None
    matched_seq_num: int | None = None
    matched_status: str | None = None
    matched_unedited_dir: str | None = None
    matched_output_dir: str | None = None
    matched_output_docx: str | None = None
    score: float = 0.0
    reason: str = ""


# ---------------------------------------------------------------------------
# 3. SQLITE ARCHIVE LEDGER MANAGER
# ---------------------------------------------------------------------------
class ArchiveLedger:
    """
    Manages `state/archive_ledger.db` (SQLite WAL).
    Even if editors move or delete folders in `workspace/ready_for_cms/`, all
    fingerprints persist here permanently so emails/PRs are never re-downloaded.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path if db_path is not None else get_paths().ledger_db_file
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection with foreign keys enabled, commit on success, and close cleanly."""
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
                    pr_ticket_id    TEXT,
                    created_at      TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_emails_msgid ON seen_emails(message_id);

                CREATE TABLE IF NOT EXISTS pr_records (
                    ticket_id           TEXT PRIMARY KEY,
                    day_date            TEXT NOT NULL,
                    seq_num             INTEGER NOT NULL,
                    status              TEXT NOT NULL,
                    sender              TEXT NOT NULL,
                    subject             TEXT NOT NULL,
                    primary_filename    TEXT,
                    detected_language   TEXT,
                    word_count          INTEGER DEFAULT 0,
                    file_sha256         TEXT,
                    norm_text_sha256    TEXT,
                    shingles_json       TEXT,
                    anchors_json        TEXT,
                    unedited_dir        TEXT,
                    output_dir          TEXT,
                    output_docx_path    TEXT,
                    caution_notes_json  TEXT DEFAULT '[]',
                    retry_count         INTEGER DEFAULT 0,
                    queued_at           TEXT NOT NULL,
                    packaged_at         TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_pr_file_sha ON pr_records(file_sha256);
                CREATE INDEX IF NOT EXISTS idx_pr_norm_sha ON pr_records(norm_text_sha256);
                CREATE INDEX IF NOT EXISTS idx_pr_day_date ON pr_records(day_date);
                CREATE INDEX IF NOT EXISTS idx_pr_status   ON pr_records(status);

                CREATE TABLE IF NOT EXISTS pr_images (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id       TEXT NOT NULL REFERENCES pr_records(ticket_id),
                    image_sha256    TEXT NOT NULL,
                    saved_filename  TEXT NOT NULL,
                    UNIQUE(ticket_id, image_sha256)
                );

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
                    created_at      TEXT NOT NULL
                );
                """
            )

    # ---------------- Ticket ID Allocation ----------------
    def allocate_ticket_id(self, day_date: str | None = None) -> tuple[str, int, str]:
        """
        Atomically allocate the next sequential daily Ticket ID.
        Returns `(ticket_id, seq_num, day_date)`, e.g. `("PR-20261204-001", 1, "2026-12-04")`.
        """
        day = day_date or today_str()
        compact_day = day.replace("-", "")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_counters (day_date, last_seq)
                VALUES (?, 1)
                ON CONFLICT(day_date) DO UPDATE SET last_seq = last_seq + 1;
                """,
                (day,),
            )
            row = conn.execute(
                "SELECT last_seq FROM daily_counters WHERE day_date = ?;",
                (day,),
            ).fetchone()
            seq = int(row["last_seq"])
        return f"PR-{compact_day}-{seq:03d}", seq, day

    # ---------------- Gate 1 & Gate 2 (Email Identity) ----------------
    def get_seen_imap_keys(
        self,
        prefix: str,
        *,
        allowed_senders: set[str] | None = None,
    ) -> set[str]:
        """
        Return `imap_key` values already recorded for `prefix` (`<folder>:<uidvalidity>:`).
        Excludes `NON_WHITELIST` rows whose sender is now present in `allowed_senders`
        so newly whitelisted senders are automatically picked up on the next poll.
        """
        with self._connect() as conn:
            if prefix:
                upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
                rows = conn.execute(
                    """
                    SELECT imap_key, sender, disposition
                    FROM seen_emails
                    WHERE imap_key >= ? AND imap_key < ?;
                    """,
                    (prefix, upper),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT imap_key, sender, disposition FROM seen_emails;"
                ).fetchall()

        seen: set[str] = set()
        for row in rows:
            if (
                row["disposition"] == "NON_WHITELIST"
                and allowed_senders is not None
                and (row["sender"] or "").lower() in allowed_senders
            ):
                continue
            seen.add(row["imap_key"])
        return seen

    def is_email_seen(
        self,
        imap_key: str,
        message_id: str | None,
        *,
        ignore_non_whitelist: bool = False,
    ) -> bool:
        """Return True if either `imap_key` (Gate 1) or `Message-ID` (Gate 2) was already handled."""
        extra = " AND disposition != 'NON_WHITELIST'" if ignore_non_whitelist else ""
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT 1 FROM seen_emails WHERE imap_key = ?{extra} LIMIT 1;",
                (imap_key,),
            ).fetchone()
            if row:
                return True
            if message_id and message_id.strip():
                row2 = conn.execute(
                    f"SELECT 1 FROM seen_emails WHERE message_id = ?{extra} LIMIT 1;",
                    (message_id.strip(),),
                ).fetchone()
                if row2:
                    return True
        return False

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
        pr_ticket_id: str | None = None,
    ) -> None:
        """Record an email's final intake disposition (or promote a cached NON_WHITELIST row)."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO seen_emails (
                    imap_key, message_id, sender, forwarded_from, subject,
                    received_at, disposition, pr_ticket_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(imap_key) DO UPDATE SET
                    message_id     = excluded.message_id,
                    sender         = excluded.sender,
                    forwarded_from = excluded.forwarded_from,
                    subject        = excluded.subject,
                    received_at    = excluded.received_at,
                    disposition    = excluded.disposition,
                    pr_ticket_id   = excluded.pr_ticket_id,
                    created_at     = excluded.created_at
                WHERE seen_emails.disposition = 'NON_WHITELIST'
                  AND excluded.disposition != 'NON_WHITELIST';
                """,
                (
                    imap_key,
                    (message_id or "").strip() or None,
                    sender,
                    forwarded_from,
                    subject,
                    received_at,
                    disposition,
                    pr_ticket_id,
                    now_iso(),
                ),
            )

    # ---------------- Gate 3, Gate 4A & Gate 4B (Content & Event Dedup) ----------------
    def evaluate_duplication(
        self,
        *,
        file_sha256: str,
        extracted_text: str,
        dedup_cfg: dict[str, Any],
    ) -> tuple[DedupDecision, str, list[str], dict[str, list[str]]]:
        """
        Evaluate a newly extracted PR against historical records in `pr_records`.
        Returns `(decision, norm_text_sha256, shingles_list, anchors_dict)`.
        """
        k = int(dedup_cfg.get("shingle_size_words", 4))
        dup_thresh = float(dedup_cfg.get("exact_or_format_dup_threshold", 0.85))
        anchor_thresh = float(dedup_cfg.get("same_event_anchor_threshold", 0.55))
        shingle_days = int(dedup_cfg.get("shingle_lookback_days", 30))
        event_days = int(dedup_cfg.get("same_event_lookback_days", 3))

        norm_tokens = normalize_for_shingles(extracted_text)
        norm_sha = sha256_text(" ".join(norm_tokens))
        shingles = compute_shingles(extracted_text, k=k)
        anchors = extract_event_anchors(extracted_text)

        cutoff_shingle = (
            datetime.date.today() - datetime.timedelta(days=shingle_days)
        ).isoformat()
        cutoff_event = (
            datetime.date.today() - datetime.timedelta(days=event_days)
        ).isoformat()
        cutoff_query = min(cutoff_shingle, cutoff_event)

        with self._connect() as conn:
            # Gate 3: Exact file byte SHA-256 or exact normalized text SHA-256
            exact_row = conn.execute(
                """
                SELECT ticket_id, seq_num, status, unedited_dir, output_dir, output_docx_path
                FROM pr_records
                WHERE (file_sha256 = ? OR norm_text_sha256 = ?)
                  AND status IN ('READY_FOR_BATCH', 'PACKAGED')
                ORDER BY queued_at ASC LIMIT 1;
                """,
                (file_sha256, norm_sha),
            ).fetchone()

            if exact_row:
                return (
                    DedupDecision(
                        kind="EXACT_OR_FORMAT_DUP",
                        matched_ticket_id=exact_row["ticket_id"],
                        matched_seq_num=exact_row["seq_num"],
                        matched_status=exact_row["status"],
                        matched_unedited_dir=exact_row["unedited_dir"],
                        matched_output_dir=exact_row["output_dir"],
                        matched_output_docx=exact_row["output_docx_path"],
                        score=1.0,
                        reason=f"Exact SHA-256 match with {exact_row['ticket_id']}",
                    ),
                    norm_sha,
                    shingles,
                    anchors,
                )

            # Fetch recent active PRs for Gate 4A (Shingles) and Gate 4B (Event Anchors)
            recent_rows = conn.execute(
                """
                SELECT ticket_id, day_date, seq_num, status, subject,
                       shingles_json, anchors_json,
                       unedited_dir, output_dir, output_docx_path
                FROM pr_records
                WHERE day_date >= ?
                  AND status IN ('READY_FOR_BATCH', 'PACKAGED')
                ORDER BY queued_at ASC;
                """,
                (cutoff_query,),
            ).fetchall()

        # Gate 4A: Cross-Format Shingle Containment (`A.docx` vs `C.pdf`)
        best_shingle_row = None
        best_shingle_score = 0.0
        for row in recent_rows:
            if row["day_date"] < cutoff_shingle:
                continue
            prev_shingles = json.loads(row["shingles_json"] or "[]")
            overlap = shingle_containment(shingles, prev_shingles)
            if overlap > best_shingle_score:
                best_shingle_score = overlap
                best_shingle_row = row

        if best_shingle_row is not None and best_shingle_score >= dup_thresh:
            return (
                DedupDecision(
                    kind="EXACT_OR_FORMAT_DUP",
                    matched_ticket_id=best_shingle_row["ticket_id"],
                    matched_seq_num=best_shingle_row["seq_num"],
                    matched_status=best_shingle_row["status"],
                    matched_unedited_dir=best_shingle_row["unedited_dir"],
                    matched_output_dir=best_shingle_row["output_dir"],
                    matched_output_docx=best_shingle_row["output_docx_path"],
                    score=round(best_shingle_score, 4),
                    reason=(
                        f"{best_shingle_score:.0%} 4-word shingle containment match "
                        f"with {best_shingle_row['ticket_id']}"
                    ),
                ),
                norm_sha,
                shingles,
                anchors,
            )

        # Gate 4B: Same-Event / Different-Angle Anchor Overlap (`A.docx` vs `B.docx`)
        best_anchor_row = None
        best_anchor_score = 0.0
        for row in recent_rows:
            if row["day_date"] < cutoff_event:
                continue
            prev_anchors = json.loads(row["anchors_json"] or "{}")
            a_score, shared_ents = compute_anchor_overlap(anchors, prev_anchors)
            if shared_ents >= 2 and a_score > best_anchor_score:
                best_anchor_score = a_score
                best_anchor_row = row

        if best_anchor_row is not None and best_anchor_score >= anchor_thresh:
            return (
                DedupDecision(
                    kind="SAME_EVENT_DIFF_ANGLE",
                    matched_ticket_id=best_anchor_row["ticket_id"],
                    matched_seq_num=best_anchor_row["seq_num"],
                    matched_status=best_anchor_row["status"],
                    matched_unedited_dir=best_anchor_row["unedited_dir"],
                    matched_output_dir=best_anchor_row["output_dir"],
                    matched_output_docx=best_anchor_row["output_docx_path"],
                    score=best_anchor_score,
                    reason=(
                        f"Same-event anchor score {best_anchor_score:.0%} "
                        f"with {best_anchor_row['ticket_id']} ({best_anchor_row['subject']})"
                    ),
                ),
                norm_sha,
                shingles,
                anchors,
            )

        return DedupDecision(kind="UNIQUE"), norm_sha, shingles, anchors

    # ---------------- PR Registration & Photo Rescue ----------------
    def register_ready_pr(
        self,
        *,
        ticket_id: str,
        day_date: str,
        seq_num: int,
        sender: str,
        subject: str,
        primary_filename: str,
        detected_language: str,
        word_count: int,
        file_sha256: str,
        norm_text_sha256: str,
        shingles: list[str],
        anchors: dict[str, list[str]],
        unedited_dir: Path,
        saved_photos: list[tuple[str, str]],  # [(sha256, saved_filename), ...]
    ) -> None:
        """Insert a validated, unique PR bundle queued in `workspace/unedited/`."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pr_records (
                    ticket_id, day_date, seq_num, status, sender, subject,
                    primary_filename, detected_language, word_count,
                    file_sha256, norm_text_sha256, shingles_json, anchors_json,
                    unedited_dir, queued_at
                ) VALUES (?, ?, ?, 'READY_FOR_BATCH', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ticket_id,
                    day_date,
                    seq_num,
                    sender,
                    subject,
                    primary_filename,
                    detected_language,
                    word_count,
                    file_sha256,
                    norm_text_sha256,
                    json.dumps(shingles),
                    json.dumps(anchors, ensure_ascii=False),
                    str(unedited_dir),
                    now_iso(),
                ),
            )
            for img_sha, fname in saved_photos:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pr_images (ticket_id, image_sha256, saved_filename)
                    VALUES (?, ?, ?);
                    """,
                    (ticket_id, img_sha, fname),
                )

    def rescue_photos_into_existing_pr(
        self,
        *,
        target_ticket_id: str,
        candidate_photo_paths: list[Path],
    ) -> list[Path]:
        """
        When `C.pdf` is skipped as a duplicate of `A.docx`, check if `C.pdf`'s email
        carried any high-resolution press photos that `A.docx` did NOT have.
        Copies only genuinely new photos (by SHA-256) into `A`'s unedited or output folder!
        """
        if not candidate_photo_paths:
            return []

        with self._connect() as conn:
            pr_row = conn.execute(
                "SELECT status, unedited_dir, output_dir FROM pr_records WHERE ticket_id = ?;",
                (target_ticket_id,),
            ).fetchone()
            if not pr_row:
                return []

            existing_hashes = {
                r["image_sha256"]
                for r in conn.execute(
                    "SELECT image_sha256 FROM pr_images WHERE ticket_id = ?;",
                    (target_ticket_id,),
                ).fetchall()
            }

            dest_folder: Path | None = None
            if pr_row["status"] == "READY_FOR_BATCH" and pr_row["unedited_dir"]:
                u_dir = Path(pr_row["unedited_dir"])
                if u_dir.is_dir():
                    dest_folder = u_dir / "photos"
            elif pr_row["status"] == "PACKAGED" and pr_row["output_dir"]:
                o_dir = Path(pr_row["output_dir"])
                if o_dir.is_dir():
                    dest_folder = o_dir

            if dest_folder is None:
                return []

            dest_folder.mkdir(parents=True, exist_ok=True)
            rescued: list[Path] = []

            for src_photo in candidate_photo_paths:
                if not src_photo.is_file():
                    continue
                img_sha = sha256_bytes(src_photo.read_bytes())
                if img_sha in existing_hashes:
                    continue

                dest_path = unique_file_path(dest_folder, f"rescued_{src_photo.name}")
                shutil.copy2(str(src_photo), str(dest_path))
                existing_hashes.add(img_sha)
                rescued.append(dest_path)

                conn.execute(
                    """
                    INSERT OR IGNORE INTO pr_images (ticket_id, image_sha256, saved_filename)
                    VALUES (?, ?, ?);
                    """,
                    (target_ticket_id, img_sha, dest_path.name),
                )

        if rescued:
            log_event(
                "PHOTO_RESCUED",
                f"Rescued {len(rescued)} new photo(s) into {target_ticket_id} ({dest_folder})",
                also_print=True,
            )
        return rescued

    def add_caution_note_to_pr(
        self,
        *,
        target_ticket_id: str,
        caution_entry: dict[str, str],
    ) -> tuple[list[dict[str, str]], sqlite3.Row | None]:
        """
        Append a `B.docx` same-event caution record onto primary PR `A` (`target_ticket_id`).
        Returns `(updated_caution_list, pr_row)` so the caller can also retroactively
        update `A`'s `.docx` on disk if `A` was already packaged!
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pr_records WHERE ticket_id = ?;",
                (target_ticket_id,),
            ).fetchone()
            if not row:
                return [], None

            notes: list[dict[str, str]] = json.loads(row["caution_notes_json"] or "[]")
            notes.append(caution_entry)
            conn.execute(
                "UPDATE pr_records SET caution_notes_json = ? WHERE ticket_id = ?;",
                (json.dumps(notes, ensure_ascii=False), target_ticket_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM pr_records WHERE ticket_id = ?;",
                (target_ticket_id,),
            ).fetchone()
            return notes, updated_row

    # ---------------- Batch Queue & Status Operations ----------------
    def get_ready_prs(self) -> list[dict[str, Any]]:
        """Return all PRs currently waiting in `READY_FOR_BATCH`, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pr_records
                WHERE status = 'READY_FOR_BATCH'
                ORDER BY queued_at ASC, seq_num ASC;
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_packaged(
        self,
        *,
        ticket_id: str,
        output_dir: Path,
        output_docx_path: Path,
    ) -> None:
        """Mark a PR as `PACKAGED` once its `.docx`, `_clean.txt`, and photos are verified on disk."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pr_records
                SET status = 'PACKAGED',
                    unedited_dir = NULL,
                    output_dir = ?,
                    output_docx_path = ?,
                    packaged_at = ?
                WHERE ticket_id = ?;
                """,
                (str(output_dir), str(output_docx_path), now_iso(), ticket_id),
            )

    def mark_needs_check_from_retry(self, ticket_id: str) -> None:
        """Move a repeatedly failing PR out of `READY_FOR_BATCH` into `NEEDS_CHECK`."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pr_records
                SET status = 'NEEDS_CHECK', unedited_dir = NULL
                WHERE ticket_id = ?;
                """,
                (ticket_id,),
            )

    def increment_retry(self, ticket_id: str) -> int:
        """Increment `retry_count` on a PR whose LLM output block failed validation."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE pr_records SET retry_count = retry_count + 1 WHERE ticket_id = ?;",
                (ticket_id,),
            )
            row = conn.execute(
                "SELECT retry_count FROM pr_records WHERE ticket_id = ?;",
                (ticket_id,),
            ).fetchone()
            return int(row["retry_count"]) if row else 1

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
    ) -> None:
        """Log Free-Tier API request & token accounting for `--status` visibility."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO llm_batches (
                    batch_id, provider, model, pr_count, input_words,
                    est_input_tok, est_output_tok, http_status, duration_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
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
                    now_iso(),
                ),
            )

    def get_status_summary(self) -> dict[str, Any]:
        """Return queue counts and today's operational metrics for `--status`."""
        day = today_str()
        with self._connect() as conn:
            ready_rows = conn.execute(
                "SELECT queued_at, word_count FROM pr_records WHERE status = 'READY_FOR_BATCH' ORDER BY queued_at ASC;"
            ).fetchall()
            packaged_today = conn.execute(
                "SELECT COUNT(*) AS c FROM pr_records WHERE status = 'PACKAGED' AND packaged_at LIKE ?;",
                (f"{day}%",),
            ).fetchone()["c"]
            packaged_total = conn.execute(
                "SELECT COUNT(*) AS c FROM pr_records WHERE status = 'PACKAGED';"
            ).fetchone()["c"]
            dup_today = conn.execute(
                "SELECT COUNT(*) AS c FROM seen_emails WHERE disposition = 'SKIPPED_DUP' AND created_at LIKE ?;",
                (f"{day}%",),
            ).fetchone()["c"]
            needs_check_today = conn.execute(
                "SELECT COUNT(*) AS c FROM seen_emails WHERE disposition IN ('NEEDS_CHECK', 'SAME_EVENT_CHECK') AND created_at LIKE ?;",
                (f"{day}%",),
            ).fetchone()["c"]
            api_today = conn.execute(
                """
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(est_input_tok), 0) AS in_tok,
                       COALESCE(SUM(est_output_tok), 0) AS out_tok
                FROM llm_batches
                WHERE http_status = 200 AND created_at LIKE ?;
                """,
                (f"{day}%",),
            ).fetchone()

        oldest_wait_min = 0.0
        if ready_rows:
            oldest_dt = datetime.datetime.fromisoformat(ready_rows[0]["queued_at"])
            oldest_wait_min = max(
                0.0, (datetime.datetime.now() - oldest_dt).total_seconds() / 60.0
            )

        return {
            "date": day,
            "waiting_in_unedited": len(ready_rows),
            "waiting_words": sum(int(r["word_count"]) for r in ready_rows),
            "oldest_wait_minutes": round(oldest_wait_min, 1),
            "packaged_today": int(packaged_today),
            "packaged_total": int(packaged_total),
            "duplicates_skipped_today": int(dup_today),
            "needs_check_today": int(needs_check_today),
            "api_calls_today": int(api_today["calls"]),
            "est_input_tokens_today": int(api_today["in_tok"]),
            "est_output_tokens_today": int(api_today["out_tok"]),
        }
