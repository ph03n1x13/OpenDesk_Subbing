# OpenDesk_Subbing — Agent Operational Rules (`AGENTS.md`)

Open-source newsroom automation desk for collecting press releases over IMAP (or manual web upload), deduplicating cross-format & re-angled PRs (`0` LLM tokens), batch-editing into **British English** via Structured JSON Outputs, and reviewing/exporting stories in a local Web Desk (`state/desk.db` + `blobs/` + `web/`).

## Key Reference Documents
- `README.md` — Quickstart, CLI commands, and operator guide.
- `PROJECT_EXECUTIVE_OVERVIEW.md` — Token economics, Free-Tier quota optimisation, and deduplication features.
- `TECHNICAL_ARCHITECTURE.md` — Module design, SQLite schema, and REST API overview.
- `style_guide.md` — Mandatory British English & Bengali translation newsroom stylebook.

## Strict Operational Rules
1. **Secrets & Privacy:** Never read, print, commit, or expose values inside `.env` or personal email addresses inside `config.json`. Only `.env.example` and `config.example.json` are tracked in Git. API endpoints must never echo raw passwords, API keys, or `DESK_PIN`.
2. **Zero-Token Binary Parsing:** Never open raw `.docx`, `.doc`, or `.pdf` files directly with LLM `read` tools. Always run `run_pipeline.py` (`python3` on Linux/macOS, `python` on Windows).
3. **Editorial Accuracy:** All edited copy must be in **British English** (`organisation`, `programme`, `per cent`, `Tk5,000 crore`) with zero fabrication and zero silent fixes of inconsistent figures/dates.
4. **Cross-Platform Safety (Linux, macOS & Windows):** Use `pathlib.Path` exclusively, pass `encoding="utf-8"` on all file I/O, and keep terminal `stdout` strictly ASCII-safe.
5. **Frontend Security:** Never interpolate untrusted PR copy, subjects, or filenames into `innerHTML`; build DOM nodes with `textContent`.
