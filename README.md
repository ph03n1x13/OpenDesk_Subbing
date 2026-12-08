# OpenDesk_Subbing

Local newsroom subbing desk that pulls press releases from an IMAP inbox (or manual browser upload), removes duplicates locally, edits copy into British English using Gemini or OpenRouter, and opens a web inbox for review and CMS export.

![OpenDesk Split Editorial Desk](docs/screenshots/desk-split.png)

## Quickstart

```bash
python3 run_pipeline.py --setup
python3 run_pipeline.py
```

`--setup` creates `.venv`, installs dependencies, and copies `.env.example` / `config.example.json`. Running `run_pipeline.py` opens the web desk at `http://127.0.0.1:8765`, where you can finish configuring IMAP, whitelisted senders, and API keys under **Settings**.

## Screenshots

**Dark mode with Editorial Serif (`Newsreader`) copy & inline review:**

![OpenDesk Edit Copy in Obsidian Dark with Editorial Serif](docs/screenshots/desk-dark-serif.png)

**Live Appearance customisation (6 colour schemes, 5 font presets, size & spacing controls):**

![OpenDesk Appearance Settings](docs/screenshots/settings-appearance.png)

## How it works

- **Mail & upload:** Polls IMAP read-only (`BODY.PEEK`) so shared inboxes stay unread. Filters by sender whitelist, blacklist, and forwarded `Fwd:` headers. Extracts `.docx`, `.pdf`, `.txt`, and `.doc`/`.rtf`/`.odt` (via optional LibreOffice), picking English first with UTF-8 Bengali fallback. Quarantines Bijoy/scanned PDFs with attachments intact so editors can paste recovered text in the UI.
- **Local deduplication:** Checks IMAP UID, Message-ID, SHA-256, 4-word shingle overlap (rescuing unseen photos from cross-format duplicates), and same-event entity/date/figure overlap (linking re-angled PRs side-by-side).
- **Batched editing:** Groups waiting PRs (`X=5`, 45-minute wait, or scheduled flush times) into a single structured JSON call against [`style_guide.md`](style_guide.md), failing over from Gemini to OpenRouter on HTTP 429.
- **Review, appearance & export:** Edit copy inline, compare against the original PR or related PRs side-by-side, check off `TO CHECK` flags, customise colour schemes, font families, sizing, and spacing under **Settings → Appearance**, copy clean text for the CMS (`Ctrl/Cmd+Shift+C`), or download an A4 `.docx` / `.zip` bundle on demand.

## CLI

| Command | Purpose |
| :--- | :--- |
| `python3 run_pipeline.py` | Start local web desk (`127.0.0.1:8765`) with background polling |
| `python3 run_pipeline.py --lan` | Bind `0.0.0.0:8765` behind a shared Desk PIN (`DESK_PIN` in `.env` or auto-generated) |
| `python3 run_pipeline.py --port 9000 --no-open` | Custom port without opening a browser tab |
| `python3 run_pipeline.py --once` | Run one headless fetch + conditional batch cycle and exit |
| `python3 run_pipeline.py --flush-now` | Fetch mail and edit all queued PRs immediately |
| `python3 run_pipeline.py --no-fetch` | Skip IMAP polling (combine with `--serve`, `--once`, or `--flush-now`) |
| `python3 run_pipeline.py --status` | Print queue counts and today's API usage |
| `python3 run_pipeline.py --doctor` | Check packages, LibreOffice, `.env`, and `config.json` |

## Layout

```text
run_pipeline.py   CLI entry point and server launcher
pipeline/         IMAP intake, extraction, dedup, SQLite store, LLM client, FastAPI app
web/              Static HTML/CSS/JS frontend (no Node or build step)
style_guide.md    British English newsroom style rules (UI edits save to state/style_guide.md)
state/desk.db     SQLite database (created at runtime, gitignored)
blobs/            Content-addressed attachments & photos (created at runtime, gitignored)
```

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```
