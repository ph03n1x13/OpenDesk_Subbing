"""
pipeline/export_docx.py — On-Demand Newsroom A4 `.docx`, Clean CMS Text & `.zip`
================================================================================
Generates styled newsroom `.docx` files and complete story `.zip` bundles strictly
in-memory from SQLite story records — zero folder mirroring, zero `.docx` XML
mutation on disk, and zero Windows file-lock collisions.
"""

from __future__ import annotations

import io
import re
from typing import Any
import zipfile

import docx
from docx.document import Document as DocxDocument
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from docx.styles.style import _ParagraphStyle
from docx.table import _Cell
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from .utils import find_blob_path, safe_slug

LATIN_FONT = "Times New Roman"
BANGLA_FONT = "Nirmala UI"

BANGLA_SPAN_RE = re.compile(r"([\u0980-\u09FF\u0964\u0965\u200c\u200d]+)")
INLINE_TOKEN_RE = re.compile(r"(\*\*[^*\n]+\*\*|\*(?!\s)[^*\n]+(?<!\s)\*|`[^`\n]+`)")
HEADING_MD_PREFIX_RE = re.compile(r"^\s*#{1,6}\s*")
DATELINE_RE = re.compile(r"^([A-Z][A-Z\s'.]{1,30}?\s*(?:—|–|--)\s+)(.+)$", re.DOTALL)

COLOR_SUBHEAD = RGBColor(0x37, 0x41, 0x51)
COLOR_CAUTION_TITLE = RGBColor(0x99, 0x1B, 0x1B)
COLOR_STATS_TITLE = RGBColor(0x1E, 0x3A, 0x5F)
COLOR_FLAGS_TITLE = RGBColor(0x92, 0x40, 0x0E)
COLOR_BOX_TEXT = RGBColor(0x1F, 0x29, 0x37)

CAUTION_BOX_TITLE = (
    "CAUTION — RELATED SAME-EVENT PR EXISTS (REVIEW BEFORE PUBLISHING)"
)


def strip_inline_markdown(text: str) -> str:
    """Remove stray markdown heading prefixes and `**bold**` / `*italic*` / `` `code` `` markers."""
    cleaned = HEADING_MD_PREFIX_RE.sub("", text or "").strip()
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


def build_clean_cms_text(story: dict[str, Any]) -> str:
    """Return pure publishable Headline (+ optional Subhead) + Body paragraphs for CMS paste."""
    headline = strip_inline_markdown(story.get("headline") or story.get("subject") or "Untitled Story")
    subhead = strip_inline_markdown(story.get("subhead") or "")
    paragraphs = [
        strip_inline_markdown(p)
        for p in (story.get("body_paragraphs") or [])
        if p and p.strip()
    ]
    paragraphs = [p for p in paragraphs if p]

    header_lines = [headline]
    if subhead:
        header_lines.append(subhead)
    parts = ["\n".join(header_lines), *paragraphs]
    return "\n\n".join(parts).strip() + "\n"


def _set_run_font(
    run: Run,
    font_name: str,
    size_pt: float,
    *,
    bold: bool = False,
    italic: bool = False,
    color_rgb: RGBColor | None = None,
) -> None:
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
    paragraph: Paragraph,
    text: str,
    size_pt: float,
    *,
    bold: bool = False,
    italic: bool = False,
    color_rgb: RGBColor | None = None,
) -> None:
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


def _append_formatted_runs(
    paragraph: Paragraph,
    text: str,
    size_pt: float,
    *,
    bold: bool = False,
    italic: bool = False,
    color_rgb: RGBColor | None = None,
) -> None:
    """Render stray inline markdown (`**bold**`, `*italic*`, `` `code` ``) cleanly into Word runs."""
    cleaned = HEADING_MD_PREFIX_RE.sub("", text or "")
    if not cleaned:
        return
    for token in INLINE_TOKEN_RE.split(cleaned):
        if not token:
            continue
        if token.startswith("**") and token.endswith("**") and len(token) > 4:
            _append_script_aware_runs(
                paragraph, token[2:-2], size_pt, bold=True, italic=italic, color_rgb=color_rgb
            )
        elif token.startswith("*") and token.endswith("*") and len(token) > 2:
            _append_script_aware_runs(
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
    cell: _Cell,
    *,
    fill_hex: str,
    border_hex: str,
    left_border_sz: str = "24",
) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex)
    tc_pr.append(shd)

    tc_borders = OxmlElement("w:tcBorders")
    for edge, sz in (("top", "6"), ("right", "6"), ("bottom", "6"), ("left", left_border_sz)):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), sz)
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), border_hex)
        tc_borders.append(el)
    tc_pr.append(tc_borders)

    tc_mar = OxmlElement("w:tcMar")
    for side, dxa in (("top", "110"), ("bottom", "110"), ("left", "160"), ("right", "160")):
        m = OxmlElement(f"w:{side}")
        m.set(qn("w:w"), dxa)
        m.set(qn("w:type"), "dxa")
        tc_mar.append(m)
    tc_pr.append(tc_mar)


