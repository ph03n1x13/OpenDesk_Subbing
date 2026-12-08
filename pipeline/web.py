"""
pipeline/web.py — FastAPI Local Web Desk, REST API, LAN PIN Auth & Poller
=========================================================================
Serves the zero-build editorial desk UI (`web/`) and JSON REST API (`/api/*`).
- Default localhost mode (`127.0.0.1`): zero login, instant access.
- Optional `--lan` mode (`0.0.0.0`): gates `/api/*` behind a shared Desk PIN
  (`DESK_PIN` in `.env`, or auto-generated 6-digit PIN printed once on startup)
  using a signed `HttpOnly; SameSite=Lax` cookie + brute-force rate limiting.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
import copy
import hashlib
import hmac
import secrets as py_secrets
import threading
import time
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel

from . import __version__
from .config import (
    ConfigError,
    ConfigManager,
    DEFAULT_CONFIG,
    Secrets,
    load_secrets,
    mask_secrets_summary,
    save_config,
    update_env_secrets,
)
from .export_docx import (
    build_clean_cms_text,
    build_newsroom_docx_bytes,
    build_story_zip_bytes,
)
from .extractor import find_libreoffice
from .intake import ingest_uploaded_pr, test_imap_connection
from .scheduler import reedit_single_story, run_cycle, run_pending_batches_if_triggered
from .store import DeskStore
from .utils import (
    ProcessLock,
    WEB_DIR,
    atomic_write_text,
    ensure_runtime_dirs,
    find_blob_path,
    get_paths,
    log_event,
    now_iso,
    safe_slug,
)

SESSION_COOKIE_NAME = "opendesk_session"
SESSION_TTL_SECONDS = 60 * 60 * 12
MAX_ACTIVE_SESSIONS = 256
MAX_LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_SECONDS = 300.0
LOCAL_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _content_disposition(disp_type: str, filename: str) -> str:
    """Build an RFC 5987 Latin-1-safe Content-Disposition header for Unicode filenames."""
    clean_orig = (filename or "attachment").replace("\r", "").replace("\n", "")
    ascii_fallback = (
        clean_orig.encode("ascii", errors="ignore")
        .decode("ascii")
        .replace('"', "_")
        .replace("\\", "_")
        .strip()
    )
    if not ascii_fallback:
        ascii_fallback = "attachment"
    utf8_encoded = quote(clean_orig, safe="")
    return f"{disp_type}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_encoded}"


def _parse_host_header(host_header: str) -> tuple[str, int | None]:
    """Extract normalized `(hostname, port)` from an HTTP Host header."""
    raw = (host_header or "").strip()
    if not raw:
        return "", None
    try:
        parsed = urlsplit(f"//{raw}")
        return (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return "", None


def _origin_matches_host(origin_header: str, host_header: str, request_scheme: str) -> bool:
    """Verify an HTTP Origin header matches the request's Host header."""
    raw_origin = (origin_header or "").strip()
    if not raw_origin or raw_origin.lower() == "null":
        return False
    try:
        parsed_origin = urlsplit(raw_origin)
    except ValueError:
        return False
    if parsed_origin.scheme not in ("http", "https") or not parsed_origin.hostname:
        return False
    req_host, req_port = _parse_host_header(host_header)
    if not req_host:
        return False
    default_origin_port = 443 if parsed_origin.scheme == "https" else 80
    default_req_port = 443 if request_scheme == "https" else 80
    orig_port = parsed_origin.port or default_origin_port
    eff_req_port = req_port or default_req_port
    return parsed_origin.hostname.lower() == req_host and orig_port == eff_req_port


# ---------------------------------------------------------------------------
# REQUEST MODELS
# ---------------------------------------------------------------------------
class LoginPayload(BaseModel):
    pin: str


class StoryPatchPayload(BaseModel):
    headline: str | None = None
    subhead: str | None = None
    body_paragraphs: list[str] | None = None
    statistics: list[str] | None = None
    flags: list[str] | None = None
    checked_flags: list[int] | None = None
    raw_text: str | None = None
    status: str | None = None


class ReeditPayload(BaseModel):
    instruction: str = ""


class SettingsUpdatePayload(BaseModel):
    config: dict[str, Any] | None = None
    secrets: dict[str, str] | None = None
    style_guide: str | None = None


