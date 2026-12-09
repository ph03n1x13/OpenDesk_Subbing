# OpenDesk Subbing

OpenDesk is a local newsroom sub-editing desk for press releases. It polls a press mailbox read-only over IMAP (or accepts uploaded files and `.zip` bundles in the browser), filters and deduplicates incoming releases locally at zero token cost, edits English and UTF-8 Bengali copy into British English house style through Gemini or OpenRouter, and gives sub-editors a calm two-pane workspace for verification and CMS export.

![OpenDesk split-pane workspace comparing original source and edited copy](docs/screenshots/desk-split.png)

## Contents

- [Why OpenDesk](#why-opendesk)
- [Quickstart](#quickstart)
- [How a Story Moves Through the Desk](#how-a-story-moves-through-the-desk)
- [Using the Web Desk](#using-the-web-desk)
- [Sharing on a Newsroom LAN](#sharing-on-a-newsroom-lan)
- [Configuration](#configuration)
- [Command-Line Reference](#command-line-reference)
- [Project Layout](#project-layout)
- [Diagnostics & Testing](#diagnostics--testing)
- [Licence](#licence)

---

## Why OpenDesk

Press mailboxes in busy newsrooms are noisy: agencies send the same release three times in `.docx`, `.pdf`, and inline HTML; reporters forward bilingual packages with eight attachments; legacy `.doc` files arrive in non-Unicode Bijoy fonts; and promotional copy buries actual figures three pages down. OpenDesk handles the mechanical triage locally while keeping editorial judgement with the human desk:

- **Shared-inbox safe:** Fetches mail with read-only IMAP `BODY.PEEK[]` by default so shared press inboxes stay unread for other beats and shifts.
- **Guardrails over guesswork:** Never invents quotes, dates, designations, or context, and never silently reconciles conflicting numbers. Missing 5W1H details, uncertain Bengali proper-noun spellings, missing right of reply, and buried hard-news angles are surfaced as checkable `To Check` items.
- **Zero-token local triage:** Document conversion, boilerplate stripping, English-first attachment selection, Bijoy/scanned-PDF quarantine, and four-gate deduplication all run locally before a single API token is spent.
- **Local-first, zero build chain:** One Python entry point (`run_pipeline.py`), one SQLite database (`state/desk.db`), content-addressed attachment storage (`blobs/`), and plain browser ES modules (`web/`) with no Node toolchain, cloud database, or external queue (webfont presets load from Google Fonts when online and fall back cleanly to local system fonts offline).

---

## Quickstart

### Prerequisites

- **Python 3.10+** on Linux, macOS, or Windows
- A **[Google Gemini](https://aistudio.google.com/)** and/or **[OpenRouter](https://openrouter.ai/)** API key (free tiers work out of the box)
- *Optional:* **[LibreOffice](https://www.libreoffice.org/)** (`soffice` on `PATH`) if your desk receives legacy `.doc`, `.rtf`, or `.odt` files — `.docx`, `.pdf`, and `.txt` work natively without it

### 1. Bootstrap the environment

```bash
python3 run_pipeline.py --setup
```

`--setup` creates `.venv`, installs dependencies from [`requirements.txt`](requirements.txt), and copies [`.env.example`](.env.example) to `.env` and [`config.example.json`](config.example.json) to `config.json` (with `0600` owner-only permissions on Linux and macOS).

### 2. Launch the Web Desk

```bash
python3 run_pipeline.py
```

This starts the local server and opens `http://127.0.0.1:8765` in your browser. Even if you run it with system `python3`, the launcher automatically re-executes inside `.venv`.

### 3. Finish setup in the browser

Click **Settings** in the top bar:

1. Open **AI & Batching** and paste a Gemini and/or OpenRouter API key.
2. *(Optional)* Open **Mail & Filters** to connect your IMAP inbox, add whitelisted sender addresses, and click **Test Connection**.
3. If you want to try the desk before connecting email, click **Upload PR** in the top bar and drop a `.docx`, `.pdf`, `.zip`, or raw text directly.

---

## How a Story Moves Through the Desk

Every press release follows five ordered stages from arrival to publication:

### 1. Intake: Read-Only Mail Polling or Manual Upload

- **Automatic IMAP polling:** Polls the configured folder every `180` seconds (configurable) over SSL using `BODY.PEEK[]`. Messages are screened against your sender whitelist, sender/domain blacklists, and blocked subject keywords (`invoice`, `quotation`, `rate card`, `unsubscribe`). When `inspect_forwarded_headers` is enabled, emails forwarded by your own reporters or editors are checked properly rather than blindly rejected or misattributed.
- **Browser upload:** **Upload PR** accepts `.docx`, `.doc`, `.pdf`, `.txt`, `.rtf`, `.odt`, press photos (`.jpg`, `.jpeg`, `.png`, `.webp`), `.zip` archives, or pasted English / UTF-8 Bengali copy. Multi-file drops and `.zip` bundles automatically split into individual stories unless *Combine all selected files into one story* is ticked.

### 2. Local Extraction, English-First Selection & Quarantine

- **Text & table extraction:** Converts legacy `.doc` / `.rtf` / `.odt` files via headless LibreOffice when available, then extracts paragraphs and pipe-formatted tables from `.docx`, `.pdf`, and `.txt`. Forwarded email headers, legal confidentiality footers, and repeated PDF page headers/footers are stripped locally to cut input token noise.
- **Photo filtering:** Discards tiny email signatures, logos, icons, and banners (`< 15 KB`, `< 250×250 px`, or matching skip keywords) while saving full-resolution press photos into `blobs/`.
- **English-first priority:** When a single email attaches multiple versions of the same release — for example `Release_EN.docx`, `Release_BN.docx`, and `Release.pdf` — OpenDesk picks the clean English document so the story is edited once, falling back to UTF-8 Bengali only when no usable English version exists.
- **Quarantine (`NEEDS_CHECK`):** Scanned image-only PDFs (`< 15` words), legacy non-Unicode **Bijoy ANSI** files (`SutonnyMJ` or garbled ANSI glyph maps), broken PDF font encodings, and oversized booklets (`> 15,000` words) are routed directly to the **Check** tab with all original files and photos intact. Editors can paste recovered Unicode text into the inline recovery box and send the story back into the editing queue.

### 3. Four-Gate Local Deduplication & Photo Rescue

Before entering the AI queue, every story passes four local, zero-token checks:

| Gate | What it checks | Outcome |
| :--- | :--- | :--- |
| **Gates 1–3** | IMAP UID, RFC `Message-ID`, and exact `SHA-256` hash | Drops exact re-deliveries immediately (`0` tokens). |
| **Gate 4A** | **4-word shingle containment ≥ 85%** over a 30-day window | Catches the same PR re-sent in another format (e.g. `.pdf` after `.docx`). Skips re-editing (`0` tokens) while **rescuing any new high-res photos** onto the existing story. |
| **Gate 4B** | **Event-anchor overlap ≥ 55%** over a 3-day window (English & Bengali entities, calendar dates, and normalised `০–৯` / `0–9` figures) | Detects follow-up or agency-re-angled releases covering the same event. Parks the new release unedited as `RELATED` (`0` tokens), links it to the primary story for side-by-side comparison, and lets editors promote it to the edit queue if distinct. |

### 4. Batched Sub-Editing & Model Failover

- **Batch triggers:** Queued releases wait until any trigger fires:
  - Queue reaches `batch_trigger_count` (default `5` stories),
  - Oldest queued story reaches `max_wait_minutes` (default `45` minutes),
  - A scheduled `daily_flush_times` slot arrives (default `17:00` and `21:30`), or
  - An editor clicks **Edit Queue** in the UI (or runs `--flush-now`).
- **Word-budget slicing:** Large queues are packed into whole-story slices capped at `max_prs_per_llm_call` (`8`) and `max_words_per_llm_call` (`5,500` words), isolating long releases (`≥ 3,000` words) into solo calls.
- **Structured JSON output:** Uses native structured output schemas (`responseJsonSchema` on Gemini, `json_schema` with `json_object` fallback on OpenRouter) so every story returns typed `headline`, `subhead`, `body_paragraphs`, `statistics`, and `to_check` fields governed by [`style_guide.md`](style_guide.md).
- **Provider failover:** Walks your configured `model_chain` in order, retrying transient errors and failing over from Gemini to OpenRouter on HTTP `429` or `5xx` responses, with exponential backoff persisted in SQLite.

### 5. Editorial Review & Export

Edited stories land in the desk as `READY` (also appearing under **Check** whenever unchecked `To Check` flags remain). Sub-editors polish copy inline, compare against raw source or related releases, tick off verification flags, and export clean text or newsroom packages.

---

## Using the Web Desk

### Story Queues & Workspace Tabs

The left rail organises stories into four views — **Inbox** (active `QUEUED`, `READY`, and `NEEDS_CHECK` items), **Ready**, **Check** (quarantined files, parked `RELATED` releases, and `READY` stories with open editorial flags), and **Done** (`PUBLISHED`) — alongside full-text search and date filters (**All**, **Today**, **7 days**).

Opening a story provides three workspace tabs:

- **Edit Copy:** Autosaving headline, optional subhead, and body paragraphs; sender email notes (surfaced automatically when an email body includes captions or embargo notes alongside an attachment); **Key Statistics**; checkable **To Check** flags; and single-story **Re-edit** with custom instructions (for example, *"Tighten to 180 words and lead with the tariff decision"*).
- **Split: Source | Edited:** Side-by-side verification against the original extracted text, or one-click side-by-side comparison against a linked `RELATED` same-event press release.
- **Photos & Source:** High-resolution press photo gallery (including photos rescued from duplicate emails) with full-screen lightbox preview and individual downloads, plus original source documents.

![OpenDesk Edit Copy view in Obsidian Dark with Editorial Serif typography](docs/screenshots/desk-dark-serif.png)

### Exporting Stories

- **Copy for CMS** (`Ctrl/Cmd + Shift + C`): Copies clean plain-text headline, subhead, and body paragraphs with any stray markdown stripped.
- **`.docx`**: Generates an in-memory A4 sub-desk document (`Times New Roman` for Latin copy and `Nirmala UI` for inline Bengali script runs) containing desk metadata, any related-story caution notice, headline, subhead, body copy, key statistics, and `To Check` items.
- **`.zip`**: Packages the styled `.docx`, clean `.txt`, metadata summary, rescued press photos, and original source attachments into a single download.

### Appearance & Reading Comfort

Every browser can customise its own reading environment under **Settings -> Appearance** (or toggle light/dark modes from the top bar):

- **6 colour schemes:** *Paper Light*, *Warm Newsprint*, *Cool Studio*, *Obsidian Dark*, *Midnight Slate*, and *High Contrast*.
- **5 font presets:** *IBM Plex Sans* (default), *Editorial Serif* (`Newsreader`), *Source Sans 3*, *Wire Mono* (`IBM Plex Mono`), and *System Native*, each paired with Bengali script fallbacks.
- **Typography & density:** Copy size (`14–22px` with proportional UI scaling), line spacing (`1.45–2.15`), letter spacing, layout spacing (*Compact*, *Comfortable*, *Spacious*), and reading line width (`60ch`, `70ch`, `84ch`, `Full`).

![OpenDesk Appearance settings with live preview, colour schemes, and typography controls](docs/screenshots/settings-appearance.png)

### Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `/` | Focus story search |
| `j` / `k` *(or `↓` / `↑` in story rail)* | Move to next / previous story |
| `Ctrl/Cmd + S` | Save current story edits immediately |
| `Ctrl/Cmd + Shift + C` | Copy clean text for CMS |
| `Esc` | Close active dialog or mobile story drawer |

---

## Sharing on a Newsroom LAN

By default, OpenDesk binds strictly to `127.0.0.1:8765`. To share one desk instance across computers on a local newsroom network:

```bash
python3 run_pipeline.py --lan
```

In `--lan` mode, OpenDesk:

1. Binds `0.0.0.0:8765` and prints the detected LAN URL in the terminal.
2. Requires a shared **Desk PIN** before loading stories or API routes. Set `DESK_PIN` in `.env` (or under **Settings -> AI & Batching**) for a persistent PIN, or leave it blank to auto-generate a random 6-digit PIN each session.
3. Issues `HttpOnly`, `SameSite=Lax` session cookies (12-hour TTL), rate-limits failed PIN entries (`10` attempts per `5` minutes per IP), and validates `Host` and `Origin` headers on mutating requests.
4. Masks passwords, API keys, and `DESK_PIN` in all API responses so stored credentials cannot be extracted from an unlocked browser tab.

---

## Configuration

Core mailbox, filter, batching, API key, and style-guide settings can be managed from **Settings** inside the Web Desk, while advanced thresholds can be tuned in `config.json`.

### 1. Secrets (`.env`)

Created from [`.env.example`](.env.example). Never committed to git.

| Variable | Purpose |
| :--- | :--- |
| `IMAP_HOST` / `IMAP_PORT` | IMAP server hostname and SSL port (default `imap.gmail.com` / `993`). |
| `EMAIL_ADDRESS` | Press mailbox address. |
| `EMAIL_PASSWORD` | Mailbox password (for Gmail / Google Workspace, use a 16-character Google App Password). |
| `IMAP_SSL_VERIFY` | Verify TLS certificates (`1` by default; set `0` only for self-signed internal mail servers). |
| `GEMINI_API_KEY` | Google AI Studio / Gemini API key. |
| `OPENROUTER_API_KEY` | OpenRouter API key (used as primary or automatic HTTP `429` failover). |
| `DESK_PIN` | Optional persistent PIN for `--lan` mode (auto-generated per session when blank). |

### 2. Pipeline Rules (`config.json`)

Created from [`config.example.json`](config.example.json) and validated on startup and save:

| Section | Key controls |
| :--- | :--- |
| `mailbox` | `poll_interval_seconds` (`180`), `lookback_days` (`5`), `imap_folder` (`INBOX`), `leave_untouched_in_inbox` (`true`), `optional_move_to_folder`. |
| `filtering` | `allowed_senders` whitelist, `blocked_senders`, `blocked_domains`, `blocked_subject_keywords`, and `inspect_forwarded_headers` (`true`). |
| `intake_and_conversion` | `prioritise_english` (`true`), inline email-body fallback, sender note word threshold, supported extensions, minimum photo dimensions (`15 KB`, `250×250 px`), attachment skip keywords, and optional `libreoffice_custom_path`. |
| `deduplication` | 4-word shingle threshold (`0.85`, 30-day lookback), same-event anchor threshold (`0.55`, 3-day lookback), and `rescue_new_photos_from_duplicates` (`true`). |
| `batch_trigger` | `batch_trigger_count` (`5`), `max_wait_minutes` (`45`), `daily_flush_times` (`17:00`, `21:30`), per-call PR/word budgets (`8` PRs / `5,500` words), solo threshold (`3,000` words), single-PR ceiling (`15,000` words), and inter-call cooldown (`65s`). |
| `llm_providers` | Request timeout, temperature (`0.1`), `max_output_tokens`, retries per model, and ordered `model_chain` across `gemini` and `openrouter`. |

### 3. Editorial House Style (`style_guide.md`)

[`style_guide.md`](style_guide.md) defines the default British English and Bangladesh newsroom rules:

- Inverted-pyramid structure, plain neutral tone, sentence-case headlines, and stripped corporate puffery.
- Numerals for figures, `"per cent"` in running copy, and exact `Tk` / `crore` / `lakh` formatting (`Tk5,000 crore`) without silent unit conversion.
- Faithful UTF-8 Bengali -> British English translation, keeping uncertain personal or local organisation names paired with their original Bengali script inside `to_check`.
- Mandatory `to_check` flags for conflicting totals, missing calendar dates or venues, missing right of reply, and buried hard-news angles (`HIDDEN HARD-NEWS ANGLE:`).

When you edit the stylebook under **Settings -> Style Guide**, OpenDesk saves your changes to `state/style_guide.md` (gitignored) so local house rules survive `git pull` updates cleanly, with a one-click reset back to the repository default.

---

## Command-Line Reference

```text
python3 run_pipeline.py [MODE] [OPTIONS]
```

| Command | Description |
| :--- | :--- |
| `python3 run_pipeline.py` | Start the local Web Desk (`http://127.0.0.1:8765`) with background IMAP polling and batch editing. |
| `python3 run_pipeline.py --setup` | Create `.venv`, install Python dependencies, and bootstrap `.env` and `config.json`. |
| `python3 run_pipeline.py --lan` | Bind `0.0.0.0:8765` for newsroom LAN access behind a shared Desk PIN. |
| `python3 run_pipeline.py --port 9000 --no-open` | Run on a custom port without opening a browser tab automatically. |
| `python3 run_pipeline.py --no-fetch` | Disable IMAP polling (manual uploads and local queue editing only). Combine with `--serve`, `--once`, or `--flush-now`. |
| `python3 run_pipeline.py --once` | Run one headless IMAP fetch + conditional batch check and exit (suitable for `cron` or Task Scheduler). |
| `python3 run_pipeline.py --flush-now` | Fetch mail and immediately sub-edit all queued press releases regardless of batch thresholds. |
| `python3 run_pipeline.py --status` | Print queue counts, today's duplicates skipped, and estimated input/output token usage. |
| `python3 run_pipeline.py --doctor` | Check Python dependencies, LibreOffice availability, `.env` permissions, API keys, and `config.json` health. |

> **Safe concurrent execution:** Headless commands (`--once`, `--flush-now`) coordinate with a running Web Desk server through cross-process lockfiles (`state/desk.lock` and `state/ingest.lock`), so overlapping runs skip cleanly without double-fetching or double-billing.

---

## Project Layout

```text
OpenDesk_Subbing/
├── run_pipeline.py              # Single-command launcher, setup bootstrapper & CLI
├── style_guide.md               # Default British English newsroom stylebook
├── config.example.json          # Template pipeline configuration
├── .env.example                 # Template environment secrets
├── requirements.txt             # Python dependencies
├── pipeline/
│   ├── config.py                # .env loader, secret masking & config.json validation
│   ├── intake.py                # Intake facade & shared story ingestion helpers
│   ├── intake_imap.py           # Read-only IMAP polling (BODY.PEEK) & sender filtering
│   ├── intake_upload.py         # Browser file, multi-PR .zip & pasted-text ingestion
│   ├── extractor.py             # .docx/.pdf/.txt/.doc extraction, cleaning & health checks
│   ├── dedup.py                 # 0-token 4-word shingle & event-anchor deduplication math
│   ├── store.py                 # SQLite WAL store, dedup evaluation & photo rescue
│   ├── store_schema.py          # SQLite schema & migrations
│   ├── llm_client.py            # Structured-JSON Gemini & OpenRouter batch client
│   ├── scheduler.py             # Batch triggers, word-budget slicer, backoff & re-edit
│   ├── export_docx.py           # In-memory A4 newsroom .docx, CMS text & .zip builder
│   ├── web.py                   # FastAPI app factory, security middleware & static routes
│   ├── web_runtime.py           # Worker locking, LAN PIN sessions & background poller
│   ├── web_routes.py            # REST endpoints for auth, stories, exports & settings
│   └── utils.py                 # Paths, atomic file I/O, SHA-256 blobs & structured logs
├── web/
│   ├── index.html               # Single-page desk shell & flash-free theme bootstrap
│   ├── styles.css               # Tokenised stylesheet (6 colour schemes, 3 densities)
│   ├── favicon.svg              # OpenDesk monogram icon
│   └── js/                      # Vanilla ES modules (no build step)
├── tests/                       # Offline unit & end-to-end user-journey test suite
├── state/                       # Runtime data (gitignored): desk.db, logs, style override
└── blobs/                       # Runtime content-addressed attachments & photos (gitignored)
```

---

## Diagnostics & Testing

### Check your setup

```bash
python3 run_pipeline.py --doctor
python3 run_pipeline.py --status
```

If `--doctor` reports LibreOffice as missing and your newsroom receives legacy `.doc`, `.rtf`, or `.odt` attachments, install it once on the host machine:

- **Ubuntu / Debian:** `sudo apt install libreoffice-writer`
- **macOS:** `brew install --cask libreoffice`
- **Windows:** `winget install TheDocumentFoundation.LibreOffice` (or set `libreoffice_custom_path` in `config.json`)

### Run the test suite

All unit and end-to-end tests run offline against temporary directories and mocked IMAP/LLM transports:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

---

## Licence

Released under the [MIT Licence](LICENSE).
