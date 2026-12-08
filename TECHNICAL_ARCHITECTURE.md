# OpenDesk_Subbing — Detailed Technical Architecture

> **Document Purpose:** Authoritative engineering specification for maintaining, auditing, and extending **OpenDesk_Subbing**.
> **Companion Document:** See [`PROJECT_EXECUTIVE_OVERVIEW.md`](./PROJECT_EXECUTIVE_OVERVIEW.md) for executive summary, token economics, and newsroom workflow.

---

## 1. System Architecture & Module Map

`OpenDesk_Subbing` is a **standalone, cross-platform Python 3.10+ application** (Linux, macOS, Windows) with zero Docker requirement and zero external database servers. Only two third-party Python libraries are used (`python-docx` and `pymupdf`); IMAP, SQLite WAL, SHA-256 / `blake2b` hashing, process locking, cron scheduling, and HTTPS REST calls rely exclusively on Python's standard library.

### 1.1 Repository & Runtime Tree

```text
OpenDesk_Subbing/
├── .env                                # Private secrets ONLY (gitignored; created by --setup)
├── .env.example                        # Committed template for .env
├── config.json                         # Live newsroom rules (gitignored; hot-reloaded every cycle)
├── config.example.json                 # Committed configuration template (X=5, 45m, Gemini+OpenRouter)
├── requirements.txt                    # python-docx>=1.1.0, pymupdf>=1.24.0
├── style_guide.md                      # Mandatory British English & Bengali translation stylebook
├── AGENTS.md                           # Agent safety & privacy rules for OpenCode / AI assistants
├── README.md                           # Crisp operator & quickstart guide
├── PROJECT_EXECUTIVE_OVERVIEW.md       # Executive summary, Free-Tier math & feature guide
├── TECHNICAL_ARCHITECTURE.md           # This technical specification
├── LICENSE                             # MIT License
├── run_pipeline.py                     # Single CLI entry point (--setup, --once, --daemon, --flush-now...)
│
├── pipeline/
│   ├── __init__.py
│   ├── utils.py                        # pathlib paths, ASCII stdout, UTF-8 rotating log, ProcessLock
│   ├── config_loader.py                # .env secrets + fail-closed ConfigManager (daemon keeps last-known-good)
│   ├── ledger.py                       # SQLite WAL archive_ledger.db + 4-gate dedup & photo rescue
│   ├── converter_extractor.py          # LibreOffice .doc/.rtf/.odt->.docx, text/table extractor, EN picker
│   ├── mail_intake.py                  # Read-only IMAP BODY.PEEK header gate, logo filter, bundle builder
│   ├── export_docx.py                  # Newsroom A4 .docx builder (Pre-heading Caution + Stats + Flags)
│   ├── llm_client.py                   # Stateless 1-shot Gemini & OpenRouter REST client + 429 failover
│   ├── packager.py                     # <<<OUT_START>>> parser, atomic folder builder, retro caution rebuild
│   └── batch_scheduler.py              # X=5 count + 45m timeout + daily flush slicer & manual hooks
│
├── .opencode/commands/
│   ├── setup.md                        # /setup slash command
│   ├── edit-prs.md                     # /edit-prs interactive TUI editing fallback
│   ├── pr-flush.md                     # /pr-flush immediate queue flush
│   └── pr-status.md                    # /pr-status live queue & Free-Tier quota check
│
├── tests/
│   ├── harness.py                      # Offline PipelineHarness, FakeIMAPMailbox, FakeLLMTransport & doc factories
│   ├── test_e2e_cujs.py                # End-to-end newsroom CUJ tests via PipelineHarness
│   ├── test_pipeline.py                # Integration tests (extractors, LibreOffice, packaging, CLI, lock)
│   ├── test_config_loader.py           # .env parsing, strict config validation & hot-reload tests
│   ├── test_converter_extractor.py     # TXT/PDF/DOCX/HTML extractors & Bijoy font detection tests
│   ├── test_export_docx.py             # TO CHECK parsing, markdown stripping & subhead styling tests
│   ├── test_ledger.py                  # Bottom-k shingle, event anchor & SQLite ledger tests
│   ├── test_llm_client.py              # Provider auth headers, error classification & prompt budget tests
│   ├── test_mail_intake.py             # Forwarded headers, RFC 2047 commas, CID & batched IMAP tests
│   └── test_scheduler_and_lock.py      # Batch slicing, abort backoff, manual claim & OS lock tests
│
├── state/                              # Gitignored runtime state
│   ├── archive_ledger.db               # Permanent SQLite WAL database (~300 KB/year)
│   ├── pipeline.lock                   # Cross-process PID + OS advisory lockfile (`flock`/`msvcrt`)
│   ├── manual_edit.claim               # Ephemeral 30m claim pausing automated batches during `/edit-prs`
│   ├── llm_backoff.json                # Exponential retry backoff after HTTP abort failures
│   └── .staging/                       # Ephemeral batch_in.txt, batch_manifest.json, batch_out.txt
│
├── logs/                               # Gitignored UTF-8 rotating audit logs (5 MB x 5)
│   └── pipeline.log
│
└── workspace/                          # Gitignored working data (skeleton .gitkeep tracked)
    ├── .staging_mail/                  # Atomic per-email download & conversion scratchpad
    ├── unedited/                       # Validated, unique PR bundles awaiting batch trigger
    ├── ready_for_cms/                  # Human output queue: YYYY-MM-DD/<NNN_Headline_Slug>/
    ├── needs_check/                    # Quarantine queue: Bijoy-only, scanned PDFs, RELATED_TO_<NNN>
    └── uploaded_to_cms/                # Archive drop-folder for editors after CMS upload
```

