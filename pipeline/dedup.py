"""
pipeline/dedup.py — Pure 0-Token Fingerprinting & 4-Gate Deduplication Math
===========================================================================
Zero database or filesystem coupling:
- `normalize_for_shingles` & aligned bottom-k `compute_shingles` / `shingle_containment`
  for Gate 4A cross-format duplicate detection (`A.docx` vs `C.pdf`).
- `extract_event_anchors` & `compute_anchor_overlap` (English + Bengali entities,
  canonical day-month dates, and Bengali->ASCII normalized numbers) for Gate 4B
  same-event different-angle detection (`A.docx` vs `B.docx`).
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import hashlib
import re
import unicodedata

# Translation table converting Bengali numerals (০-৯) to ASCII numerals (0-9)
BANGLA_DIGIT_MAP = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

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

STANDALONE_ENTITY_STOPWORDS = {"Bangladesh", "Dhaka"}

BANGLA_LEADING_STOPWORDS = {
    unicodedata.normalize("NFC", w)
    for w in {
        "এবং", "ও", "তারিখে", "থেকে", "জন্য", "এর",
        "অনুষ্ঠানে", "প্রধান", "বিশেষ", "মধ্যে", "একটি", "এই", "গত", "আজ",
    }
}

BANGLA_ENTITY_SUFFIX_RE = re.compile(
    unicodedata.normalize(
        "NFC",
        r"((?:[\u0980-\u09FF]{2,}\s+){1,3}"
        r"(?:ব্যাংক|লিমিটেড|মন্ত্রণালয়|বিভাগ|কমিশন|কর্পোরেশন|বিশ্ববিদ্যালয়|ফাউন্ডেশন|অ্যাসোসিয়েশন|গ্রুপ|কোম্পানি))",
    )
)

ENGLISH_PROPER_SPAN_RE = re.compile(r"\b([A-Z][a-zA-Z&'.]{1,}(?:\s+[A-Z][a-zA-Z&'.]{1,}){0,4})\b")
ACRONYM_RE = re.compile(r"\b([A-Z]{3,8}|MoU|SME|CSR|CEO|AGM|IPO)\b")
NUMBER_TOKEN_RE = re.compile(r"(?<![\d.])\d+(?:,\d+)*(?:\.\d+)?\b")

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

DEFAULT_MAX_SHINGLES = 500
MAX_UINT64_HEX = "ffffffffffffffff"


def normalize_for_shingles(text: str) -> list[str]:
    """Normalize text into clean word tokens for cross-format shingle matching."""
    cleaned = text.translate(BANGLA_DIGIT_MAP)
    cleaned = re.sub(r"https?://\S+|www\.\S+|\S+@\S+", " ", cleaned)
    cleaned = re.sub(r"\bpage\s+\d+\s+of\s+\d+\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.lower()
    cleaned = re.sub(r"[^\w\u0980-\u09FF\s]", " ", cleaned, flags=re.UNICODE)
    return [tok for tok in cleaned.split() if tok]


def compute_shingles(
    text: str, k: int = 4, max_shingles: int = DEFAULT_MAX_SHINGLES
) -> list[str]:
    """Compute deterministic 64-bit blake2b bottom-k shingle hashes."""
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

    return sorted(hashes)[:max_shingles]


def shingle_containment(
    shingles_a: list[str],
    shingles_b: list[str],
    *,
    max_shingles: int = DEFAULT_MAX_SHINGLES,
) -> float:
    """Return unbiased bottom-k containment overlap restricted to the common hash prefix."""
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
    """Extract language-resilient Hard Event Anchors (`entities`, `numbers`, `dates`)."""
    digit_norm = unicodedata.normalize("NFC", text).translate(BANGLA_DIGIT_MAP)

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

    dates: set[str] = set()
    date_spans: list[tuple[int, int]] = []
    lower_norm = digit_norm.lower()

    for m in re.finditer(
        r"(?<![\w\u0980-\u09FF])(\d{1,2})\s*(?:st|nd|rd|th)?\s+([a-z\u0980-\u09FF]{2,15})(?![\w\u0980-\u09FF])",
        lower_norm,
    ):
        day = int(m.group(1))
        mon_word = m.group(2)
        if 1 <= day <= 31 and mon_word in MONTH_MAP:
            dates.add(f"{day:02d}-{MONTH_MAP[mon_word]}")
            date_spans.append(m.span())

    for m in re.finditer(r"\b([a-z]{3,10})\s+(\d{1,2})(?:st|nd|rd|th)?\b", lower_norm):
        mon_word = m.group(1)
        day = int(m.group(2))
        if 1 <= day <= 31 and mon_word in MONTH_MAP:
            dates.add(f"{day:02d}-{MONTH_MAP[mon_word]}")
            date_spans.append(m.span())

    for m in re.finditer(r"\b(\d{1,2})[./-](\d{1,2})[./-]20\d{2}\b", lower_norm):
        d1, d2 = int(m.group(1)), int(m.group(2))
        if 1 <= d1 <= 31 and 1 <= d2 <= 12:
            dates.add(f"{d1:02d}-{d2:02d}")
            date_spans.append(m.span())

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


def compute_anchor_overlap(
    anchors_a: dict[str, list[str]], anchors_b: dict[str, list[str]]
) -> tuple[float, int]:
    """Compare two Hard Event Anchor sets and return `(weighted_score, shared_entities)`."""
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
        score = 0.85 * ent_ratio

    return round(score, 4), shared_entities


@dataclass
class DedupDecision:
    """Result returned by Gate 3 + Gate 4A + Gate 4B evaluation."""

    kind: str  # "UNIQUE" | "EXACT_OR_FORMAT_DUP" | "SAME_EVENT_DIFF_ANGLE"
    matched_ticket_id: str | None = None
    matched_seq_num: int | None = None
    matched_status: str | None = None
    score: float = 0.0
    reason: str = ""