def _add_editorial_box(
    doc: DocxDocument,
    *,
    title: str,
    items: list[str],
    title_color: RGBColor,
    fill_hex: str,
    border_hex: str,
    bullet_prefix: str = "- ",
    space_after_pt: float = 10.0,
) -> None:
    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False

    tbl_pr = tbl._tbl.tblPr
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), "5000")
    tbl_w.set(qn("w:type"), "pct")
    tbl_pr.append(tbl_w)

    cell = tbl.cell(0, 0)
    _style_callout_cell(cell, fill_hex=fill_hex, border_hex=border_hex)

    title_p = cell.paragraphs[0]
    title_p.paragraph_format.space_before = Pt(0)
    title_p.paragraph_format.space_after = Pt(4)
    title_p.paragraph_format.line_spacing = 1.15
    _append_script_aware_runs(title_p, title, 10.5, bold=True, color_rgb=title_color)

    for idx, item in enumerate(items):
        p = cell.add_paragraph()
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(2.5 if idx < len(items) - 1 else 0)
        p.paragraph_format.line_spacing = 1.15
        p.paragraph_format.left_indent = Mm(3)
        _append_script_aware_runs(p, f"{bullet_prefix}{item}", 10.5, color_rgb=COLOR_BOX_TEXT)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(space_after_pt)