---

## 2. Entry Point & Scheduling Model (`run_pipeline.py`)

### 2.1 Zero-Friction `.venv` Bootstrap
- `--setup` uses **only Python stdlib** so it runs on a fresh OS install: creates `.venv`, installs `requirements.txt`, copies `.env.example` $\rightarrow$ `.env` and `config.example.json` $\rightarrow$ `config.json` (without overwriting existing files), and runs `--doctor`.
- Every runtime command (`--once`, `--daemon`, `--flush-now`, `--status`) calls `ensure_venv_for_runtime()`, automatically re-executing inside `.venv/bin/python` (POSIX) or `.venv\Scripts\python.exe` (Windows) if invoked from system Python.

### 2.2 Cron / Task Scheduler (`--once`) vs. Daemon (`--daemon`)
- Both modes execute the exact same `execute_single_cycle()` unit guarded by `ProcessLock` (`state/pipeline.lock`).
- **Recommended Production Mode (`--install-cron` $\rightarrow$ `--once` every 3 minutes):**
  - Eliminates stale IMAP SSL sockets (`EOF` drops), frees 100% of RAM between ticks, and survives OS reboots automatically.
  - Because `queued_at` timestamps are persisted in SQLite (`pr_records.queued_at`), stateless 3-minute `--once` invocations still accurately enforce the `45-minute` wait timeout!
  - If an LLM batch takes > 3 minutes, the next cron tick detects the live PID in `state/pipeline.lock` and exits cleanly (`0` overlap).

---

## 3. SQLite WAL Schema & State Machine (`pipeline/ledger.py`)

`state/archive_ledger.db` enables `PRAGMA journal_mode=WAL` and `PRAGMA foreign_keys=ON`.

