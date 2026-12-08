# OpenDesk_Subbing v2 — Technical Architecture

## Core Principles
- **SQLite Single Source of Truth (`state/desk.db`, WAL mode):** All stories, queues, dedup fingerprints, daily flush state, abort backoff, LLM usage telemetry, and activity logs live in one database. No multi-folder file shuffling or JSON sidecars.
- **Content-Addressed Blobs (`blobs/<sha[:2]>/<sha><ext>`):** Raw documents and filtered press photos are written once by SHA-256 and linked via `story_attachments`. Photo rescue from cross-format duplicates is a single SQLite insert.
- **Native Structured JSON LLM Outputs:** Both Gemini (`responseJsonSchema`) and OpenRouter (`json_schema` with automatic `json_object` fallback) return validated JSON matching `BatchEditOutput`, eliminating delimiter injection and regex/markdown parsing.
- **Zero-Build Local Web Desk (`web/`):** Modular HTML/CSS/ES modules served directly by FastAPI — single-command `python3 run_pipeline.py`, zero Node.js or Docker required.

## Module Map (`pipeline/`)
- `pipeline/utils.py` — `WorkspacePaths`, `use_workspace_root()`, `filelock`-backed `ProcessLock`, content-addressed blob helpers, atomic file I/O, ASCII-safe rotating logger.
- `pipeline/config.py` — Pydantic v2 `DeskConfig` (`extra="forbid"`), `.env` loader/updater, secret masking, hot-reloading `ConfigManager`.
- `pipeline/extractor.py` — Local extraction for `.docx` (doc-order paragraphs + tables), `.pdf` (PyMuPDF multi-column `sort=True`), `.txt` (UTF-8/cp1252), legacy `.doc`/`.rtf`/`.odt` (isolated LibreOffice), Bijoy/scanned-PDF screening, English-first selector.
- `pipeline/dedup.py` — Pure 0-token math: bottom-k aligned 4-word shingle containment and English/Bengali hard event anchors (`entities`, `numbers`, `dates`).
- `pipeline/store.py` — `DeskStore` SQLite WAL layer (`kv_state`, `daily_counters`, `seen_emails`, `stories`, `story_attachments`, `llm_batches`, `activity_log`).
- `pipeline/intake.py` — Read-only IMAP `BODY.PEEK` poller (batched header peeks, `Fwd:` inspection, PyMuPDF photo filtering) + unified `ingest_bundle()` and `ingest_uploaded_pr()`.
- `pipeline/llm_client.py` — `httpx` stateless Structured JSON client with Gemini → OpenRouter failover chain and injectable `httpx.BaseTransport` for offline testing.
- `pipeline/scheduler.py` — Batch trigger (`X` count / `Y` wait / daily flush slots), whole-PR slicer, partial-batch self-healing, `run_cycle()`, and single-story `reedit_single_story()`.
- `pipeline/export_docx.py` — In-memory A4 newsroom `.docx` generator (`Times New Roman` + `Nirmala UI` dual-script runs, live Caution/Stats/Flags boxes), clean CMS text builder, and `.zip` bundler.
- `pipeline/web.py` — FastAPI server, REST `/api/*` endpoints, optional `--lan` shared Desk PIN cookie auth with rate limiting, single-flight background poller thread, and static `web/` serving.
- `run_pipeline.py` — Single-command CLI launcher (`--serve`, `--lan`, `--port`, `--once`, `--flush-now`, `--status`, `--doctor`, `--setup`).

## REST API Surface (`/api/*`)
- `GET /api/health`, `GET /api/auth/status`, `POST /api/auth/login`, `POST /api/auth/logout`
- `GET /api/status`, `GET /api/activity`
- `GET /api/stories`, `GET /api/stories/{id}`, `PATCH /api/stories/{id}`, `POST /api/stories/{id}/reedit`, `POST /api/stories/upload`
- `GET /api/stories/{id}/export/docx`, `GET /api/stories/{id}/export/zip`, `GET /api/blobs/{sha256}`
- `POST /api/actions/fetch`, `POST /api/actions/flush`
- `GET /api/settings`, `PUT /api/settings`, `POST /api/settings/test-imap`
