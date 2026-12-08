"""
pipeline/converter_extractor.py — Multi-Format Converter, Health Screener & English Picker
==========================================================================================
Runs 100% locally (`0` LLM tokens, `0` API calls):
1. Converts legacy `.doc`, `.rtf`, and `.odt` files to `.docx` via headless LibreOffice.
2. Extracts clean text + pipe-formatted tables from `.docx`, `.pdf`, and `.txt` while
   ignoring binary images, logos, watermarks, and signatures.
3. Strips `Fwd:` metadata headers, email confidentiality footers, and repeated PDF
   page headers/footers to save ~15%-25% of input tokens.
4. Screens out scanned image-only PDFs (`< 15` words), legacy non-UTF-8 Bijoy fonts,
   broken PDF glyph maps, and oversized `> 15,000`-word booklets.
5. Enforces **English-First Priority** across multi-file emails so an email containing
   `English.docx` + `Bangla.docx` + `Release.pdf` is edited ONLY ONCE using `English.docx`.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import docx
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from .utils import log_event, sha256_bytes

# Legacy ANSI / broken glyph characters commonly emitted by non-Unicode Bijoy fonts
LEGACY_GARBLED_CHARS = set("†‡ˆ‰Š‹ŒŽ™š›œžŸ¡¢¤¥¦§¨©ª«¬®¯°±²³´µ¶·¸¹º»¼½¾¿„˜ƒ")
BIJOY_FONT_KEYWORDS = ("sutonny", "bijoy", "boishakhi", "tonny", "bangsee", "sulekha", "proshika")

LEGACY_CONVERT_EXTENSIONS = {".doc", ".rtf", ".odt"}
MIN_WORDS_VALID_PR = 15

# Boilerplate patterns stripped before sending text to the LLM
FORWARDED_HEADER_RE = re.compile(
    r"-{3,}\s*(?:Forwarded message|Original Message)\s*-{3,}\s*\n"
    r"(?:(?:From|Date|Sent|Subject|To|Cc)\s*:[^\n]*\n)+",
    re.IGNORECASE,
)
CONFIDENTIALITY_FOOTER_RE = re.compile(
    r"\n\s*(?:DISCLAIMER|CONFIDENTIALITY NOTICE)\s*:?\s*"
    r"This (?:e-?mail|message|communication)[\s\S]{40,1200}$",
    re.IGNORECASE,
)


@dataclass
class CandidateDocument:
    """Represents one extracted & validated document candidate inside an email."""

    original_path: Path
    original_name: str
    ext: str
    file_sha256: str
    extracted_text: str
    language: str          # 'en' | 'bn'
    word_count: int
    was_converted: bool = False


@dataclass
class SelectionOutcome:
    """Result of inspecting all document attachments (and fallback email body) of one email."""

    selected: CandidateDocument | None
    rejected_reasons: list[tuple[str, str]]  # [(filename, failure_reason), ...]


# ---------------------------------------------------------------------------
# 1. HTML-TO-PLAIN STRIPPER (FOR HTML-ONLY EMAIL BODIES)
# ---------------------------------------------------------------------------
class _HTMLTextExtractor(HTMLParser):
    """Lightweight stdlib HTML-to-text converter for emails without `text/plain` parts."""

    BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "blockquote"}
    SKIP_TAGS = {"style", "script", "head", "title"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._row_cells = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0:
            if t in ("tr", "table"):
                self._row_cells = 0
            if t in self.BLOCK_TAGS:
                self._chunks.append("\n")
            elif t in ("td", "th"):
                if self._row_cells > 0:
                    self._chunks.append(" | ")
                self._row_cells += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0:
            if t in ("tr", "table"):
                self._row_cells = 0
            if t in self.BLOCK_TAGS:
                self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        return "".join(self._chunks)


def html_to_plain_text(html_str: str) -> str:
    """Convert HTML email markup into clean plain text using Python's stdlib."""
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html_str)
        parser.close()
        return clean_whitespace(parser.get_text())
    except Exception:
        fallback = re.sub(r"<[^>]+>", " ", html_str)
        return clean_whitespace(fallback)


