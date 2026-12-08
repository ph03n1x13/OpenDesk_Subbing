"""
pipeline/export_docx.py — Newsroom A4 `.docx` & Clean CMS `.txt` Builder (0 Tokens)
===================================================================================
Converts structured British English LLM output into two ready-to-use editorial files:
1. `<Headline_Slug>.docx` — Styled A4 Word document (`Times New Roman` 12pt body,
   16pt Bold headline, bold `DHAKA — ` dateline) featuring:
   - Optional **Pre-Heading `⚠️ CAUTION` Callout Box** right at the top of Page 1
     above the Headline when a related same-event PR (`B.docx`) was parked in `needs_check/`.
   - Styled `KEY STATISTICS` callout box.
   - Styled `TO CHECK / MISSING DATA & FLAGS` callout box with dual-script font
     assignment (`Times New Roman` for Latin + `Nirmala UI` for Bengali `[বাংলা]`).
2. `<Headline_Slug>_clean.txt` — Pure publishable Headline + Body paragraphs ONLY
   (no caution box, no statistics box, no flags) for 1-click CMS copy-pasting.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import docx
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor

from .utils import atomic_write_text

# ---------------------------------------------------------------------------
# 1. TYPOGRAPHY & PARSING CONSTANTS
# ---------------------------------------------------------------------------
LATIN_FONT = "Times New Roman"
BANGLA_FONT = "Nirmala UI"

# Matches contiguous spans of Bengali Unicode (`U+0980..U+09FF` + Danda + ZWJ/ZWNJ)
BANGLA_SPAN_RE = re.compile(r"([\u0980-\u09FF\u0964\u0965\u200c\u200d]+)")
INLINE_TOKEN_RE = re.compile(r"(\*\*[^*\n]+\*\*|\*(?!\s)[^*\n]+(?<!\s)\*|`[^`\n]+`)")
DATELINE_RE = re.compile(r"^([A-Z][A-Z\s'.]{1,30}?\s*(?:—|–|--)\s+)(.+)$", re.DOTALL)
STATS_BLOCK_RE = re.compile(r"<statistics>\s*(.*?)\s*</statistics>", re.IGNORECASE | re.DOTALL)
FLAGS_AFTER_RULE_RE = re.compile(
    r"\n\s*-{3,}\s*\n\s*(?:#{1,6}\s*|\*{1,2})?TO CHECK(?:\s*/\s*MISSING DATA[^\n]*|\b[^\n]*?):?\*{0,2}\s*\n(.*)$",
    re.IGNORECASE | re.DOTALL,
)
FLAGS_HEADER_ONLY_RE = re.compile(
    r"\n\s*(?:(?:#{1,6}\s*|\*{1,2})\s*TO CHECK(?:\s*/\s*MISSING DATA[^\n]*|\b[^\n]*?):?\*{0,2}|TO CHECK(?:\s*/\s*MISSING DATA[^\n]*|\s*:))\s*\n(.*)$",
    re.DOTALL,
)
BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+\.)\s+")
HEADING_MD_PREFIX_RE = re.compile(r"^\s*#{1,6}\s*")

# Editorial callout palette
COLOR_SUBHEAD = RGBColor(0x37, 0x41, 0x51)
COLOR_CAUTION_TITLE = RGBColor(0x99, 0x1B, 0x1B)  # Deep crimson alert header
COLOR_STATS_TITLE = RGBColor(0x1E, 0x3A, 0x5F)    # Newsroom navy
COLOR_FLAGS_TITLE = RGBColor(0x92, 0x40, 0x0E)    # Warm editorial amber
COLOR_BOX_TEXT = RGBColor(0x1F, 0x29, 0x37)

CAUTION_BOX_TITLE = (
    "CAUTION — RELATED SAME-EVENT PR IN NEEDS_CHECK (REVIEW BEFORE PUBLISHING)"
)


@dataclass
class EditedStory:
    """Structured representation of an AI-edited news story."""

    headline: str
    subhead: str | None
    paragraphs: list[str]
    statistics: list[str]
    flags: list[str]


# ---------------------------------------------------------------------------
# 2. PARSING EDITED STORY TEXT
# ---------------------------------------------------------------------------
def _parse_bullet_lines(raw_block: str) -> list[str]:
    """Parse bulleted lines inside `<statistics>` or `TO CHECK`, joining wrapped lines."""
    items: list[str] = []
    any_bullet_seen = False

    for raw_line in raw_block.split("\n"):
        line = raw_line.strip()
        if not line or re.fullmatch(r"-{3,}", line):
            continue
        if BULLET_PREFIX_RE.match(line):
            any_bullet_seen = True
            cleaned = BULLET_PREFIX_RE.sub("", line, count=1).strip()
            if cleaned:
                items.append(cleaned)
        elif any_bullet_seen and items:
            items[-1] = f"{items[-1]} {line}"
        else:
            items.append(line)
    return items


def strip_inline_markdown(text: str) -> str:
    """Remove leading markdown heading prefixes and inline `**bold**`, `*italic*`, `` `code` `` markers."""
    cleaned = HEADING_MD_PREFIX_RE.sub("", text).strip()
    while True:
        parts: list[str] = []
        for token in INLINE_TOKEN_RE.split(cleaned):
            if not token:
                continue
            if token.startswith("**") and token.endswith("**") and len(token) > 4:
                parts.append(token[2:-2])
            elif token.startswith("*") and token.endswith("*") and len(token) > 2:
                parts.append(token[1:-1])
            elif token.startswith("`") and token.endswith("`") and len(token) > 2:
                parts.append(token[1:-1])
            else:
                parts.append(token)
        next_cleaned = "".join(parts).strip()
        if next_cleaned == cleaned:
            return next_cleaned
        cleaned = next_cleaned


def parse_edited_txt(raw_text: str, fallback_title: str = "Untitled Story") -> EditedStory:
    """Split an edited story block into Headline, Subhead, Body, Statistics, and Flags."""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()

    # 1. Extract bottom `TO CHECK / MISSING DATA & FLAGS` section
    flags: list[str] = []
    padded = "\n" + text
    flags_match = FLAGS_AFTER_RULE_RE.search(padded) or FLAGS_HEADER_ONLY_RE.search(padded)
    if flags_match:
        flags = _parse_bullet_lines(flags_match.group(1))
        cut_idx = max(0, flags_match.start() - 1)
        text = text[:cut_idx].strip()

    # 2. Extract `<statistics>...</statistics>` block(s)
    statistics: list[str] = []
    for stat_match in STATS_BLOCK_RE.finditer(text):
        statistics.extend(_parse_bullet_lines(stat_match.group(1)))
    text = STATS_BLOCK_RE.sub("", text).strip()

    text = re.sub(r"(?:\n\s*-{3,}\s*)+\Z", "", text).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)

    # 3. Split Headline, optional Subhead, and Body Paragraphs
    blocks = [blk.strip() for blk in text.split("\n\n") if blk.strip()]
    if not blocks:
        return EditedStory(
            headline=fallback_title,
            subhead=None,
            paragraphs=[],
            statistics=statistics,
            flags=flags,
        )

    first_lines = [ln.strip() for ln in blocks[0].split("\n") if ln.strip()]
    headline = HEADING_MD_PREFIX_RE.sub("", first_lines[0]).strip() or fallback_title
    subhead: str | None = None
    paragraphs: list[str] = []

    if len(blocks) == 1:
        paragraphs = [HEADING_MD_PREFIX_RE.sub("", ln).strip() for ln in first_lines[1:]]
    else:
        if len(first_lines) > 1:
            candidate_sub = HEADING_MD_PREFIX_RE.sub("", first_lines[1]).strip()
            if (
                len(first_lines) == 2
                and not DATELINE_RE.match(first_lines[1])
                and len(candidate_sub) <= 140
                and not candidate_sub.endswith((".", "!", "?", '."', "”", ".'"))
            ):
                subhead = candidate_sub
            else:
                paragraphs.extend(HEADING_MD_PREFIX_RE.sub("", ln).strip() for ln in first_lines[1:])

        for blk in blocks[1:]:
            for ln in blk.split("\n"):
                stripped = HEADING_MD_PREFIX_RE.sub("", ln.strip()).strip()
                if stripped and not re.fullmatch(r"-{3,}", stripped):
                    paragraphs.append(stripped)

    return EditedStory(
        headline=headline,
        subhead=subhead,
        paragraphs=paragraphs,
        statistics=statistics,
        flags=flags,
    )


def format_clean_cms_text(story: EditedStory) -> str:
    """
    Build pure publishable story text (`<Headline>_clean.txt`) containing ONLY
    Headline (+ optional Subhead) + Body paragraphs for direct CMS copy-paste.
    """
    header_lines = [strip_inline_markdown(story.headline)]
    if story.subhead:
        header_lines.append(strip_inline_markdown(story.subhead))
    parts = ["\n".join(header_lines)]
    parts.extend(strip_inline_markdown(p) for p in story.paragraphs)
    return "\n\n".join(parts).strip() + "\n"


# ---------------------------------------------------------------------------
# 3. OPENXML TYPOGRAPHY & CALLOUT BOX BUILDERS
# ---------------------------------------------------------------------------
def _set_run_font(
    run: docx.text.run.Run,
    font_name: str,
    size_pt: float,
    *,
    bold: bool = False,
    italic: bool = False,
    color_rgb: RGBColor | None = None,
) -> None:
    """Set font across all 4 OpenXML font slots so English + Bengali render cleanly."""
    run.font.name = font_name
    run.font.size = Pt(size_pt)
    run.bold = bold
    run.italic = italic
    if color_rgb is not None:
        run.font.color.rgb = color_rgb

    r_pr = run._r.get_or_add_rPr()
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        r_fonts = OxmlElement("w:rFonts")
        r_pr.insert(0, r_fonts)
    r_fonts.set(qn("w:ascii"), font_name)
    r_fonts.set(qn("w:hAnsi"), font_name)
    r_fonts.set(qn("w:eastAsia"), font_name)
    r_fonts.set(qn("w:cs"), font_name)


def _append_script_aware_runs(
    paragraph: docx.text.paragraph.Paragraph,
    text: str,
    size_pt: float,
    *,
    bold: bool = False,
    italic: bool = False,
    color_rgb: RGBColor | None = None,
) -> None:
    """Assign `Times New Roman` to Latin runs and `Nirmala UI` to Bengali Unicode runs."""
    if not text:
        return
    for idx, chunk in enumerate(BANGLA_SPAN_RE.split(text)):
        if not chunk:
            continue
        chosen_font = BANGLA_FONT if (idx % 2 == 1) else LATIN_FONT
        run = paragraph.add_run(chunk)
        _set_run_font(
            run,
            chosen_font,
            size_pt,
            bold=bold,
            italic=italic,
            color_rgb=color_rgb,
        )


def add_formatted_text(
    paragraph: docx.text.paragraph.Paragraph,
    text: str,
    size_pt: float,
    *,
    bold: bool = False,
    italic: bool = False,
    color_rgb: RGBColor | None = None,
) -> None:
    """Render text into `paragraph`, stripping inline `**bold**`, `*italic*`, and `` `code` `` markdown."""
    for token in INLINE_TOKEN_RE.split(text):
        if not token:
            continue
        if token.startswith("**") and token.endswith("**") and len(token) > 4:
            add_formatted_text(
                paragraph, token[2:-2], size_pt, bold=True, italic=italic, color_rgb=color_rgb
            )
        elif token.startswith("*") and token.endswith("*") and len(token) > 2:
            add_formatted_text(
                paragraph, token[1:-1], size_pt, bold=bold, italic=True, color_rgb=color_rgb
            )
        elif token.startswith("`") and token.endswith("`") and len(token) > 2:
            _append_script_aware_runs(
                paragraph, token[1:-1], size_pt, bold=bold, italic=italic, color_rgb=color_rgb
            )
        else:
            _append_script_aware_runs(
                paragraph, token, size_pt, bold=bold, italic=italic, color_rgb=color_rgb
            )


def _style_callout_cell(
    cell: docx.table._Cell,
    *,
    bg_hex: str,
    accent_hex: str,
    border_hex: str,
    width_mm: float = 159.2,
) -> None:
    """Apply background shading, thick left accent bar, thin outer border, and padding."""
    cell.width = Mm(width_mm)
    tc_pr = cell._tc.get_or_add_tcPr()

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), bg_hex)
    tc_pr.append(shd)

    tc_borders = OxmlElement("w:tcBorders")
    border_specs = {
        "left": ("single", "24", accent_hex),
        "top": ("single", "6", border_hex),
        "right": ("single", "6", border_hex),
        "bottom": ("single", "6", border_hex),
    }
    for edge, (val, sz, color) in border_specs.items():
        edge_el = OxmlElement(f"w:{edge}")
        edge_el.set(qn("w:val"), val)
        edge_el.set(qn("w:sz"), sz)
        edge_el.set(qn("w:space"), "0")
        edge_el.set(qn("w:color"), color)
        tc_borders.append(edge_el)
    tc_pr.append(tc_borders)

    tc_mar = OxmlElement("w:tcMar")
    for side, dxa in (("top", "130"), ("bottom", "130"), ("left", "180"), ("right", "160")):
        mar_el = OxmlElement(f"w:{side}")
        mar_el.set(qn("w:w"), dxa)
        mar_el.set(qn("w:type"), "dxa")
        tc_mar.append(mar_el)
    tc_pr.append(tc_mar)


def _format_caution_items(caution_notes: list[dict[str, str]]) -> list[str]:
    """Format same-event caution entries consistently for both initial and in-place `.docx` builds."""
    caution_items: list[str] = []
    for note in caution_notes:
        b_file = note.get("related_filename", "attachment")
        b_sender = note.get("sender", "unknown sender")
        b_folder = note.get("needs_check_rel_path", "workspace/needs_check/")
        caution_items.append(
            f"Related PR detected: '{b_file}' (from {b_sender}) covers this same event from a "
            f"different angle and was placed in '{b_folder}'. Review it for extra quotes, "
            f"figures, or angles before publishing."
        )
    return caution_items


def _add_editorial_box(
    doc: docx.document.Document,
    *,
    title: str,
    items: list[str],
    bg_hex: str,
    accent_hex: str,
    border_hex: str,
    title_color: RGBColor,
    add_top_spacer: bool = True,
    add_bottom_spacer: bool = False,
) -> tuple[docx.table.Table, docx.text.paragraph.Paragraph | None]:
    """Render a 1x1 styled editorial callout box inside `doc`."""
    if add_top_spacer:
        spacer = doc.add_paragraph()
        spacer.paragraph_format.space_before = Pt(4)
        spacer.paragraph_format.space_after = Pt(2)

    table = doc.add_table(rows=1, cols=1)
    table.alignment = WD_TABLE_ALIGNMENT.LEFT
    table.autofit = False

    cell = table.cell(0, 0)
    _style_callout_cell(
        cell,
        bg_hex=bg_hex,
        accent_hex=accent_hex,
        border_hex=border_hex,
    )

    hdr_para = cell.paragraphs[0]
    hdr_para.alignment = WD_ALIGN_PARAGRAPH.LEFT
    hdr_para.paragraph_format.space_before = Pt(0)
    hdr_para.paragraph_format.space_after = Pt(4)
    hdr_para.paragraph_format.line_spacing = 1.15
    hdr_para.paragraph_format.keep_with_next = True
    add_formatted_text(hdr_para, title, 10.5, bold=True, color_rgb=title_color)

    for idx, item in enumerate(items):
        p = cell.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        p.paragraph_format.left_indent = Mm(4.5)
        p.paragraph_format.first_line_indent = Mm(-4.5)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0 if idx == len(items) - 1 else 3)
        p.paragraph_format.line_spacing = 1.15

        add_formatted_text(p, "•  ", 10.5, bold=True, color_rgb=title_color)

        colon_pos = item.find(":")
        if 0 < colon_pos <= 48:
            label = item[: colon_pos + 1]
            rest = item[colon_pos + 1 :]
            add_formatted_text(p, label, 10.5, bold=True, color_rgb=COLOR_BOX_TEXT)
            add_formatted_text(p, rest, 10.5, bold=False, color_rgb=COLOR_BOX_TEXT)
        else:
            add_formatted_text(p, item, 10.5, bold=False, color_rgb=COLOR_BOX_TEXT)

    after_spacer: docx.text.paragraph.Paragraph | None = None
    if add_bottom_spacer:
        after_spacer = doc.add_paragraph()
        after_spacer.paragraph_format.space_before = Pt(2)
        after_spacer.paragraph_format.space_after = Pt(8)

    return table, after_spacer


def build_newsroom_docx(
    story: EditedStory,
    *,
    caution_notes: list[dict[str, str]] | None = None,
    clean: bool = False,
) -> docx.document.Document:
    """
    Build the complete A4 newsroom `.docx` document:
    - Top Pre-Heading `⚠️ CAUTION` banner (when `caution_notes` is present and `clean=False`)
    - 16pt Bold Headline + optional 13pt Italic Subhead
    - 12pt Times New Roman Body Paragraphs (bolding dateline e.g. `DHAKA — `)
    - Bottom `KEY STATISTICS` and `TO CHECK / MISSING DATA & FLAGS` callout boxes
    """
    doc = docx.Document()

    for section in doc.sections:
        section.page_width = Mm(210)
        section.page_height = Mm(297)
        section.top_margin = Mm(25.4)
        section.bottom_margin = Mm(25.4)
        section.left_margin = Mm(25.4)
        section.right_margin = Mm(25.4)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = LATIN_FONT
    normal_style.font.size = Pt(12)

    # 0. Pre-Heading Caution Box (when a related same-event PR `B.docx` was sent to `needs_check/`)
    if not clean and caution_notes:
        _add_editorial_box(
            doc,
            title=CAUTION_BOX_TITLE,
            items=_format_caution_items(caution_notes),
            bg_hex="FEF2F2",
            accent_hex="DC2626",
            border_hex="FCA5A5",
            title_color=COLOR_CAUTION_TITLE,
            add_top_spacer=False,
            add_bottom_spacer=True,
        )

    # 1. Headline (16pt Bold Times New Roman)
    h_para = doc.add_paragraph()
    h_para.alignment = WD_ALIGN_PARAGRAPH.LEFT
    h_para.paragraph_format.space_before = Pt(0)
    h_para.paragraph_format.space_after = Pt(3 if story.subhead else 10)
    h_para.paragraph_format.line_spacing = 1.15
    h_para.paragraph_format.keep_with_next = True
    add_formatted_text(h_para, story.headline, 16.0, bold=True)

    # 2. Optional Subhead (13pt Italic)
    if story.subhead:
        sub_para = doc.add_paragraph()
        sub_para.alignment = WD_ALIGN_PARAGRAPH.LEFT
        sub_para.paragraph_format.space_before = Pt(0)
        sub_para.paragraph_format.space_after = Pt(10)
        sub_para.paragraph_format.line_spacing = 1.15
        sub_para.paragraph_format.keep_with_next = True
        add_formatted_text(sub_para, story.subhead, 13.0, italic=True, color_rgb=COLOR_SUBHEAD)

    # 3. Story Body Paragraphs
    for idx, para_text in enumerate(story.paragraphs):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(8)
        p.paragraph_format.line_spacing = 1.25

        if idx == 0:
            dl_match = DATELINE_RE.match(para_text)
            if dl_match:
                add_formatted_text(p, dl_match.group(1), 12.0, bold=True)
                add_formatted_text(p, dl_match.group(2), 12.0, bold=False)
                continue

        add_formatted_text(p, para_text, 12.0, bold=False)

    # 4. Bottom Editorial Callout Boxes (`KEY STATISTICS` + `TO CHECK`)
    if not clean:
        if story.statistics:
            _add_editorial_box(
                doc,
                title="KEY STATISTICS",
                items=story.statistics,
                bg_hex="F8FAFC",
                accent_hex="1E3A5F",
                border_hex="CBD5E1",
                title_color=COLOR_STATS_TITLE,
            )

        if story.flags:
            _add_editorial_box(
                doc,
                title="TO CHECK / MISSING DATA & FLAGS",
                items=story.flags,
                bg_hex="FFFBEB",
                accent_hex="D97706",
                border_hex="FCD34D",
                title_color=COLOR_FLAGS_TITLE,
            )

    return doc


def _save_docx_atomically(doc: docx.document.Document, docx_path: Path) -> None:
    """Save `doc` via a `.part` sibling, verify it, and atomically replace `docx_path`."""
    docx_path.parent.mkdir(parents=True, exist_ok=True)
    part_docx = docx_path.with_name(f".{docx_path.name}.part")
    try:
        doc.save(str(part_docx))
        if not part_docx.is_file() or part_docx.stat().st_size == 0:
            raise OSError(f"Failed verifying saved Word document: {docx_path.name}")
        part_docx.replace(docx_path)
    finally:
        part_docx.unlink(missing_ok=True)


def upsert_caution_box_in_docx(
    docx_path: Path,
    caution_notes: list[dict[str, str]],
) -> None:
    """
    Prepend or replace the top-of-page crimson `CAUTION` callout box directly inside
    an existing `.docx` file, preserving all human sub-editor copy-edits.
    """
    if not caution_notes:
        return

    doc = docx.Document(str(docx_path))
    body = doc.element.body
    body_children = [el for el in body if not el.tag.endswith("}sectPr")]

    if (
        body_children
        and doc.tables
        and body_children[0] is doc.tables[0]._tbl
        and "CAUTION — RELATED SAME-EVENT PR" in doc.tables[0].cell(0, 0).text
    ):
        if (
            len(body_children) > 1
            and body_children[1].tag == qn("w:p")
            and "".join(body_children[1].itertext()).strip() == ""
        ):
            body.remove(body_children[1])
        body.remove(body_children[0])

    table, after_spacer = _add_editorial_box(
        doc,
        title=CAUTION_BOX_TITLE,
        items=_format_caution_items(caution_notes),
        bg_hex="FEF2F2",
        accent_hex="DC2626",
        border_hex="FCA5A5",
        title_color=COLOR_CAUTION_TITLE,
        add_top_spacer=False,
        add_bottom_spacer=True,
    )
    body.insert(0, table._tbl)
    if after_spacer is not None:
        body.insert(1, after_spacer._p)

    _save_docx_atomically(doc, docx_path)


def write_story_outputs(
    raw_edited_text: str,
    *,
    docx_path: Path,
    clean_txt_path: Path | None = None,
    caution_notes: list[dict[str, str]] | None = None,
    fallback_title: str = "Press Release",
) -> EditedStory:
    """
    Parse `raw_edited_text`, write the formatted `.docx` atomically to `docx_path`,
    and optionally write the clean CMS-ready plain text to `clean_txt_path`.
    """
    story = parse_edited_txt(raw_edited_text, fallback_title=fallback_title)
    doc = build_newsroom_docx(story, caution_notes=caution_notes, clean=False)
    _save_docx_atomically(doc, docx_path)

    if clean_txt_path is not None:
        clean_content = format_clean_cms_text(story)
        atomic_write_text(clean_txt_path, clean_content)

    return story