def _format_related_items(related_stories: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for rel in related_stories:
        fname = rel.get("primary_filename") or rel.get("subject") or "related PR"
        sender = rel.get("sender") or "unknown sender"
        rid = rel.get("id") or ""
        reason = rel.get("quarantine_reason") or "Same event, different angle"
        lines.append(
            f"Related PR {rid} ('{fname}') from {sender} — {reason}. "
            "Compare in OpenDesk before publishing."
        )
    return lines


def build_newsroom_docx_bytes(
    story: dict[str, Any],
    related_stories: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build an A4 newsroom `.docx` in memory and return its raw bytes."""
    doc = docx.Document()

    for section in doc.sections:
        section.page_width = Mm(210)
        section.page_height = Mm(297)
        section.top_margin = Mm(22)
        section.bottom_margin = Mm(22)
        section.left_margin = Mm(24)
        section.right_margin = Mm(24)

    normal = doc.styles["Normal"]
    if isinstance(normal, _ParagraphStyle):
        normal.font.name = LATIN_FONT
        normal.font.size = Pt(12)

    related = related_stories or []
    if related:
        _add_editorial_box(
            doc,
            title=CAUTION_BOX_TITLE,
            items=_format_related_items(related),
            title_color=COLOR_CAUTION_TITLE,
            fill_hex="FEE2E2",
            border_hex="DC2626",
            bullet_prefix="! ",
            space_after_pt=8.0,
        )

    headline = strip_inline_markdown(story.get("headline") or story.get("subject") or "Untitled Story")
    subhead = strip_inline_markdown(story.get("subhead") or "")
    paragraphs = [p.strip() for p in (story.get("body_paragraphs") or []) if p and p.strip()]
    statistics = [strip_inline_markdown(s) for s in (story.get("statistics") or []) if s and s.strip()]
    flags = [strip_inline_markdown(f) for f in (story.get("flags") or []) if f and f.strip()]

    h_para = doc.add_paragraph()
    h_para.alignment = WD_ALIGN_PARAGRAPH.LEFT
    h_para.paragraph_format.space_before = Pt(0)
    h_para.paragraph_format.space_after = Pt(4 if subhead else 10)
    h_para.paragraph_format.line_spacing = 1.15
    _append_script_aware_runs(h_para, headline, 16.0, bold=True)

    if subhead:
        s_para = doc.add_paragraph()
        s_para.paragraph_format.space_before = Pt(0)
        s_para.paragraph_format.space_after = Pt(10)
        s_para.paragraph_format.line_spacing = 1.15
        _append_script_aware_runs(s_para, subhead, 12.0, italic=True, color_rgb=COLOR_SUBHEAD)

    for idx, para_text in enumerate(paragraphs):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(7.5)
        p.paragraph_format.line_spacing = 1.25
        if idx == 0:
            clean_lead = HEADING_MD_PREFIX_RE.sub("", para_text).strip()
            dm = DATELINE_RE.match(clean_lead)
            if dm:
                _append_script_aware_runs(p, strip_inline_markdown(dm.group(1)), 12.0, bold=True)
                _append_formatted_runs(p, dm.group(2), 12.0)
                continue
        _append_formatted_runs(p, para_text, 12.0)

    if statistics:
        _add_editorial_box(
            doc,
            title="KEY STATISTICS",
            items=statistics,
            title_color=COLOR_STATS_TITLE,
            fill_hex="EFF6FF",
            border_hex="1D4ED8",
            bullet_prefix="- ",
            space_after_pt=6.0,
        )

    flag_items = flags if flags else ["None: all facts, dates, and figures consistent in source."]
    _add_editorial_box(
        doc,
        title="TO CHECK / MISSING DATA & FLAGS",
        items=flag_items,
        title_color=COLOR_FLAGS_TITLE,
        fill_hex="FFFBEB",
        border_hex="D97706",
        bullet_prefix="- ",
        space_after_pt=2.0,
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_email_context_text(
    story: dict[str, Any], attachments: list[dict[str, Any]]
) -> str:
    """Build a human-readable traceability manifest for exported story bundles."""
    lines = [
        f"Ticket ID       : {story.get('id', '')}",
        f"Status          : {story.get('status', '')}",
        f"Source Type     : {story.get('source_type', 'email')}",
        f"Sender          : {story.get('sender', '')}",
    ]
    if story.get("forwarded_from"):
        lines.append(f"Forwarded From  : {story['forwarded_from']}")
    lines.extend(
        [
            f"Subject         : {story.get('subject', '')}",
            f"Received At     : {story.get('received_at', '')}",
            f"Primary File    : {story.get('primary_filename') or '(email body / pasted text)'}",
            f"Language / Words: {(story.get('detected_language') or 'unknown').upper()} ({story.get('word_count', 0)} words)",
        ]
    )
    if story.get("llm_model"):
        lines.append(f"Edited By Model : {story.get('llm_provider', '')}/{story.get('llm_model', '')}")
    if attachments:
        lines.append("Attachments     :")
        for att in attachments:
            rescued = f" [rescued from {att['rescued_from']}]" if att.get("rescued_from") else ""
            lines.append(f"  - [{att.get('role', 'file')}] {att.get('original_filename', '')}{rescued}")
    note = (story.get("email_body_note") or "").strip()
    if note:
        lines.extend(["", "--- Email Note ---", note])
    return "\n".join(lines).rstrip() + "\n"


def build_story_zip_bytes(
    story: dict[str, Any],
    attachments: list[dict[str, Any]],
    related_stories: list[dict[str, Any]] | None = None,
) -> bytes:
    """Bundle `.docx`, `_clean.txt`, context manifest, photos, source files, and optional email note into a ZIP."""
    story_id = str(story.get("id") or "story")
    slug = safe_slug(
        story.get("headline") or story.get("subject") or story_id,
        max_len=55,
        fallback=story_id,
    )
    seq_prefix = f"{int(story.get('seq_num', 0)):03d}_{slug}"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{seq_prefix}/{slug}.docx", build_newsroom_docx_bytes(story, related_stories))
        zf.writestr(f"{seq_prefix}/{slug}_clean.txt", build_clean_cms_text(story))
        zf.writestr(f"{seq_prefix}/source/00_EMAIL_CONTEXT.txt", _build_email_context_text(story, attachments))

        note = (story.get("email_body_note") or "").strip()
        if note:
            zf.writestr(f"{seq_prefix}/00_EMAIL_BODY_NOTE.txt", note + "\n")

        seen_names: set[str] = set()
        for att in attachments:
            blob_path = find_blob_path(att["sha256"])
            if blob_path is None:
                continue
            sub = "photos" if att["role"] == "photo" else "source"
            fname = att["original_filename"]
            arc_name = f"{seq_prefix}/{sub}/{fname}"
            if arc_name in seen_names:
                arc_name = f"{seq_prefix}/{sub}/{att['id']}_{fname}"
            seen_names.add(arc_name)
            zf.writestr(arc_name, blob_path.read_bytes())

    return buf.getvalue()