### 3.1 Tables
1. **`daily_counters(day_date PRIMARY KEY, last_seq)`**: Atomically issues sequential per-day IDs (`PR-20261204-001`, `seq_num = 1`).
2. **`seen_emails(id, imap_key UNIQUE, message_id, sender, forwarded_from, subject, received_at, disposition, pr_ticket_id, created_at)`**: Enforces Gate 1 (`imap_key`) and Gate 2 (`Message-ID`).
3. **`pr_records(ticket_id PRIMARY KEY, day_date, seq_num, status, sender, subject, primary_filename, detected_language, word_count, file_sha256, norm_text_sha256, shingles_json, anchors_json, unedited_dir, output_dir, output_docx_path, caution_notes_json, retry_count, queued_at, packaged_at)`**: Tracks every PR bundle from `READY_FOR_BATCH` $\rightarrow$ `PACKAGED` (or `NEEDS_CHECK`), storing shingles, event anchors, and exact `.docx` paths for retroactive caution updates.
4. **`pr_images(id, ticket_id, image_sha256, saved_filename, UNIQUE(ticket_id, image_sha256))`**: Prevents duplicate photos within a story and powers cross-email photo rescue.
5. **`llm_batches(batch_id PRIMARY KEY, provider, model, pr_count, input_words, est_input_tok, est_output_tok, http_status, duration_ms, created_at)`**: Tracks Free-Tier request & token usage.

### 3.2 Lifecycle Flow
```text
IMAP Batched Header Peek (UID BODY.PEEK[HEADER], 50 UIDs/call)
  ├── Seen UID / Message-ID? ──────────────────────► Skip (<5 ms, 0 bytes downloaded)
  ├── Sender not in allowed_senders? ──────────────► Cache NON_WHITELIST (re-evaluated if sender added)
  └── Blacklisted sender / domain / subject? ──────► Record BLOCKED in seen_emails

Full MIME Fetch (BODY.PEEK[]) -> .staging_mail/<uid>/
  ├── Inner Fwd: sender/domain blacklisted? ───────► Record BLOCKED in seen_emails
  ├── Filter images via pymupdf.Pixmap (>=15KB, >=250x250px, non-logo)
  ├── Convert .doc/.rtf/.odt via headless LibreOffice + Extract text & tables
  ├── Pick 1 primary doc: EN (.docx/.txt > .doc > .pdf) > UTF-8 BN (.docx/.txt > .doc > .pdf)
  │     └── All docs Bijoy / scanned PDF / corrupt? ► Move + photos to workspace/needs_check/
  │
  ├── Gate 3 (SHA-256) or Gate 4A (4-word Shingle Containment >= 0.85) matches PR 'A'?
  │     └── Skip LLM (0 tokens) + Rescue any new photos into 'A's folder!
  │
  ├── Gate 4B (Hard Event Anchor Score >= 0.55, >=2 shared entities) matches PR 'A'?
  │     └── Park 'B' + photos in workspace/needs_check/.../RELATED_TO_<A_seq>_...
  │         + Add/Rebuild crimson Pre-Heading CAUTION banner in 'A's .docx!
  │
  └── UNIQUE PR ──► Queue isolated bundle in workspace/unedited/<ticket_id>__<slug>/

Batch Scheduler (count >= 5 OR oldest wait >= 45m OR daily_flush_times OR --flush-now)
  └── Slice <= 8 PRs / <= 5,500 words (solo slice for >= 3,000-word PRs)
        └── 1 Stateless HTTPS Call (Gemini Flash -> Flash-Lite -> OpenRouter Free)
              └── Parse <<<OUT_START>>> -> Build .docx + _clean.txt + pair photos + source/
                    └── Atomic move -> workspace/ready_for_cms/YYYY-MM-DD/<NNN_Headline>/
```

---

## 4. Key Algorithms & Formulas

### 4.1 Gate 4A — 4-Word Shingle Containment (`A.docx` vs `C.pdf`)
1. Normalise Bengali digits (`০-৯` $\rightarrow$ `0-9`), strip URLs/emails/`Page X of Y`, lowercase ASCII, strip punctuation, and split into word tokens $w_1 \dots w_n$.
2. Hash sliding 4-word windows via 64-bit `blake2b(digest_size=8)` and retain the bottom-500 sorted hashes (deterministic MinHash sketch).
3. Compute unbiased bottom-$k$ containment overlap over both sketches' common hash-space prefix $[0, \min(\text{bound}_A, \text{bound}_B)]$ against active PRs within `shingle_lookback_days`:
   $$\text{Containment}(S_{\text{new}}, S_P) = \frac{|S_{\text{new},\text{sub}} \cap S_{P,\text{sub}}|}{\min(|S_{\text{new},\text{sub}}|, |S_{P,\text{sub}}|)}$$
