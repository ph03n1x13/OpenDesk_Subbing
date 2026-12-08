"""
tests/harness.py — Lightweight Offline E2E Test Harness for OpenDesk_Subbing
============================================================================
Provides:
- Isolated temp workspace via `use_workspace_root()` (no real logs/state touched).
- In-memory `FakeIMAPMailbox` implementing the `imaplib.IMAP4_SSL` subset used by `poll_mailbox()`.
- Pluggable `FakeLLMTransport` replacing `urllib.request.urlopen` for Gemini & OpenRouter.
- Concise `.docx`, `.pdf`, `.png`, and RFC 5322 MIME email factories.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import io
import json
from pathlib import Path
import random
import re
import tempfile
from typing import Any, Callable
from unittest.mock import patch
import urllib.error

import docx
try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.batch_scheduler import (
    commit_staged_slice_from_manual_agent,
    stage_next_slice_for_manual_agent,
)
from pipeline.config_loader import DEFAULT_CONFIG, ConfigManager
from pipeline.ledger import ArchiveLedger
from pipeline.utils import WorkspacePaths, atomic_write_text, ensure_workspace_Skeleton, use_workspace_root
import run_pipeline

PR_BLOCK_RE = re.compile(
    r"<<<PR_START\s*\|([^>]+)>>>\s*\n(.*?)\n<<<PR_END(?:\s*\|[^>]*)?>>>",
    re.DOTALL,
)


# ---------------------------------------------------------------------------
# 1. DOCUMENT, IMAGE & MIME EMAIL FACTORIES
# ---------------------------------------------------------------------------
def make_docx_bytes(
    paragraphs: list[str],
    *,
    header_text: str = "",
    tables: list[list[list[str]]] | None = None,
) -> bytes:
    """Create an in-memory `.docx` document and return its raw bytes."""
    doc = docx.Document()
    if header_text:
        doc.sections[0].header.paragraphs[0].text = header_text
    for para in paragraphs:
        doc.add_paragraph(para)
    for grid in tables or []:
        if not grid:
            continue
        tbl = doc.add_table(rows=len(grid), cols=len(grid[0]))
        for r_idx, row in enumerate(grid):
            for c_idx, val in enumerate(row):
                tbl.cell(r_idx, c_idx).text = val
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_docx(
    path: Path,
    paragraphs: list[str],
    *,
    header_text: str = "",
    tables: list[list[list[str]]] | None = None,
) -> Path:
    """Write a `.docx` document to `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(make_docx_bytes(paragraphs, header_text=header_text, tables=tables))
    return path


def make_pdf_bytes(text: str) -> bytes:
    """Create an in-memory selectable-text `.pdf` via PyMuPDF."""
    pdf = pymupdf.open()
    page = pdf.new_page()
    rect = pymupdf.Rect(50, 50, 550, 780)
    page.insert_textbox(rect, text, fontsize=11)
    data = pdf.tobytes()
    pdf.close()
    return data


def make_png_bytes(width: int, height: int, fill_rgb: tuple[int, int, int] = (60, 110, 80)) -> bytes:
    """Create a valid PNG image (>=250x250 uses noisy RGB samples so file size > 15 KB)."""
    if width >= 250 and height >= 250:
        rng = random.Random(fill_rgb[0] * 1000 + fill_rgb[1] * 100 + fill_rgb[2] + width)
        raw_samples = rng.randbytes(width * height * 3)
        pix = pymupdf.Pixmap(pymupdf.csRGB, width, height, raw_samples, False)
    else:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
        pix.clear_with(fill_rgb[0])
    return pix.tobytes("png")


def build_mime_email(
    *,
    sender: str,
    subject: str,
    body: str = "",
    html_body: str = "",
    attachments: list[tuple[Any, ...]] | None = None,
    message_id: str | None = None,
    date: str = "Tue, 08 Dec 2026 10:00:00 +0600",
) -> bytes:
    """
    Build a genuine RFC 5322 MIME email.
    Each attachment tuple supports:
      (filename, payload_bytes, maintype, subtype[, disposition[, cid]])
    """
    msg = MIMEMultipart("mixed")
    msg["From"] = sender
    msg["To"] = "pr.desk@newsroom.org"
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id or f"<msg-{random.randint(100000, 999999)}@newsroom.org>"

    if html_body:
        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(body or " ", "plain", "utf-8"))
        alt.attach(MIMEText(html_body, "html", "utf-8"))
        msg.attach(alt)
    else:
        msg.attach(MIMEText(body, "plain", "utf-8"))

    for spec in attachments or []:
        filename, payload, maintype, subtype = spec[0], spec[1], spec[2], spec[3]
        disposition = spec[4] if len(spec) > 4 else "attachment"
        cid = spec[5] if len(spec) > 5 else ""
        part = MIMEBase(maintype, subtype)
        part.set_payload(payload)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", disposition, filename=filename)
        if cid:
            part.add_header("Content-ID", f"<{cid.strip('<>')}>")
        msg.attach(part)

    return msg.as_bytes()


# ---------------------------------------------------------------------------
# 2. IN-MEMORY FAKE IMAP SERVER
# ---------------------------------------------------------------------------
@dataclass
class _StoredMessage:
    uid: str
    raw_bytes: bytes
    header_bytes: bytes


class FakeIMAPMailbox:
    """In-memory IMAP mailbox capturing protocol interactions for offline tests."""

    def __init__(self) -> None:
        self._next_uid = 1
        self.uidvalidity = "1001"
        self.messages: list[_StoredMessage] = []
        self.selected_readonly: list[bool] = []
        self.fetch_queries: list[str] = []
        self.fetch_calls: list[tuple[list[str], str]] = []
        self.moved_uids: dict[str, list[str]] = {}
        self.expunged = False
        self.uid_expunged: list[str] = []
        self.capabilities: tuple[bytes, ...] = (b"IMAP4REV1", b"UIDPLUS")

    def add_email(self, raw_bytes: bytes) -> int:
        uid = self._next_uid
        self._next_uid += 1
        sep = b"\r\n\r\n" if b"\r\n\r\n" in raw_bytes else b"\n\n"
        header_bytes = raw_bytes.split(sep, 1)[0] + b"\r\n"
        self.messages.append(_StoredMessage(uid=str(uid), raw_bytes=raw_bytes, header_bytes=header_bytes))
        return uid

    def connect(self, *args: Any, **kwargs: Any) -> _FakeIMAPClient:
        return _FakeIMAPClient(self)


class _FakeIMAPClient:
    def __init__(self, mailbox: FakeIMAPMailbox) -> None:
        self.mailbox = mailbox

    @property
    def capabilities(self) -> tuple[bytes, ...]:
        return self.mailbox.capabilities

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Logged in"]

    def select(self, folder: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.mailbox.selected_readonly.append(readonly)
        return "OK", [str(len(self.mailbox.messages)).encode("ascii")]

    def response(self, code: str) -> tuple[str, list[bytes]]:
        if code == "UIDVALIDITY":
            return code, [self.mailbox.uidvalidity.encode("ascii")]
        return code, []

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.upper()
        if cmd == "SEARCH":
            uids = " ".join(m.uid for m in self.mailbox.messages).encode("ascii")
            return "OK", [uids]
        if cmd == "FETCH":
            uid_str = args[0].decode("ascii") if isinstance(args[0], bytes) else str(args[0])
            req_uids = [u.strip() for u in uid_str.split(",") if u.strip()]
            query = str(args[1])
            self.mailbox.fetch_queries.append(query)
            self.mailbox.fetch_calls.append((req_uids, query))
            is_hdr = "HEADER" in query.upper()
            out_items: list[Any] = []
            for idx, msg in enumerate(self.mailbox.messages, start=1):
                if msg.uid in req_uids:
                    payload = msg.header_bytes if is_hdr else msg.raw_bytes
                    out_items.append((f"{idx} (UID {msg.uid} {query})".encode("ascii"), payload))
                    out_items.append(b")")
            return "OK", out_items
        if cmd == "COPY":
            uid_str = args[0].decode("ascii") if isinstance(args[0], bytes) else str(args[0])
            dest = str(args[1]).strip('"')
            self.mailbox.moved_uids.setdefault(dest, []).append(uid_str)
            return "OK", [b"COPY completed"]
        if cmd == "STORE":
            return "OK", [b"STORE completed"]
        if cmd == "EXPUNGE":
            uid_arg = args[0].decode("ascii") if isinstance(args[0], bytes) else str(args[0])
            self.mailbox.uid_expunged.extend(u.strip() for u in uid_arg.split(",") if u.strip())
            return "OK", [b"UID EXPUNGE completed"]
        return "BAD", [b"Unsupported command"]

    def create(self, folder: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Created"]

    def subscribe(self, folder: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Subscribed"]

    def expunge(self) -> tuple[str, list[bytes]]:
        self.mailbox.expunged = True
        return "OK", [b""]

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"Logged out"]


# ---------------------------------------------------------------------------
# 3. FAKE HTTP LLM TRANSPORT (GEMINI + OPENROUTER)
# ---------------------------------------------------------------------------
@dataclass
class _FakeHTTPResponse:
    status: int
    payload: dict[str, Any]

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _default_story_responder(batch_prompt: str, provider: str, model: str) -> str:
    blocks: list[str] = []
    for match in PR_BLOCK_RE.finditer(batch_prompt):
        meta: dict[str, str] = {}
        for part in match.group(1).split("|"):
            if ":" in part:
                k, v = part.split(":", 1)
                meta[k.strip().lower()] = v.strip()
        item_id = meta.get("id", "01")
        ticket = meta.get("ticket", f"PR-TEST-{item_id}")
        lang = meta.get("lang", "en")
        raw_body = " ".join(match.group(2).split())
        snippet = " ".join(raw_body.split()[:35])

        bn_flag = (
            "\n- Verify name: Md Shafiqul Islam (মোঃ শফিকুল ইসলাম), Joint Secretary"
            if lang == "bn"
            else ""
        )
        blocks.append(
            f"<<<OUT_START | id: {item_id} | ticket: {ticket}>>>\n"
            f"Edited release {ticket} delivers British English copy\n\n"
            f"DHAKA — {snippet}, said a press release.\n\n"
            f"The organisation confirmed the programme met all reporting targets.\n\n"
            f"<statistics>\n"
            f"- Reported allocation: Tk5,000 crore at 7 per cent interest (Source: PR)\n"
            f"</statistics>\n\n"
            f"---\n"
            f"TO CHECK / MISSING DATA & FLAGS:\n"
            f"- Verify release date in source copy.{bn_flag}\n"
            f"<<<OUT_END | id: {item_id}>>>"
        )
    return "\n\n".join(blocks)


@dataclass
class FakeLLMTransport:
    """Offline `urllib.request.urlopen` replacement simulating Gemini and OpenRouter."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    _queued_errors: list[tuple[str, str | None, int, str]] = field(default_factory=list)
    _queued_outputs: deque[str] = field(default_factory=deque)
    _queued_payloads: list[tuple[str, str | None, dict[str, Any]]] = field(default_factory=list)
    _responder: Callable[[str, str, str], str] = _default_story_responder

    def queue_http_error(
        self,
        provider: str,
        code: int,
        detail: str = "rate limited",
        *,
        model: str | None = None,
    ) -> None:
        """Fail the next matching request with `urllib.error.HTTPError`."""
        self._queued_errors.append((provider.lower(), model, code, detail))

    def queue_raw_output(self, raw_text: str) -> None:
        """Return `raw_text` on the next successful LLM call instead of the default responder."""
        self._queued_outputs.append(raw_text)

    def queue_raw_payload(
        self,
        provider: str,
        payload: dict[str, Any],
        *,
        model: str | None = None,
    ) -> None:
        """Return a custom JSON response envelope for the next matching request."""
        self._queued_payloads.append((provider.lower(), model, payload))

    def set_responder(self, fn: Callable[[str, str, str], str]) -> None:
        self._responder = fn

    def urlopen(self, req: Any, timeout: float = 0, context: Any = None) -> _FakeHTTPResponse:
        url = req.full_url
        body = json.loads(req.data.decode("utf-8"))

        if "generativelanguage.googleapis.com" in url:
            provider = "gemini"
            model = url.split("/models/", 1)[1].split(":", 1)[0]
            batch_prompt = body["contents"][0]["parts"][0]["text"]
            system_instruction = body["systemInstruction"]["parts"][0]["text"]
        else:
            provider = "openrouter"
            model = body["model"]
            system_instruction = body["messages"][0]["content"]
            batch_prompt = body["messages"][1]["content"]

        self.calls.append(
            {
                "provider": provider,
                "model": model,
                "url": url,
                "headers": {k.lower(): v for k, v in req.header_items()},
                "body": body,
                "system_instruction": system_instruction,
                "batch_prompt": batch_prompt,
            }
        )

        for idx, (err_prov, err_model, code, detail) in enumerate(self._queued_errors):
            if err_prov == provider and (err_model is None or err_model == model):
                self._queued_errors.pop(idx)
                raise urllib.error.HTTPError(
                    url,
                    code,
                    detail,
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(detail.encode("utf-8")),
                )

        for idx, (p_prov, p_model, raw_payload) in enumerate(self._queued_payloads):
            if p_prov == provider and (p_model is None or p_model == model):
                self._queued_payloads.pop(idx)
                return _FakeHTTPResponse(status=200, payload=raw_payload)

        if self._queued_outputs:
            out_text = self._queued_outputs.popleft()
        else:
            out_text = self._responder(batch_prompt, provider, model)

        if provider == "gemini":
            payload = {
                "candidates": [{"content": {"parts": [{"text": out_text}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 420, "candidatesTokenCount": 210},
            }
        else:
            payload = {
                "choices": [{"message": {"content": out_text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 420, "completion_tokens": 210},
            }
        return _FakeHTTPResponse(status=200, payload=payload)


# ---------------------------------------------------------------------------
# 4. E2E PIPELINE HARNESS CONTEXT MANAGER
# ---------------------------------------------------------------------------
class PipelineHarness:
    """Self-contained isolated workspace for end-to-end CUJ tests."""

    def __init__(self, allowed_senders: list[str] | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.mailbox = FakeIMAPMailbox()
        self.llm = FakeLLMTransport()
        self.allowed_senders = allowed_senders or ["editor@newsroom.org", "desk@newsroom.org"]
        self._ws_ctx: Any = None
        self._patches: list[Any] = []
        self.paths: WorkspacePaths | None = None

    def __enter__(self) -> PipelineHarness:
        self._ws_ctx = use_workspace_root(self.root)
        self.paths = self._ws_ctx.__enter__()
        ensure_workspace_Skeleton()

        atomic_write_text(
            self.paths.env_file,
            "IMAP_HOST=imap.newsroom.test\n"
            "IMAP_PORT=993\n"
            "EMAIL_ADDRESS=intake@newsroom.org\n"
            "EMAIL_PASSWORD=app-password-secret\n"
            "IMAP_SSL_VERIFY=1\n"
            "GEMINI_API_KEY=fake-gemini-key\n"
            "OPENROUTER_API_KEY=fake-openrouter-key\n",
        )
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        cfg["filtering"]["allowed_senders"] = list(self.allowed_senders)
        cfg["batch_trigger"]["cooldown_seconds_between_calls"] = 0
        cfg["batch_trigger"]["daily_flush_times"] = []
        atomic_write_text(self.paths.config_file, json.dumps(cfg, indent=2) + "\n")

        self._patches = [
            patch("pipeline.mail_intake.imaplib.IMAP4_SSL", side_effect=self.mailbox.connect),
            patch("pipeline.llm_client.urllib.request.urlopen", side_effect=self.llm.urlopen),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        for p in reversed(self._patches):
            p.stop()
        if self._ws_ctx is not None:
            self._ws_ctx.__exit__(exc_type, exc, tb)
        self._tmp.cleanup()

    def update_config(self, mutator: Callable[[dict[str, Any]], None]) -> None:
        assert self.paths is not None
        cfg = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
        mutator(cfg)
        atomic_write_text(self.paths.config_file, json.dumps(cfg, indent=2) + "\n")

    def receive_email(
        self,
        *,
        sender: str = "editor@newsroom.org",
        subject: str = "Press Release",
        body: str = "",
        html_body: str = "",
        attachments: list[tuple[Any, ...]] | None = None,
        message_id: str | None = None,
    ) -> int:
        raw = build_mime_email(
            sender=sender,
            subject=subject,
            body=body,
            html_body=html_body,
            attachments=attachments,
            message_id=message_id,
        )
        return self.mailbox.add_email(raw)

    def run_cycle(self, *, skip_fetch: bool = False, force_flush: bool = False) -> int:
        return run_pipeline.execute_single_cycle(
            skip_fetch=skip_fetch,
            force_flush=force_flush,
        )

    def stage_manual(self) -> int:
        return stage_next_slice_for_manual_agent(
            ConfigManager().get_config(strict=True),
            ArchiveLedger(),
        )

    def commit_manual(self, raw_out: str) -> int:
        assert self.paths is not None
        atomic_write_text(self.paths.batch_out_file, raw_out)
        return commit_staged_slice_from_manual_agent(ArchiveLedger())

    def ready_stories(self) -> list[Path]:
        assert self.paths is not None
        return sorted(
            p for p in self.paths.ready_for_cms_dir.glob("*/*")
            if p.is_dir() and not p.name.startswith(".")
        )

    def needs_check_dirs(self) -> list[Path]:
        assert self.paths is not None
        return sorted(
            p for p in self.paths.needs_check_dir.glob("*/*")
            if p.is_dir() and not p.name.startswith(".")
        )

    def unedited_dirs(self) -> list[Path]:
        assert self.paths is not None
        return sorted(
            p for p in self.paths.unedited_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )

    def status(self) -> dict[str, Any]:
        return ArchiveLedger().get_status_summary()
