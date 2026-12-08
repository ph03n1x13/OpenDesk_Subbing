# OpenDesk_Subbing (v2)

Open-source newsroom press-release intake, zero-token deduplication, British English AI copy-editing, and **local Web Subbing Desk**.

## What It Does
1. **Read-Only IMAP Collection (`BODY.PEEK`)** — Polls a newsroom inbox without marking messages read; enforces sender whitelists, blacklists, and forwarded `Fwd:` header inspection.
2. **Zero-Token Extraction & Screening** — Extracts `.docx`, `.pdf`, `.txt`, and legacy `.doc`/`.rtf`/`.odt` (via optional headless LibreOffice); selects **English first** (with UTF-8 Bengali fallback); drops tiny email signature icons; quarantines Bijoy/scanned PDFs with attachments intact so sub-editors can salvage them in the UI.
3. **4-Gate Local Deduplication (`0` LLM tokens)** — Tracks IMAP UID, Message-ID, SHA-256, 4-word bottom-k shingle containment (rescuing unseen press photos from cross-format duplicates), and English/Bengali same-event anchor overlap (linking re-angled PRs live with side-by-side comparison).
4. **Structured JSON Free-Tier Editing** — Batches waiting PRs (`X=5` or `45m` timeout or daily flush slots) into 1 stateless HTTPS call using native Structured JSON Output (Google Gemini Free Tier with OpenRouter Free failover), following [`style_guide.md`](style_guide.md).
5. **Minimalist Local Web Desk** — Single-command FastAPI + SQLite (`state/desk.db`) + zero-build UI (`web/`):
   - Inbox queue with search (`/`), keyboard navigation (`j`/`k`), and Light/Dark toggle.
   - Borderless inline editor with autosave, **1-click Copy for CMS** (`Ctrl/Cmd+Shift+C`), interactive `TO CHECK` checklist, **Split Source | Edited** comparison, live **Related PR** compare banner, single-story **Re-edit**, and **Manual Upload PR**.
   - On-demand **`.docx`** (A4 dual-script `Times New Roman` + `Nirmala UI` with Caution/Stats/Flags boxes) and **`.zip`** export.
   - Browser-based **Settings** for IMAP (with live connection test), API keys, filters, and `style_guide.md`.

## Quickstart

```bash
# 1. One-step setup (creates .venv, installs dependencies, creates .env & config.json)
python3 run_pipeline.py --setup

# 2. Launch the local Web Desk (opens http://127.0.0.1:8765 automatically)
python3 run_pipeline.py
```

Configure your IMAP mailbox, whitelisted senders, and Gemini/OpenRouter API key directly in the **Settings** tab (or edit `.env` and `config.json`).

## CLI Commands

| Command | Description |
| :--- | :--- |
| `python3 run_pipeline.py` | Launch local Web Desk on `http://127.0.0.1:8765` with background polling |
| `python3 run_pipeline.py --lan` | Share on newsroom LAN (`0.0.0.0:8765`) gated by a shared Desk PIN (`DESK_PIN` in `.env` or auto-generated 6-digit PIN) |
| `python3 run_pipeline.py --port 9000 --no-open` | Custom port without auto-opening a browser tab |
| `python3 run_pipeline.py --once` | Run one headless fetch + conditional batch cycle and exit |
| `python3 run_pipeline.py --flush-now` | Fetch mail and immediately edit all queued PRs |
| `python3 run_pipeline.py --no-fetch` | Skip IMAP polling (use with `--serve`, `--once`, or `--flush-now`) |
| `python3 run_pipeline.py --status` | Print queue counts and today's Free-Tier API usage |
| `python3 run_pipeline.py --doctor` | Verify Python packages, LibreOffice, `.env`, and `config.json` |

## Testing

```bash
.venv/bin/python -m unittest discover -s tests -v
```

All unit, FastAPI REST API, LAN PIN auth, and end-to-end CUJ tests run completely offline in ~1.5s using isolated temporary workspaces.