4. When $\ge 0.85$: `C.pdf` is skipped as a cross-format duplicate (`0` tokens), and `rescue_photos_into_existing_pr()` copies any photo with an unseen `image_sha256` directly into `P`'s `unedited/` or `ready_for_cms/` folder.

### 4.2 Gate 4B — Hard-Anchor Event Detection (`A.docx` vs `B.docx`)
1. Normalize Bengali digits to ASCII so `৫,০০০ কোটি` in a Bangla PR and `5,000 crore` in an English PR produce the identical number anchor `5000`.
2. Extract:
   - `entities`: Title-Case proper-noun spans, organisational acronyms (`MoU`, `BMU`, `PKSF`), and Bengali institutional spans preceding markers (`ব্যাংক`, `লিমিটেড`, `মন্ত্রণালয়`, `বিশ্ববিদ্যালয়`, etc.).
   - `numbers`: Multi-digit figures excluding bare current calendar years.
   - `dates`: Canonical `DD-MM` pairs across `26 November`, `November 26`, `26.11.2026`, and `২৬ নভেম্বর`.
3. Require $|E_{\text{new}} \cap E_P| \ge 2$ and let $N = \text{numbers} \cup \text{dates}$. When both PRs have at least one number or date ($N_{\text{new}} \neq \emptyset$ and $N_P \neq \emptyset$):
   $$\text{AnchorScore}(A_{\text{new}}, A_P) = 0.65 \cdot \frac{|E_{\text{new}} \cap E_P|}{\min(|E_{\text{new}}|, |E_P|)} + 0.35 \cdot \frac{|N_{\text{new}} \cap N_P|}{\min(|N_{\text{new}}|, |N_P|)}$$
   When either PR contains zero numbers and zero dates, rely strictly on stronger entity overlap:
   $$\text{AnchorScore}(A_{\text{new}}, A_P) = 0.85 \cdot \frac{|E_{\text{new}} \cap E_P|}{\min(|E_{\text{new}}|, |E_P|)}$$
4. When $\text{AnchorScore} \ge 0.55$ (and Shingle Containment $< 0.85$):
   - Parks `B` + its photos in `workspace/needs_check/YYYY-MM-DD/RELATED_TO_<NNN>_<B_Slug>/` with `00_WHY_FLAGGED.txt`.
   - Appends metadata to `A`'s `caution_notes_json`.
   - If `A` is already packaged in `ready_for_cms/`, `apply_retroactive_caution_to_packaged_pr()` opens `A`'s `.docx` and upserts the crimson `CAUTION` callout box in place at index `0` (`< 50 ms`, `0` tokens) so existing human edits are preserved, and writes `00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt` at `A`'s folder root (even if Word has the `.docx` locked). Meanwhile, `<Headline>_clean.txt` remains untouched.

### 4.3 Dual-Script OpenXML Rendering (`pipeline/export_docx.py`)
- Splits every paragraph run on `BANGLA_SPAN_RE` (`[\u0980-\u09FF\u0964\u0965\u200c\u200d]+`), assigning `Times New Roman` across `w:ascii`/`w:hAnsi`/`w:cs` for English text and `Nirmala UI` for Bengali `[বাংলা]` verification spans so Word renders crisp Bengali glyphs on both Windows and Linux LibreOffice.

---

## 5. Security, Privacy & Cross-Platform Guarantees

1. **GitHub Secret Isolation:** `.gitignore` blocks `.env*` (except `.env.example`), live `config.json` (tracking only `config.example.json`), `state/`, `logs/`, and all working PR files inside `workspace/`.
2. **Cross-Platform I/O:** 100% `pathlib.Path`, explicit `encoding="utf-8"` on all file operations, Windows-reserved character & device-name sanitization (`safe_filename` / `safe_slug` capped at `55–80` chars to avoid `MAX_PATH`), atomic `.part` file replacements, and ASCII-escaped terminal output.
