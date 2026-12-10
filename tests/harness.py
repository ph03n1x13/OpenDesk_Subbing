"""
tests/harness.py — Hermetic Offline E2E Harness for OpenDesk_Subbing v2
=======================================================================
Provides:
- `DeskHarness`: isolated temp workspace (`use_workspace_root()`), seeded
  `config.json` & `.env`, `FakeIMAPMailbox`, `FakeLLMTransport` (`httpx.MockTransport`),
  and FastAPI `TestClient` factory.
- Binary fixture builders (`make_docx_bytes`, `make_pdf_bytes`, `make_png_bytes`,
  `make_email_bytes`) with zero external files or network calls.
"""

from __future__ import annotations

from contextlib import ExitStack
import copy
from email.message import EmailMessage
import io
import json
from pathlib import Path
import re
import tempfile
from typing import Any, Callable
from unittest.mock import patch

import docx
from fastapi.testclient import TestClient
import httpx
try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

from pipeline.config import DEFAULT_CONFIG, load_secrets, save_config
from pipeline.scheduler import run_cycle
from pipeline.store import DeskStore
from pipeline.utils import ensure_runtime_dirs, use_workspace_root
from pipeline.web import create_app


# ---------------------------------------------------------------------------
# 1. BINARY FIXTURE BUILDERS
# ---------------------------------------------------------------------------
def make_docx_bytes(paragraphs: list[str], tables: list[list[list[str]]] | None = None) -> bytes:
    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    for tbl_rows in tables or []:
        if not tbl_rows:
            continue
        tbl = d.add_table(rows=len(tbl_rows), cols=len(tbl_rows[0]))
        for r_idx, row in enumerate(tbl_rows):
            for c_idx, val in enumerate(row):
                tbl.cell(r_idx, c_idx).text = val
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_pdf_bytes(pages: list[str]) -> bytes:
    pdf = pymupdf.open()
    for text in pages:
        page = pdf.new_page()
        if text:
            page.insert_text((50, 72), text, fontsize=11)
    raw = pdf.tobytes()
    pdf.close()
    return raw