class TestImapPayload(BaseModel):
    imap_host: str | None = None
    imap_port: int | None = None
    email_address: str | None = None
    email_password: str | None = None
    imap_ssl_verify: bool | None = None
    imap_folder: str | None = None


# ---------------------------------------------------------------------------
# APP FACTORY
# ---------------------------------------------------------------------------
def _ensure_bootstrap_config() -> None:
    """Create a default `config.json` on first `--serve` boot so the UI opens cleanly."""
    paths = get_paths()
    if not paths.config_file.is_file():
        save_config(DEFAULT_CONFIG, paths.config_file)


def create_app(
    *,
    lan_mode: bool = False,
    enable_poller: bool = True,
    skip_fetch: bool = False,
    llm_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    ensure_runtime_dirs()
    _ensure_bootstrap_config()

    cfg_mgr = ConfigManager()
    store = DeskStore()
    worker_lock = threading.Lock()
    sessions_lock = threading.Lock()
    stop_event = threading.Event()
    poller_thread: threading.Thread | None = None

    worker_state: dict[str, Any] = {
        "state": "idle",
        "last_run_at": None,
        "last_error": "",
    }

    def _safe_get_config() -> tuple[dict[str, Any], str]:
        try:
            return cfg_mgr.get_config(strict=False), ""
        except ConfigError as exc:
            return copy.deepcopy(DEFAULT_CONFIG), str(exc)

    # Check config on startup so boot errors surface immediately without crashing Settings
    _, boot_cfg_err = _safe_get_config()
    if boot_cfg_err:
        log_event("CONFIG_BOOT_ERR", boot_cfg_err, also_print=True)

    # LAN PIN & session state
    signing_key = py_secrets.token_bytes(32)
    active_sessions: dict[str, float] = {}
    initial_secrets = load_secrets()
    active_pin = initial_secrets.desk_pin if lan_mode else ""
    pin_autogenerated = False
    if lan_mode and not active_pin:
        active_pin = f"{py_secrets.randbelow(1_000_000):06d}"
        pin_autogenerated = True

    failed_logins: dict[str, list[float]] = defaultdict(list)

    def _current_pin() -> str:
        if not lan_mode:
            return ""
        env_pin = load_secrets().desk_pin
        return env_pin or active_pin

    def _issue_session() -> str:
        now = time.monotonic()
        with sessions_lock:
            nonce = py_secrets.token_hex(16)
            sig = hmac.new(signing_key, nonce.encode("utf-8"), hashlib.sha256).hexdigest()
            token = f"{nonce}.{sig}"
            # Prune expired sessions and cap table size
            expired = [t for t, exp in active_sessions.items() if exp <= now]
            for t in expired:
                active_sessions.pop(t, None)
            while len(active_sessions) >= MAX_ACTIVE_SESSIONS:
                oldest = min(active_sessions, key=active_sessions.get)  # type: ignore[arg-type]
                active_sessions.pop(oldest, None)
            active_sessions[token] = now + SESSION_TTL_SECONDS
            return token

    def _verify_session(token: str | None) -> bool:
        if not token or "." not in token:
            return False
        nonce, sig = token.split(".", 1)
        now = time.monotonic()
        with sessions_lock:
            expected = hmac.new(signing_key, nonce.encode("utf-8"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                return False
            exp = active_sessions.get(token)
            if exp is None:
                return False
            if exp <= now:
                active_sessions.pop(token, None)
                return False
            return True

    def _revoke_session(token: str | None) -> None:
        if not token:
            return
        with sessions_lock:
            active_sessions.pop(token, None)

    def _revoke_all_sessions() -> None:
        nonlocal signing_key
        with sessions_lock:
            signing_key = py_secrets.token_bytes(32)
            active_sessions.clear()

    def _run_worker(label: str, fn: Any) -> dict[str, Any]:
        if not worker_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="Desk worker is currently busy; try again in a moment.")
        worker_state["state"] = label
        worker_state["last_error"] = ""
        try:
            with ProcessLock() as acquired:
                if not acquired:
                    raise HTTPException(status_code=409, detail="Another OpenDesk process holds the lock.")
                res = fn()
                worker_state["last_run_at"] = now_iso()
                return res
        except HTTPException:
            raise
        except Exception as exc:
            worker_state["last_error"] = str(exc)
            log_event("WEB_WORKER_ERR", f"{label} failed: {exc}", also_print=True)
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        finally:
            worker_state["state"] = "idle"
            worker_lock.release()

    def _poller_loop() -> None:
        while not stop_event.is_set():
            interval = 180
            try:
                cfg, cfg_err = _safe_get_config()
                if cfg_err:
                    worker_state["last_error"] = cfg_err
                    log_event("POLLER_ERR", f"Config invalid; skipping poll tick: {cfg_err}")
                    stop_event.wait(interval)
                    continue
                interval = max(15, int(cfg["mailbox"]["poll_interval_seconds"]))
                secrets = load_secrets()
                allow_imap = (not skip_fetch) and secrets.has_valid_imap()
                if allow_imap or store.get_queued_stories():
                    if worker_lock.acquire(blocking=False):
                        worker_state["state"] = "polling" if allow_imap else "editing"
                        try:
                            with ProcessLock() as acquired:
                                if acquired:
                                    run_cycle(
                                        config=cfg,
                                        secrets=secrets,
                                        store=store,
                                        skip_fetch=not allow_imap,
                                        force_flush=False,
                                        transport=llm_transport,
                                    )
                                    worker_state["last_run_at"] = now_iso()
                        finally:
                            worker_state["state"] = "idle"
                            worker_lock.release()
            except Exception as exc:
                worker_state["last_error"] = str(exc)
                log_event("POLLER_ERR", f"Background poll error: {exc}")
            stop_event.wait(interval)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal poller_thread
        if enable_poller:
            poller_thread = threading.Thread(
                target=_poller_loop, name="opendesk-poller", daemon=True
            )
            poller_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if poller_thread is not None and poller_thread.is_alive():
                poller_thread.join(timeout=2.0)

    app = FastAPI(title="OpenDesk Subbing", version=__version__, lifespan=lifespan)
    app.state.lan_mode = lan_mode
    app.state.active_pin = active_pin
    app.state.pin_autogenerated = pin_autogenerated
    app.state.boot_config_error = boot_cfg_err
    app.state.store = store

    # ---------------- Security, CSRF & LAN PIN Auth Middleware ----------------
    @app.middleware("http")
    async def security_and_auth_middleware(request: Request, call_next: Any) -> Response:
        host_header = request.headers.get("host", "")
        if not lan_mode and host_header:
            req_hostname, _ = _parse_host_header(host_header)
            if req_hostname not in LOCAL_ALLOWED_HOSTS:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Invalid Host header for local desk."},
                )

        if request.url.path.startswith("/api/") and request.method.upper() in MUTATING_METHODS:
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-site request blocked."},
                )
            origin_hdr = request.headers.get("origin")
            if origin_hdr is not None and not _origin_matches_host(
                origin_hdr, host_header, request.url.scheme
            ):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin request blocked."},
                )

        if lan_mode and request.url.path.startswith("/api/"):
            exempt = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
            if request.url.path not in exempt:
                token = request.cookies.get(SESSION_COOKIE_NAME)
                if not _verify_session(token):
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Desk PIN authentication required."},
                    )
        return await call_next(request)

    # ---------------- Health & Auth ----------------
    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "lan_mode": lan_mode}

    @app.get("/api/auth/status")
    def api_auth_status(request: Request) -> dict[str, Any]:
        if not lan_mode:
            return {"lan_mode": False, "authenticated": True}
        token = request.cookies.get(SESSION_COOKIE_NAME)
        return {"lan_mode": True, "authenticated": _verify_session(token)}

    @app.post("/api/auth/login")
    def api_auth_login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
        if not lan_mode:
            return {"ok": True}
        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        attempts = [t for t in failed_logins[client_ip] if now - t < LOGIN_WINDOW_SECONDS]
        failed_logins[client_ip] = attempts
        if len(attempts) >= MAX_LOGIN_ATTEMPTS:
            raise HTTPException(status_code=429, detail="Too many failed PIN attempts. Wait 5 minutes.")

        expected = _current_pin()
        if not expected or not hmac.compare_digest(payload.pin.strip(), expected):
            failed_logins[client_ip].append(now)
            raise HTTPException(status_code=401, detail="Incorrect Desk PIN.")

        failed_logins[client_ip].clear()
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=_issue_session(),
            httponly=True,
            samesite="lax",
            max_age=SESSION_TTL_SECONDS,
        )
        return {"ok": True}

    @app.post("/api/auth/logout")
    def api_auth_logout(request: Request, response: Response) -> dict[str, Any]:
        _revoke_session(request.cookies.get(SESSION_COOKIE_NAME))
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    # ---------------- Status & Activity ----------------
    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        cfg, cfg_err = _safe_get_config()
        secrets = load_secrets()
        summary = store.get_status_summary()
        bt = cfg["batch_trigger"]
        soffice = find_libreoffice(cfg["intake_and_conversion"].get("libreoffice_custom_path", ""))
        return {
            **summary,
            "worker": dict(worker_state),
            "last_poll": store.kv_get("last_poll_state"),
            "batch_trigger_count": bt["batch_trigger_count"],
            "max_wait_minutes": bt["max_wait_minutes"],
            "lan_mode": lan_mode,
            "config_health": {
                "imap_configured": secrets.has_valid_imap(),
                "llm_configured": secrets.has_any_llm_key(),
                "allowed_senders_count": len(cfg["filtering"]["allowed_senders"]),
                "libreoffice_available": bool(soffice),
                "config_error": cfg_err,
            },
        }

    @app.get("/api/activity")
    def api_activity(limit: int = 80) -> dict[str, Any]:
        return {"items": store.list_activity(limit=limit)}

    # ---------------- Stories ----------------
    @app.get("/api/stories")
    def api_list_stories(
        view: str = "inbox",
        date: str | None = None,
        q: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        items = store.list_stories(view=view, day_date=date, search=q, limit=limit)
        return {"items": items, "count": len(items)}

    @app.get("/api/stories/{story_id}")
    def api_get_story(story_id: str) -> dict[str, Any]:
        detail = store.get_story_detail(story_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        detail["clean_cms_text"] = build_clean_cms_text(detail)
        return detail

    @app.patch("/api/stories/{story_id}")
    def api_patch_story(story_id: str, payload: StoryPatchPayload) -> dict[str, Any]:
        try:
            updated = store.update_story_manual(
                story_id,
                headline=payload.headline,
                subhead=payload.subhead,
                body_paragraphs=payload.body_paragraphs,
                statistics=payload.statistics,
                flags=payload.flags,
                checked_flags=payload.checked_flags,
                raw_text=payload.raw_text,
                status=payload.status,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        updated["clean_cms_text"] = build_clean_cms_text(updated)
        return updated

    @app.delete("/api/stories/{story_id}")
    def api_delete_story(story_id: str) -> dict[str, Any]:
        if not store.delete_story(story_id):
            raise HTTPException(status_code=404, detail="Story not found.")
        return {"ok": True, "deleted_id": story_id}

    @app.post("/api/stories/{story_id}/reedit")
    def api_reedit_story(story_id: str, payload: ReeditPayload) -> dict[str, Any]:
        def _do_reedit() -> dict[str, Any]:
            cfg, cfg_err = _safe_get_config()
            if cfg_err:
                raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")
            secrets = load_secrets()
            res = reedit_single_story(
                story_id,
                config=cfg,
                secrets=secrets,
                store=store,
                extra_instruction=payload.instruction,
                transport=llm_transport,
            )
            if not res.get("ok"):
                raise HTTPException(status_code=400, detail=res.get("error", "Re-edit failed."))
            story = res["story"]
            story["clean_cms_text"] = build_clean_cms_text(story)
            return story

        return _run_worker("editing", _do_reedit)

    @app.post("/api/stories/upload")
    async def api_upload_pr(
        files: list[UploadFile] = File(default=[]),
        raw_text: str = Form(default=""),
        subject: str = Form(default=""),
        sender: str = Form(default="manual-upload@desk.local"),
        single_story: bool = Form(default=False),
    ) -> dict[str, Any]:
        file_tuples: list[tuple[str, bytes]] = []
        for uf in files:
            data = await uf.read()
            if data:
                file_tuples.append((uf.filename or "upload.bin", data))
        if not file_tuples and not raw_text.strip():
            raise HTTPException(status_code=400, detail="Provide at least one file or pasted press release text.")

        cfg, cfg_err = _safe_get_config()
        if cfg_err:
            raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")

        def _do_ingest() -> dict[str, Any]:
            res = ingest_uploaded_pr(
                files=file_tuples,
                raw_text=raw_text,
                subject=subject,
                sender=sender,
                single_story=single_story,
                config=cfg,
                store=store,
            )
            story = store.get_story_detail(res["story_id"]) if res.get("story_id") else None
            return {**res, "story": story}

        return await run_in_threadpool(_do_ingest)

    # ---------------- Exports & Blobs ----------------
    @app.get("/api/stories/{story_id}/export/docx")
    def api_export_docx(story_id: str) -> Response:
        detail = store.get_story_detail(story_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        slug = safe_slug(detail.get("headline") or detail.get("subject") or story_id, max_len=55, fallback=story_id)
        raw = build_newsroom_docx_bytes(detail, detail.get("related_stories"))
        return Response(
            content=raw,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": _content_disposition("attachment", f"{slug}.docx")},
        )

    @app.get("/api/stories/{story_id}/export/zip")
    def api_export_zip(story_id: str) -> Response:
        detail = store.get_story_detail(story_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        slug = safe_slug(detail.get("headline") or detail.get("subject") or story_id, max_len=55, fallback=story_id)
        raw = build_story_zip_bytes(detail, detail.get("attachments", []), detail.get("related_stories"))
        return Response(
            content=raw,
            media_type="application/zip",
            headers={"Content-Disposition": _content_disposition("attachment", f"{slug}.zip")},
        )

    @app.get("/api/blobs/{sha256}")
    def api_get_blob(sha256: str) -> FileResponse:
        att = store.find_attachment_by_sha(sha256)
        if att is None:
            raise HTTPException(status_code=404, detail="Attachment not found.")
        blob_path = find_blob_path(sha256)
        if blob_path is None:
            raise HTTPException(status_code=404, detail="Blob file missing.")
        disp_type = "inline" if att["role"] == "photo" else "attachment"
        return FileResponse(
            path=str(blob_path),
            media_type=att["mime_type"],
            headers={
                "Content-Disposition": _content_disposition(disp_type, att["original_filename"]),
                "Cache-Control": "private, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # ---------------- Manual Pipeline Actions ----------------
    @app.post("/api/actions/fetch")
    def api_action_fetch() -> dict[str, Any]:
        def _do_fetch() -> dict[str, Any]:
            cfg, cfg_err = _safe_get_config()
            if cfg_err:
                raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")
            secrets = load_secrets()
            return run_cycle(
                config=cfg,
                secrets=secrets,
                store=store,
                skip_fetch=False,
                force_flush=False,
                transport=llm_transport,
            )

        return _run_worker("fetching", _do_fetch)

    @app.post("/api/actions/flush")
    def api_action_flush() -> dict[str, Any]:
        def _do_flush() -> dict[str, Any]:
            cfg, cfg_err = _safe_get_config()
            if cfg_err:
                raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")
            secrets = load_secrets()
            return run_pending_batches_if_triggered(
                config=cfg,
                secrets=secrets,
                store=store,
                force_flush=True,
                transport=llm_transport,
            )

        return _run_worker("editing", _do_flush)

    # ---------------- Settings ----------------
    @app.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        cfg, cfg_err = _safe_get_config()
        secrets = load_secrets()
        paths = get_paths()
        sg_path = paths.style_guide_file
        style_guide = sg_path.read_text(encoding="utf-8") if sg_path.is_file() else ""
        soffice = find_libreoffice(cfg["intake_and_conversion"].get("libreoffice_custom_path", ""))
        return {
            "config": cfg,
            "secrets": mask_secrets_summary(secrets),
            "style_guide": style_guide,
            "diagnostics": {
                "libreoffice_path": soffice or "",
                "config_source": cfg_mgr.describe_source(),
                "config_error": cfg_err,
                "style_guide_source": "state/style_guide.md (override)" if paths.state_style_guide_file.is_file() else "style_guide.md (default)",
                "lan_mode": lan_mode,
            },
        }

    @app.put("/api/settings")
    def api_put_settings(payload: SettingsUpdatePayload) -> dict[str, Any]:
        current_sec = load_secrets()
        clean_secret_updates: dict[str, str] = {}
        pin_changed = False

        if payload.secrets is not None:
            # Only write keys explicitly provided (non-None); empty string clears optional keys like DESK_PIN
            clean_secret_updates = {k: v for k, v in payload.secrets.items() if v is not None}
            if current_sec.email_password and "EMAIL_PASSWORD" not in clean_secret_updates:
                new_host = clean_secret_updates.get("IMAP_HOST", current_sec.imap_host).strip()
                try:
                    new_port = int(clean_secret_updates.get("IMAP_PORT", str(current_sec.imap_port)) or current_sec.imap_port)
                except ValueError:
                    new_port = current_sec.imap_port
                new_email = clean_secret_updates.get("EMAIL_ADDRESS", current_sec.email_address).strip()
                new_ssl = (
                    str(clean_secret_updates["IMAP_SSL_VERIFY"]).strip().lower() not in ("0", "false", "no")
                    if "IMAP_SSL_VERIFY" in clean_secret_updates
                    else current_sec.imap_ssl_verify
                )
                target_changed = (
                    new_host.lower() != current_sec.imap_host.lower()
                    or new_port != current_sec.imap_port
                    or new_email.lower() != current_sec.email_address.lower()
                    or (current_sec.imap_ssl_verify and not new_ssl)
                )
                if target_changed:
                    raise HTTPException(
                        status_code=400,
                        detail="Re-enter the mailbox password when changing IMAP host, port, email address, or disabling SSL verification.",
                    )
            if "DESK_PIN" in clean_secret_updates:
                pin_changed = clean_secret_updates["DESK_PIN"].strip() != current_sec.desk_pin

        if payload.config is not None:
            try:
                save_config(payload.config)
                cfg_mgr.invalidate()
            except ConfigError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if clean_secret_updates:
            update_env_secrets(clean_secret_updates)
            if pin_changed and lan_mode:
                _revoke_all_sessions()

        if payload.style_guide is not None:
            target_sg = get_paths().state_style_guide_file
            atomic_write_text(target_sg, payload.style_guide.rstrip() + "\n")

        store.log_activity("SETTINGS_SAVED", "Updated desk settings via Web UI")
        return api_get_settings()

    @app.post("/api/settings/test-imap")
    def api_test_imap(payload: TestImapPayload) -> dict[str, Any]:
        current = load_secrets()
        cfg, _ = _safe_get_config()
        test_host = (payload.imap_host if payload.imap_host is not None else current.imap_host).strip()
        test_port = int(payload.imap_port if payload.imap_port is not None else current.imap_port)
        test_email = (payload.email_address if payload.email_address is not None else current.email_address).strip()
        test_ssl = payload.imap_ssl_verify if payload.imap_ssl_verify is not None else current.imap_ssl_verify

        same_target = (
            test_host.lower() == current.imap_host.lower()
            and test_port == current.imap_port
            and test_email.lower() == current.email_address.lower()
            and test_ssl == current.imap_ssl_verify
        )
        if payload.email_password:
            test_pw = payload.email_password.strip()
        elif same_target:
            test_pw = current.email_password
        else:
            raise HTTPException(
                status_code=400,
                detail="Enter the mailbox password when testing a different IMAP host, port, email address, or SSL setting.",
            )

        test_sec = Secrets(
            imap_host=test_host,
            imap_port=test_port,
            email_address=test_email,
            email_password=test_pw,
            imap_ssl_verify=test_ssl,
            gemini_api_key=current.gemini_api_key,
            openrouter_api_key=current.openrouter_api_key,
            desk_pin=current.desk_pin,
        )
        folder = payload.imap_folder or cfg["mailbox"]["imap_folder"]
        ok, message = test_imap_connection(test_sec, imap_folder=folder)
        return {"ok": ok, "message": message}

    # ---------------- Static Zero-Build Frontend ----------------
    if (WEB_DIR / "js").is_dir():
        app.mount("/js", StaticFiles(directory=str(WEB_DIR / "js")), name="web-js")

    @app.get("/styles.css")
    def serve_styles() -> FileResponse:
        return FileResponse(str(WEB_DIR / "styles.css"), media_type="text/css")

    @app.get("/favicon.svg")
    def serve_favicon() -> FileResponse:
        return FileResponse(
            str(WEB_DIR / "favicon.svg"),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/")
    def serve_index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"), media_type="text/html")

    return app