# ---------------------------------------------------------------------------
# 2. LIBREOFFICE DISCOVERY & LEGACY `.doc`/`.rtf`/`.odt` CONVERTER
# ---------------------------------------------------------------------------
def find_libreoffice(custom_path: str = "") -> str | None:
    """Locate headless LibreOffice (`soffice`) across Linux, macOS, and Windows."""
    if custom_path and Path(custom_path).is_file():
        return str(Path(custom_path))

    for binary in ("soffice", "libreoffice"):
        found = shutil.which(binary)
        if found:
            return found

    # Standard OS install locations when LibreOffice isn't added to system PATH
    candidates = [
        Path("/usr/bin/soffice"),
        Path("/usr/local/bin/soffice"),
        Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"),
        Path("C:/Program Files/LibreOffice/program/soffice.exe"),
        Path("C:/Program Files (x86)/LibreOffice/program/soffice.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def convert_legacy_to_docx(src_path: Path, custom_soffice: str = "") -> Path:
    """
    Convert `.doc`, `.rtf`, or `.odt` into a temporary `.docx` file in the same
    staging directory using headless LibreOffice. Raises `RuntimeError` on failure.
    """
    soffice = find_libreoffice(custom_soffice)
    if not soffice:
        raise RuntimeError(
            f"LibreOffice (`soffice`) not found to convert legacy {src_path.suffix} file"
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        # Isolate LibreOffice profile and output directories so internal profile files never mix with --outdir
        profile_dir = Path(tmp_dir) / "profile"
        out_dir = Path(tmp_dir) / "out"
        profile_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        profile_uri = profile_dir.as_uri()
        cmd = [
            soffice,
            f"-env:UserInstallation={profile_uri}",
            "--headless",
            "--convert-to",
            "docx",
            "--outdir",
            str(out_dir),
            str(src_path),
        ]
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
                **kwargs,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"LibreOffice timed out after 120s converting {src_path.name}"
            ) from exc

        produced = out_dir / f"{src_path.stem}.docx"
        if res.returncode != 0 or not produced.is_file() or produced.stat().st_size == 0:
            err_tail = (res.stderr or res.stdout or "").strip()[-300:]
            detail = f"; stderr={err_tail!r}" if err_tail else ""
            raise RuntimeError(
                f"LibreOffice failed converting {src_path.name} to .docx (exit {res.returncode}{detail})"
            )

        dest_docx = src_path.parent / f".converted_{src_path.stem}.docx"
        dest_docx.write_bytes(produced.read_bytes())
        return dest_docx


# ---------------------------------------------------------------------------
# 3. DOCX, PDF & TXT TEXT EXTRACTORS + TOKEN PRE-TRIMMING
# ---------------------------------------------------------------------------
def clean_whitespace(text: str) -> str:
    """Normalize line endings and horizontal whitespace while keeping paragraph breaks."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    collapsed = "\n".join(lines)
    collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
    return collapsed.strip()


def trim_boilerplate(text: str) -> str:
    """
    0-token pre-trimmer: removes `Fwd:` header chains, trailing legal disclaimers,
    and standalone `Page X of Y` lines before LLM batching.
    """
    cleaned = FORWARDED_HEADER_RE.sub("", text)
    cleaned = CONFIDENTIALITY_FOOTER_RE.sub("", cleaned)
    cleaned = re.sub(r"(?m)^\s*page\s+\d+\s*(?:of\s+\d+)?\s*$", "", cleaned, flags=re.IGNORECASE)
    return clean_whitespace(cleaned)


def _format_docx_table(table: Table) -> str:
    """Convert a Word table into compact pipe-delimited rows, skipping merged cell duplicates."""
    rows_out: list[str] = []
    for row in table.rows:
        cells_text: list[str] = []
        seen_tc_ids: set[int] = set()
        for cell in row.cells:
            tc_id = id(cell._tc)
            if tc_id in seen_tc_ids:
                continue
            seen_tc_ids.add(tc_id)
            val = " ".join(cell.text.split())
            if val:
                cells_text.append(val)
        if cells_text:
            rows_out.append(" | ".join(cells_text))
    if not rows_out:
        return ""
    return "[Table]\n" + "\n".join(rows_out) + "\n[/Table]"


def extract_docx_text(file_path: Path) -> str:
    """
    Extract top letterhead headers, headings, body paragraphs, and tables from `.docx`.
    Completely ignores embedded images, shapes, logos, and signature bitmaps.
    """
    document = docx.Document(str(file_path))
    parts: list[str] = []

    # 1. Capture unique Page-1 header lines (often holds sender organisation & release date)
    header_lines: list[str] = []
    seen_headers: set[str] = set()
    for section in document.sections:
        candidate_headers = [section.header]
        if section.different_first_page_header_footer:
            candidate_headers.insert(0, section.first_page_header)
        for hdr in candidate_headers:
            if hdr is None:
                continue
            for para in hdr.paragraphs:
                line = " ".join(para.text.split())
                if line and line not in seen_headers:
                    seen_headers.add(line)
                    header_lines.append(line)
            for tbl in hdr.tables:
                tbl_str = _format_docx_table(tbl)
                if tbl_str and tbl_str not in seen_headers:
                    seen_headers.add(tbl_str)
                    header_lines.append(tbl_str)

    if header_lines:
        parts.append("[Letterhead / Header]\n" + "\n".join(header_lines))

    # 2. Extract body paragraphs and tables in exact reading order
    if hasattr(document, "iter_inner_content"):
        for item in document.iter_inner_content():
            if isinstance(item, Paragraph):
                line = item.text.strip()
                if line:
                    parts.append(line)
            elif isinstance(item, Table):
                tbl_str = _format_docx_table(item)
                if tbl_str:
                    parts.append(tbl_str)
    else:
        for para in document.paragraphs:
            if para.text.strip():
                parts.append(para.text.strip())
        for tbl in document.tables:
            tbl_str = _format_docx_table(tbl)
            if tbl_str:
                parts.append(tbl_str)

    return trim_boilerplate("\n\n".join(parts))


def extract_pdf_text(file_path: Path) -> str:
    """
    Extract selectable text in PyMuPDF reading-order blocks (`sort=False`) from `.pdf`
    so multi-column layouts are not scrambled, while deduplicating corporate letterhead
    headers/footers repeated across pages 2..N.
    """
    with pymupdf.open(str(file_path)) as pdf_doc:
        if pdf_doc.needs_pass:
            raise ValueError("Password-protected PDF")

        raw_pages: list[list[str]] = []
        for page in pdf_doc:
            page_str = page.get_text("text", sort=False)
            if page_str and page_str.strip():
                lines = [ln.strip() for ln in page_str.splitlines() if ln.strip()]
                if lines:
                    raw_pages.append(lines)

    if not raw_pages:
        return ""

    # Deduplicate identical top/bottom letterhead lines repeated across multi-page PDFs
    if len(raw_pages) >= 2:
        first_top = raw_pages[0][0]
        first_bottom = raw_pages[0][-1]
        for p_idx in range(1, len(raw_pages)):
            if raw_pages[p_idx] and raw_pages[p_idx][0] == first_top:
                raw_pages[p_idx] = raw_pages[p_idx][1:]
            if raw_pages[p_idx] and raw_pages[p_idx][-1] == first_bottom:
                raw_pages[p_idx] = raw_pages[p_idx][:-1]

    joined = "\n\n".join("\n".join(p) for p in raw_pages if p)
    return trim_boilerplate(joined)


def extract_txt_file(file_path: Path) -> str:
    """Read `.txt` file safely across UTF-16 (BOM), UTF-8/BOM, and Windows cp1252."""
    raw = file_path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return trim_boilerplate(raw.decode("utf-16"))
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return trim_boilerplate(raw.decode(enc))
        except UnicodeDecodeError:
            continue
    return trim_boilerplate(raw.decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# 4. HEALTH VALIDATION, LANGUAGE DETECTION & ENGLISH-FIRST RANKING
# ---------------------------------------------------------------------------
def count_words(text: str) -> int:
    """Count space-delimited words (works identically for English and UTF-8 Bengali)."""
    return len(text.split())


def _is_bijoy_font_name(name: str | None) -> bool:
    if not name:
        return False
    lower = name.lower()
    return any(kw in lower for kw in BIJOY_FONT_KEYWORDS)


def _has_unicode_bengali(text: str, min_chars: int = 10) -> bool:
    return sum(1 for ch in text if "\u0980" <= ch <= "\u09FF") >= min_chars


def _extract_rfonts_names(rpr: Any) -> list[str]:
    if rpr is None:
        return []
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        return []
    names: list[str] = []
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        val = rfonts.get(qn(attr))
        if val:
            names.append(val)
    return names


def _style_chain_fonts(style: Any) -> list[str]:
    seen: set[int] = set()
    cur = style
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        names: list[str] = []
        if getattr(cur, "font", None) and cur.font.name:
            names.append(cur.font.name)
        names.extend(_extract_rfonts_names(cur._element.find(qn("w:rPr"))))
        if names:
            return names
        cur = getattr(cur, "base_style", None)
    return []


def _doc_default_fonts(document: docx.document.Document) -> list[str]:
    styles_el = document.styles._element
    doc_defaults = styles_el.find(qn("w:docDefaults"))
    if doc_defaults is None:
        return []
    rpr_def = doc_defaults.find(qn("w:rPrDefault"))
    if rpr_def is None:
        return []
    return _extract_rfonts_names(rpr_def.find(qn("w:rPr")))


def _detect_legacy_bijoy_font_docx(file_path: Path) -> str | None:
    """Return a legacy Bijoy font name if used on non-empty runs in a `.docx` file."""
    document = docx.Document(str(file_path))
    default_fonts = _doc_default_fonts(document)

    def _iter_paras() -> list[Paragraph]:
        all_p = list(document.paragraphs)
        for tbl in document.tables:
            for row in tbl.rows:
                seen_cells: set[int] = set()
                for cell in row.cells:
                    if id(cell._tc) in seen_cells:
                        continue
                    seen_cells.add(id(cell._tc))
                    all_p.extend(cell.paragraphs)
        return all_p

    for para in _iter_paras():
        style_fonts: list[str] | None = None
        for run in para.runs:
            if not run.text or not run.text.strip():
                continue
            run_fonts: list[str] = []
            if run.font.name:
                run_fonts.append(run.font.name)
            run_fonts.extend(_extract_rfonts_names(run._element.find(qn("w:rPr"))))

            if not run_fonts:
                if style_fonts is None:
                    style_fonts = _style_chain_fonts(para.style) or default_fonts
                resolved = style_fonts
            else:
                resolved = run_fonts

            for fname in resolved:
                if _is_bijoy_font_name(fname):
                    return fname
    return None


def _detect_legacy_bijoy_font_pdf(file_path: Path) -> str | None:
    """Return a legacy Bijoy font name if embedded/referenced in a `.pdf` page."""
    with pymupdf.open(str(file_path)) as pdf_doc:
        if pdf_doc.needs_pass:
            return None
        for page in pdf_doc:
            for font_info in page.get_fonts(full=True):
                font_name = str(font_info[3]) if len(font_info) > 3 and font_info[3] else ""
                if _is_bijoy_font_name(font_name):
                    return font_name
    return None


def check_text_health(text: str, max_words: int = 15000) -> tuple[bool, str]:
    """
    Validate extracted text against newsroom failure modes:
    - Scanned image-only PDF / blank document (`< 15` words)
    - Oversized annual report booklet (`> max_words`)
    - Broken PDF font glyph maps (Unicode replacement / Private Use Area chars)
    - Legacy non-UTF-8 Bengali fonts (Bijoy / SutonnyMJ ANSI glyph noise)
    """
    words = count_words(text)
    if words < MIN_WORDS_VALID_PR:
        return (
            False,
            f"Too little selectable text ({words} words; likely scanned image PDF or empty file)",
        )
    if words > max_words:
        return (
            False,
            f"Exceeds {max_words:,}-word single-PR cap ({words:,} words)",
        )

    non_space = [ch for ch in text if not ch.isspace()]
    if not non_space:
        return False, "No readable characters extracted"

    total = len(non_space)
    pua_or_replacement = sum(
        1 for ch in non_space if ch == "\ufffd" or ("\ue000" <= ch <= "\uf8ff")
    )
    legacy_noise = sum(
        1 for ch in non_space if ch in LEGACY_GARBLED_CHARS or ("\u00c0" <= ch <= "\u00ff")
    )

    if pua_or_replacement / total > 0.03:
        return (
            False,
            "Broken PDF font glyph map (unmapped Unicode / replacement characters detected)",
        )
    if (pua_or_replacement + legacy_noise) / total > 0.08:
        return (
            False,
            "Legacy non-UTF-8 font encoding detected (likely Bijoy ANSI; requires human check)",
        )

    return True, "OK"


def detect_language(text: str) -> str:
    """
    Classify clean extracted text as English (`'en'`) or UTF-8 Bengali (`'bn'`)
    by counting Latin letters vs Bengali Unicode block characters (`U+0980..U+09FF`).
    """
    latin_chars = sum(1 for ch in text if ("A" <= ch <= "Z") or ("a" <= ch <= "z"))
    bangla_chars = sum(1 for ch in text if "\u0980" <= ch <= "\u09FF")
    total_alpha = latin_chars + bangla_chars
    if total_alpha == 0:
        return "en"
    return "en" if (latin_chars / total_alpha) >= 0.55 else "bn"


def extract_and_select_primary(
    doc_paths: list[Path],
    *,
    prioritise_english: bool = True,
    max_words_single_pr: int = 15000,
    libreoffice_custom_path: str = "",
) -> SelectionOutcome:
    """
    Extract text from all candidate document attachments in one email and pick
    ONLY ONE primary source to send to the LLM:
      1. English `.docx` / `.txt`
      2. English converted `.doc` / `.rtf` / `.odt`
      3. English `.pdf`
      4. UTF-8 Bengali `.docx` / `.txt`
      5. UTF-8 Bengali converted `.doc` / `.rtf` / `.odt`
      6. UTF-8 Bengali `.pdf`

    If ALL files in the email fail validation (e.g. Bijoy-only or scanned PDF),
    returns `SelectionOutcome(selected=None, rejected_reasons=[...])` so the whole
    email + its photos can be moved safely into `workspace/needs_check/`.
    """
    valid_candidates: list[CandidateDocument] = []
    rejected_reasons: list[tuple[str, str]] = []

    for doc_path in doc_paths:
        ext = doc_path.suffix.lower()
        temp_converted: Path | None = None
        was_converted = False
        bijoy_font: str | None = None

        try:
            raw_sha = sha256_bytes(doc_path.read_bytes())

            if ext in LEGACY_CONVERT_EXTENSIONS:
                temp_converted = convert_legacy_to_docx(doc_path, libreoffice_custom_path)
                extracted = extract_docx_text(temp_converted)
                bijoy_font = _detect_legacy_bijoy_font_docx(temp_converted)
                was_converted = True
            elif ext == ".docx":
                extracted = extract_docx_text(doc_path)
                bijoy_font = _detect_legacy_bijoy_font_docx(doc_path)
            elif ext == ".pdf":
                extracted = extract_pdf_text(doc_path)
                bijoy_font = _detect_legacy_bijoy_font_pdf(doc_path)
            elif ext == ".txt":
                extracted = extract_txt_file(doc_path)
            else:
                rejected_reasons.append((doc_path.name, f"Unsupported extension {ext}"))
                continue
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            rejected_reasons.append((doc_path.name, reason))
            log_event("EXTRACT_FAIL", f"{doc_path.name} -> {reason}")
            continue
        finally:
            if temp_converted and temp_converted.exists():
                temp_converted.unlink(missing_ok=True)

        if bijoy_font and not _has_unicode_bengali(extracted):
            rejected_reasons.append(
                (
                    doc_path.name,
                    f"Legacy non-UTF-8 Bijoy font detected ({bijoy_font}; requires human check)",
                )
            )
            continue

        healthy, reason = check_text_health(extracted, max_words=max_words_single_pr)
        if not healthy:
            rejected_reasons.append((doc_path.name, reason))
            continue

        lang = detect_language(extracted)
        valid_candidates.append(
            CandidateDocument(
                original_path=doc_path,
                original_name=doc_path.name,
                ext=ext,
                file_sha256=raw_sha,
                extracted_text=extracted,
                language=lang,
                word_count=count_words(extracted),
                was_converted=was_converted,
            )
        )

    if not valid_candidates:
        return SelectionOutcome(selected=None, rejected_reasons=rejected_reasons)

    def _rank_key(cand: CandidateDocument) -> tuple[int, int, int]:
        # 1. Language priority (0 = English first when `prioritise_english` is True)
        if prioritise_english:
            lang_rank = 0 if cand.language == "en" else 1
        else:
            lang_rank = 0

        # 2. Structural fidelity priority (.docx/.txt preserve tables/paragraphs cleaner than PDF)
        if cand.ext in {".docx", ".txt"} and not cand.was_converted:
            ext_rank = 0
        elif cand.was_converted:
            ext_rank = 1
        else:
            ext_rank = 2

        # 3. Tie-breaker: prefer fuller text if two English .docx files exist
        return (lang_rank, ext_rank, -cand.word_count)

    valid_candidates.sort(key=_rank_key)
    return SelectionOutcome(selected=valid_candidates[0], rejected_reasons=rejected_reasons)
