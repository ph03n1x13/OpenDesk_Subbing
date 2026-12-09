"""
pipeline/web_routes.py — FastAPI APIRouters for Auth, Stories & Settings
========================================================================
Clean route groups bound to a shared `DeskRuntime` instance.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import __version__
from .config import (
    ConfigError,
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
from .intake import MAX_ZIP_BYTES, UploadTooLargeError, ingest_uploaded_pr, test_imap_connection
from .intake_upload import UPLOAD_CHUNK_BYTES
from .scheduler import reedit_single_story, run_cycle, run_pending_batches_if_triggered
from .store_schema import StoryConflictError
from .utils import atomic_write_text, find_blob_path, get_paths, safe_slug
from .web_runtime import (
    DeskRuntime,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    _content_disposition,
)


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
    expected_revision: int | None = None


class ReeditPayload(BaseModel):
    instruction: str = ""


class SettingsUpdatePayload(BaseModel):
    config: dict[str, Any] | None = None
    secrets: dict[str, str] | None = None
    style_guide: str | None = None
    reset_style_guide: bool = False


class TestImapPayload(BaseModel):
    imap_host: str | None = None
    imap_port: int | None = None
    email_address: str | None = None
    email_password: str | None = None
    imap_ssl_verify: bool | None = None
    imap_folder: str | None = None


# ---------------------------------------------------------------------------
# 1. AUTH & HEALTH ROUTER
# ---------------------------------------------------------------------------
def build_auth_router(rt: DeskRuntime) -> APIRouter:
    router = APIRouter()

    @router.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {"ok": True, "version": __version__, "lan_mode": rt.lan_mode}

    @router.get("/api/auth/status")
    def api_auth_status(request: Request) -> dict[str, Any]:
        if not rt.lan_mode:
            return {"lan_mode": False, "authenticated": True}
        token = request.cookies.get(SESSION_COOKIE_NAME)
        return {"lan_mode": True, "authenticated": rt.verify_session(token)}

    @router.post("/api/auth/login")
    def api_auth_login(payload: LoginPayload, request: Request, response: Response) -> dict[str, Any]:
        if not rt.lan_mode:
            return {"ok": True}
        client_ip = request.client.host if request.client else "unknown"
        session_token = rt.check_pin_login(payload.pin, client_ip)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_token,
            httponly=True,
            samesite="lax",
            max_age=SESSION_TTL_SECONDS,
        )
        return {"ok": True}

    @router.post("/api/auth/logout")
    def api_auth_logout(request: Request, response: Response) -> dict[str, Any]:
        rt.revoke_session(request.cookies.get(SESSION_COOKIE_NAME))
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"ok": True}

    return router


# ---------------------------------------------------------------------------
# 2. STORIES, EXPORTS, BLOBS & PIPELINE ACTIONS ROUTER
# ---------------------------------------------------------------------------
def build_stories_router(rt: DeskRuntime) -> APIRouter:
    router = APIRouter()

    @router.get("/api/status")
    def api_status() -> dict[str, Any]:
        cfg, cfg_err = rt.safe_get_config()
        secrets = load_secrets()
        summary = rt.store.get_status_summary()
        bt = cfg["batch_trigger"]
        soffice = find_libreoffice(cfg["intake_and_conversion"].get("libreoffice_custom_path", ""))
        return {
            **summary,
            "worker": dict(rt.worker_state),
            "last_poll": rt.store.kv_get("last_poll_state"),
            "batch_trigger_count": bt["batch_trigger_count"],
            "max_wait_minutes": bt["max_wait_minutes"],
            "lan_mode": rt.lan_mode,
            "config_health": {
                "imap_configured": secrets.has_valid_imap(),
                "llm_configured": secrets.has_any_llm_key(),
                "allowed_senders_count": len(cfg["filtering"]["allowed_senders"]),
                "libreoffice_available": bool(soffice),
                "config_error": cfg_err,
            },
        }

    @router.get("/api/activity")
    def api_activity(limit: int = 80) -> dict[str, Any]:
        return {"items": rt.store.list_activity(limit=limit)}

    @router.get("/api/stories")
    def api_list_stories(
        view: str = "inbox",
        date: str | None = None,
        q: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        items = rt.store.list_stories(view=view, day_date=date, search=q, limit=limit)
        return {"items": items, "count": len(items)}

    @router.get("/api/stories/{story_id}")
    def api_get_story(story_id: str) -> dict[str, Any]:
        detail = rt.store.get_story_detail(story_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        detail["clean_cms_text"] = build_clean_cms_text(detail)
        return detail

    @router.patch("/api/stories/{story_id}", response_model=None)
    def api_patch_story(story_id: str, payload: StoryPatchPayload) -> dict[str, Any] | JSONResponse:
        try:
            updated = rt.store.update_story_manual(
                story_id,
                headline=payload.headline,
                subhead=payload.subhead,
                body_paragraphs=payload.body_paragraphs,
                statistics=payload.statistics,
                flags=payload.flags,
                checked_flags=payload.checked_flags,
                raw_text=payload.raw_text,
                status=payload.status,
                expected_revision=payload.expected_revision,
            )
        except StoryConflictError as exc:
            curr = exc.current_story
            if curr is not None:
                curr["clean_cms_text"] = build_clean_cms_text(curr)
            return JSONResponse(
                status_code=409,
                content={"detail": str(exc), "current": curr},
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        updated["clean_cms_text"] = build_clean_cms_text(updated)
        return updated

    @router.delete("/api/stories/{story_id}")
    def api_delete_story(story_id: str) -> dict[str, Any]:
        if not rt.store.delete_story(story_id):
            raise HTTPException(status_code=404, detail="Story not found.")
        return {"ok": True, "deleted_id": story_id}

    @router.post("/api/stories/{story_id}/reedit")
    def api_reedit_story(story_id: str, payload: ReeditPayload) -> dict[str, Any]:
        cfg, cfg_err = rt.safe_get_config()
        if cfg_err:
            raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")
        claimed = rt.claim_stories([story_id])
        if not claimed:
            raise HTTPException(
                status_code=409,
                detail="This story is currently being edited by an active batch; try again in a moment.",
            )
        try:
            secrets = load_secrets()
            res = reedit_single_story(
                story_id,
                config=cfg,
                secrets=secrets,
                store=rt.store,
                extra_instruction=payload.instruction,
                transport=rt.llm_transport,
            )
        finally:
            rt.release_stories(claimed)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error", "Re-edit failed."))
        story = res["story"]
        story["clean_cms_text"] = build_clean_cms_text(story)
        return story

    @router.post("/api/stories/upload")
    async def api_upload_pr(
        files: list[UploadFile] = File(default=[]),
        raw_text: str = Form(default=""),
        subject: str = Form(default=""),
        sender: str = Form(default="manual-upload@desk.local"),
        single_story: bool = Form(default=False),
    ) -> dict[str, Any]:
        max_mb = MAX_ZIP_BYTES // (1024 * 1024)
        if len(raw_text.encode("utf-8")) > MAX_ZIP_BYTES:
            raise HTTPException(status_code=413, detail=f"Upload exceeds {max_mb} MB limit.")

        file_tuples: list[tuple[str, bytes]] = []
        total_uploaded = 0
        for uf in files:
            chunks: list[bytes] = []
            try:
                while True:
                    chunk = await uf.read(UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_uploaded += len(chunk)
                    if total_uploaded > MAX_ZIP_BYTES:
                        raise HTTPException(status_code=413, detail=f"Upload exceeds {max_mb} MB limit.")
                    chunks.append(chunk)
            finally:
                await uf.close()
            data = b"".join(chunks)
            if data:
                file_tuples.append((uf.filename or "upload.bin", data))

        if not file_tuples and not raw_text.strip():
            raise HTTPException(status_code=400, detail="Provide at least one file or pasted press release text.")

        cfg, cfg_err = rt.safe_get_config()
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
                store=rt.store,
            )
            story = rt.store.get_story_detail(res["story_id"]) if res.get("story_id") else None
            return {**res, "story": story}

        try:
            return await run_in_threadpool(_do_ingest)
        except UploadTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc

    @router.get("/api/stories/{story_id}/export/docx")
    def api_export_docx(story_id: str) -> Response:
        detail = rt.store.get_story_detail(story_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        slug = safe_slug(detail.get("headline") or detail.get("subject") or story_id, max_len=55, fallback=story_id)
        raw = build_newsroom_docx_bytes(detail, detail.get("related_stories"))
        return Response(
            content=raw,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": _content_disposition("attachment", f"{slug}.docx")},
        )

    @router.get("/api/stories/{story_id}/export/zip")
    def api_export_zip(story_id: str) -> Response:
        detail = rt.store.get_story_detail(story_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Story not found.")
        slug = safe_slug(detail.get("headline") or detail.get("subject") or story_id, max_len=55, fallback=story_id)
        raw = build_story_zip_bytes(detail, detail.get("attachments", []), detail.get("related_stories"))
        return Response(
            content=raw,
            media_type="application/zip",
            headers={"Content-Disposition": _content_disposition("attachment", f"{slug}.zip")},
        )

    @router.get("/api/blobs/{sha256}")
    def api_get_blob(sha256: str) -> FileResponse:
        att = rt.store.find_attachment_by_sha(sha256)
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

    @router.post("/api/actions/fetch")
    def api_action_fetch() -> dict[str, Any]:
        def _do_fetch() -> dict[str, Any]:
            cfg, cfg_err = rt.safe_get_config()
            if cfg_err:
                raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")
            secrets = load_secrets()
            return run_cycle(
                config=cfg,
                secrets=secrets,
                store=rt.store,
                skip_fetch=False,
                force_flush=False,
                transport=rt.llm_transport,
                stop_event=rt.stop_event,
                claim_stories_fn=rt.claim_stories,
                release_stories_fn=rt.release_stories,
            )

        return rt.run_worker("fetching", _do_fetch)

    @router.post("/api/actions/flush")
    def api_action_flush() -> dict[str, Any]:
        def _do_flush() -> dict[str, Any]:
            cfg, cfg_err = rt.safe_get_config()
            if cfg_err:
                raise HTTPException(status_code=400, detail=f"Fix config.json in Settings first: {cfg_err}")
            secrets = load_secrets()
            return run_pending_batches_if_triggered(
                config=cfg,
                secrets=secrets,
                store=rt.store,
                force_flush=True,
                transport=rt.llm_transport,
                stop_event=rt.stop_event,
                claim_stories_fn=rt.claim_stories,
                release_stories_fn=rt.release_stories,
            )

        return rt.run_worker("editing", _do_flush)

    return router


# ---------------------------------------------------------------------------
# 3. SETTINGS & IMAP TEST ROUTER
# ---------------------------------------------------------------------------
def _guard_imap_target_change(current_sec: Secrets, clean_updates: dict[str, str]) -> None:
    """Block redirecting saved IMAP credentials to a new host/port/user or disabling SSL."""
    if not current_sec.email_password or "EMAIL_PASSWORD" in clean_updates:
        return
    new_host = clean_updates.get("IMAP_HOST", current_sec.imap_host).strip()
    try:
        new_port = int(clean_updates.get("IMAP_PORT", str(current_sec.imap_port)) or current_sec.imap_port)
    except ValueError:
        new_port = current_sec.imap_port
    new_email = clean_updates.get("EMAIL_ADDRESS", current_sec.email_address).strip()
    new_ssl = (
        str(clean_updates["IMAP_SSL_VERIFY"]).strip().lower() not in ("0", "false", "no")
        if "IMAP_SSL_VERIFY" in clean_updates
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


def build_settings_router(rt: DeskRuntime) -> APIRouter:
    router = APIRouter()

    @router.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        cfg, cfg_err = rt.safe_get_config()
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
                "config_source": rt.cfg_mgr.describe_source(),
                "config_error": cfg_err,
                "style_guide_source": (
                    "state/style_guide.md (override)"
                    if paths.state_style_guide_file.is_file()
                    else "style_guide.md (default)"
                ),
                "style_guide_overridden": paths.state_style_guide_file.is_file(),
                "lan_mode": rt.lan_mode,
            },
        }

    @router.put("/api/settings")
    def api_put_settings(payload: SettingsUpdatePayload) -> dict[str, Any]:
        if (
            not payload.reset_style_guide
            and payload.style_guide is not None
            and not payload.style_guide.strip()
        ):
            raise HTTPException(
                status_code=400,
                detail="Style guide cannot be empty. Use Reset to Default to restore house rules.",
            )

        current_sec = load_secrets()
        clean_secret_updates: dict[str, str] = {}
        pin_changed = False

        if payload.secrets is not None:
            clean_secret_updates = {k: v for k, v in payload.secrets.items() if v is not None}
            _guard_imap_target_change(current_sec, clean_secret_updates)
            if "DESK_PIN" in clean_secret_updates:
                pin_changed = clean_secret_updates["DESK_PIN"].strip() != current_sec.desk_pin

        if payload.config is not None:
            try:
                save_config(payload.config)
                rt.cfg_mgr.invalidate()
            except ConfigError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        if clean_secret_updates:
            update_env_secrets(clean_secret_updates)
            if pin_changed and rt.lan_mode:
                rt.revoke_all_sessions()

        target_sg = get_paths().state_style_guide_file
        if payload.reset_style_guide:
            target_sg.unlink(missing_ok=True)
        elif payload.style_guide is not None:
            atomic_write_text(target_sg, payload.style_guide.rstrip() + "\n")

        rt.store.log_activity("SETTINGS_SAVED", "Updated desk settings via Web UI")
        return api_get_settings()

    @router.post("/api/settings/test-imap")
    def api_test_imap(payload: TestImapPayload) -> dict[str, Any]:
        current = load_secrets()
        cfg, _ = rt.safe_get_config()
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

    return router