def make_png_bytes(width: int = 800, height: int = 600, color: tuple[int, int, int] = (30, 120, 90), min_kb: int = 20) -> bytes:
    """Create a valid PNG guaranteed to meet `min_kb` (using subtle pixel noise if needed)."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
    r, g, b = color
    pix.clear_with(r)
    raw = pix.tobytes("png")
    if len(raw) < min_kb * 1024:
        # Build varied pixel rows so PNG deflate stays above min_kb cleanly
        buf = bytearray(width * height * 3)
        for y in range(height):
            base = y * width * 3
            for x in range(width):
                pos = base + x * 3
                buf[pos] = (r + (x * 7 + y * 13)) % 256
                buf[pos + 1] = (g + (x * 11 + y * 5)) % 256
                buf[pos + 2] = (b + (x * 3 + y * 17)) % 256
        pix2 = pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(buf), False)
        raw = pix2.tobytes("png")
    return raw


def make_email_bytes(
    *,
    sender: str,
    subject: str,
    body_text: str = "",
    body_html: str = "",
    message_id: str | None = None,
    date: str = "Wed, 09 Dec 2026 09:00:00 +0600",
    attachments: list[tuple[str, bytes, str]] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "desk@newsroom.org"
    msg["Subject"] = subject
    if date:
        msg["Date"] = date
    if message_id:
        msg["Message-ID"] = message_id

    if body_html:
        msg.set_content(body_text or "See HTML.")
        msg.add_alternative(body_html, subtype="html")
    else:
        msg.set_content(body_text or "")

    for fname, payload, mime in attachments or []:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(
            payload,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=fname,
        )
    return msg.as_bytes()


# ---------------------------------------------------------------------------
# 2. IN-MEMORY FAKE IMAP SERVER
# ---------------------------------------------------------------------------
class FakeIMAPMailbox:
    """Drop-in mock for `imaplib.IMAP4_SSL` supporting UID SEARCH, batched HEADER peek & BODY.PEEK[]."""

    def __init__(self, uidvalidity: str = "1001") -> None:
        self.uidvalidity = uidvalidity
        self.messages: dict[str, bytes] = {}
        self._next_uid = 1
        self.logged_in = False
        self.selected_readonly: bool | None = None
        self.last_body_fetch_spec: str = ""
        self.search_calls: list[tuple[Any, ...]] = []
        self.header_fetch_uids: list[str] = []
        self.body_fetch_uids: list[str] = []
        self.copied_uids: list[str] = []
        self.capabilities = (b"IMAP4REV1", b"UIDPLUS")

    def add_message(self, raw_bytes: bytes) -> str:
        uid = str(self._next_uid)
        self._next_uid += 1
        self.messages[uid] = raw_bytes
        return uid

    def make_client(self, *_args: Any, **_kwargs: Any) -> "FakeIMAPMailbox":
        return self

    def login(self, _user: str, _pw: str) -> tuple[str, list[bytes]]:
        self.logged_in = True
        return "OK", [b"Logged in"]

    def select(self, _folder: str = "INBOX", readonly: bool = True) -> tuple[str, list[bytes]]:
        self.selected_readonly = readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code: str) -> tuple[str, list[bytes]]:
        if code.upper() == "UIDVALIDITY":
            return "UIDVALIDITY", [self.uidvalidity.encode()]
        return code, [b""]

    def create(self, _folder: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Created"]

    def subscribe(self, _folder: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Subscribed"]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.upper()
        if cmd == "SEARCH":
            self.search_calls.append(args)
            return "OK", [" ".join(self.messages.keys()).encode()]
        if cmd == "COPY":
            uid_arg = args[0]
            uid_str = uid_arg.decode() if isinstance(uid_arg, (bytes, bytearray)) else str(uid_arg)
            self.copied_uids.append(uid_str)
            return "OK", [b"Copied"]
        if cmd == "FETCH":
            uid_arg = args[0]
            spec = str(args[1]).upper()
            uid_str = uid_arg.decode() if isinstance(uid_arg, (bytes, bytearray)) else str(uid_arg)
            uid_list = [u.strip() for u in uid_str.split(",") if u.strip()]
            out: list[Any] = []
            for u in uid_list:
                raw = self.messages.get(u)
                if raw is None:
                    continue
                if "HEADER.FIELDS" in spec:
                    self.header_fetch_uids.append(u)
                    hdr_only = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0] + b"\r\n\r\n"
                    out.append((f"1 (UID {u} BODY[HEADER.FIELDS] {{{len(hdr_only)}}}".encode(), hdr_only))
                else:
                    self.body_fetch_uids.append(u)
                    self.last_body_fetch_spec = spec
                    out.append((f"1 (UID {u} BODY[] {{{len(raw)}}}".encode(), raw))
            return "OK", out
        return "OK", []

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"Logged out"]


# ---------------------------------------------------------------------------
# 3. STRUCTURED JSON FAKE LLM TRANSPORT (`httpx.MockTransport`)
# ---------------------------------------------------------------------------
class FakeLLMTransport:
    """Configurable `httpx.MockTransport` returning Structured JSON responses."""

    def __init__(
        self,
        responder: Callable[[str, str, list[dict[str, Any]], dict[str, Any]], tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responder = responder

    def _default_responder(
        self,
        provider: str,
        model: str,
        press_releases: list[dict[str, Any]],
        _req_json: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stories = []
        for pr in press_releases:
            tid = pr["ticket_id"]
            subj = pr.get("subject") or "Press release update"
            lang = pr.get("language") or "en"
            flags = (
                ["Verify name: Md Shafiqul Islam (মোঃ শফিকুল ইসলাম), Joint Secretary"]
                if lang == "bn"
                else []
            )
            stories.append(
                {
                    "ticket_id": tid,
                    "headline": f"Edited British English headline for {tid}: {subj[:45]}",
                    "subhead": "",
                    "body_paragraphs": [
                        f"DHAKA — An organisation announced a major programme in British English covering {subj}, said a press release.",
                        "Officials confirmed the investment reached Tk5,000 crore with a 9 per cent annual target across Bangladesh.",
                    ],
                    "statistics": ["Tk5,000 crore total programme outlay", "9 per cent annual growth target"],
                    "to_check": flags,
                }
            )
        content_str = json.dumps({"stories": stories}, ensure_ascii=False)
        if provider == "gemini":
            return 200, {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": content_str}]}}],
                "usageMetadata": {"promptTokenCount": 420, "candidatesTokenCount": 210},
            }
        return 200, {
            "choices": [{"finish_reason": "stop", "message": {"content": content_str}}],
            "usage": {"prompt_tokens": 420, "completion_tokens": 210},
        }

    def as_httpx_transport(self) -> httpx.MockTransport:
        def _handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            req_json = json.loads(request.content.decode("utf-8"))
            if "generativelanguage.googleapis.com" in url:
                provider = "gemini"
                m = re.search(r"/models/([^:]+):generateContent", url)
                model = m.group(1) if m else "gemini-unknown"
                user_text = req_json["contents"][0]["parts"][0]["text"]
            else:
                provider = "openrouter"
                model = req_json.get("model", "openrouter-unknown")
                user_text = req_json["messages"][1]["content"]

            press_releases = json.loads(user_text).get("press_releases", [])
            self.calls.append(
                {
                    "provider": provider,
                    "model": model,
                    "url": url,
                    "headers": dict(request.headers),
                    "request_json": req_json,
                    "ticket_ids": [p["ticket_id"] for p in press_releases],
                }
            )
            fn = self._responder or self._default_responder
            status, body = fn(provider, model, press_releases, req_json)
            return httpx.Response(status_code=status, json=body)

        return httpx.MockTransport(_handler)


# ---------------------------------------------------------------------------
# 4. COMPOSITE DESK HARNESS
# ---------------------------------------------------------------------------
class DeskHarness:
    """Context manager creating a fully isolated workspace, DB, FakeIMAP, FakeLLM, and TestClient."""

    def __init__(
        self,
        *,
        allowed_senders: list[str] | None = None,
        batch_trigger_count: int = 5,
        max_wait_minutes: float = 45.0,
        gemini_key: str = "fake-gemini-key-1234",
        openrouter_key: str = "fake-openrouter-key-5678",
        desk_pin: str = "",
        llm_responder: Callable[..., tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.allowed_senders = allowed_senders or ["editor@newsroom.org", "desk@newsroom.org"]
        self.batch_trigger_count = batch_trigger_count
        self.max_wait_minutes = max_wait_minutes
        self.gemini_key = gemini_key
        self.openrouter_key = openrouter_key
        self.desk_pin = desk_pin
        self.mailbox = FakeIMAPMailbox()
        self.llm = FakeLLMTransport(responder=llm_responder)
        self._stack = ExitStack()
        self.root: Path = Path()
        self._store: DeskStore | None = None
        self.config: dict[str, Any] = {}

    @property
    def store(self) -> DeskStore:
        assert self._store is not None, "DeskHarness must be entered via 'with' first"
        return self._store

    def __enter__(self) -> "DeskHarness":
        tmp = self._stack.enter_context(tempfile.TemporaryDirectory(prefix="opendesk_v2_test_"))
        self.root = Path(tmp).resolve()
        self._stack.enter_context(use_workspace_root(self.root))
        ensure_runtime_dirs()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["filtering"]["allowed_senders"] = list(self.allowed_senders)
        cfg["batch_trigger"]["batch_trigger_count"] = self.batch_trigger_count
        cfg["batch_trigger"]["max_wait_minutes"] = self.max_wait_minutes
        cfg["batch_trigger"]["cooldown_seconds_between_calls"] = 0
        self.config = save_config(cfg)

        env_lines = [
            "IMAP_HOST=imap.fake.test",
            "IMAP_PORT=993",
            "EMAIL_ADDRESS=inbox@newsroom.org",
            "EMAIL_PASSWORD=supersecretapppass",
            "IMAP_SSL_VERIFY=1",
            f"GEMINI_API_KEY={self.gemini_key}",
            f"OPENROUTER_API_KEY={self.openrouter_key}",
            f"DESK_PIN={self.desk_pin}",
        ]
        (self.root / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

        self._store = DeskStore()
        self._stack.enter_context(patch("pipeline.intake.imaplib.IMAP4_SSL", side_effect=self.mailbox.make_client))
        self._stack.enter_context(patch("pipeline.utils.console"))
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._stack.close()

    def run_cycle(self, *, skip_fetch: bool = False, force_flush: bool = False) -> dict[str, Any]:
        return run_cycle(
            config=self.config,
            secrets=load_secrets(),
            store=self.store,
            skip_fetch=skip_fetch,
            force_flush=force_flush,
            transport=self.llm.as_httpx_transport(),
        )

    def make_client(self, *, lan_mode: bool = False) -> TestClient:
        app = create_app(
            lan_mode=lan_mode,
            enable_poller=False,
            llm_transport=self.llm.as_httpx_transport(),
        )
        return TestClient(app)
