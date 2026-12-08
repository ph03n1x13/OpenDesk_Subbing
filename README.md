# OpenDesk_Subbing

**Open-Source Newsroom Press Release Collection, Deduplication & Free-Tier AI Copy-Editing Pipeline**

`OpenDesk_Subbing` automates the repetitive intake side of a digital newsroom without sacrificing human editorial control:
1. **Collects** press releases (`.docx`, `.doc`, `.pdf`, `.txt`, `.rtf`, `.odt`, or plain email bodies) and press photos (`.jpg`, `.jpeg`, `.png`, `.webp`) from whitelisted email addresses over read-only IMAP (`BODY.PEEK`—never touches unread flags in your inbox).
2. **Isolates & Cleans** each PR with its exact unedited photos (automatically dropping tiny email signature logos and picking the **English version first** when an email attaches English + Bangla + PDF duplicates).
3. **Deduplicates at `0` LLM Tokens** across 4 gates—catching exact re-forwards, cross-format duplicates (`A.docx` vs `C.pdf`, automatically rescuing any new attached photos!), and rewritten same-event PRs (`A.docx` vs `B.docx`, parking `B` in `needs_check/` and adding a crimson **`CAUTION` banner above the headline** in `A`'s `.docx` while preserving any edits made below it and leaving `_clean.txt` untouched).
4. **Batches Smartly (`X = 5` PRs or `45m` Timeout)** into **1 stateless Free-Tier API request** (Google Gemini Free Tier + OpenRouter Free Tier failover)—cutting token usage by **~86%** and stretching daily Free-Tier request caps **5x further**.
5. **Delivers Human-Ready Story Folders** (`workspace/ready_for_cms/YYYY-MM-DD/001_<Headline>/`) containing a formatted newsroom `.docx`, a pure story-only `_clean.txt` for 1-click CMS paste, and the unedited press photos ready for your photo desk.

---

## 3-Step Quickstart

### Prerequisites
- **Python 3.10+**
- **LibreOffice** *(optional, only needed to convert legacy Word 97–2003 `.doc` / `.rtf` files; `.docx` and `.pdf` work out of the box)*
  - Ubuntu/Debian: `sudo apt install libreoffice-writer-nogui`
  - macOS: `brew install --cask libreoffice`
  - Windows: Install LibreOffice (`OpenDesk_Subbing` auto-detects `C:\Program Files\LibreOffice\...`)

### Step 1: Bootstrap in One Command
```bash
# Linux / macOS
python3 run_pipeline.py --setup

# Windows (PowerShell / CMD)
python run_pipeline.py --setup
```
*(If you use **[OpenCode](https://opencode.ai)** or another AI coding agent, simply open the folder and run `/setup`.)*

### Step 2: Add Secrets in `.env` (Gitignored)
Open `.env` and fill in your mailbox credentials plus at least one Free-Tier API key:
```ini
IMAP_HOST=imap.gmail.com
IMAP_PORT=993
EMAIL_ADDRESS=pr.inbox@example.com
EMAIL_PASSWORD=your_16_char_app_password
IMAP_SSL_VERIFY=1

GEMINI_API_KEY=your_google_ai_studio_free_key
OPENROUTER_API_KEY=optional_openrouter_free_key
```

### Step 3: Set Whitelisted Senders in `config.json` (Gitignored)
Open `config.json` and list the email addresses allowed to submit/forward PRs:
```json
"filtering": {
  "allowed_senders": [
    "editor@example.com",
    "business.desk@example.com"
  ]
}
```
Verify everything is ready:
```bash
python3 run_pipeline.py --doctor
```

---

## Everyday Commands (`run_pipeline.py`)

`run_pipeline.py` automatically finds and uses `.venv`—you do **not** need to activate `.venv` manually.

| Command | What It Does |
| :--- | :--- |
| `python3 run_pipeline.py --once` | Runs **one atomic pass**: fetches mail, deduplicates, runs AI batch if `>= 5` PRs or `45m` elapsed, and exits. *(Recommended for Cron / Task Scheduler)* |
| `python3 run_pipeline.py --install-cron` | Installs an automatic 3-minute recurring `--once` job in `crontab` (Linux/macOS) or `Task Scheduler` (Windows). |
| `python3 run_pipeline.py --uninstall-cron` | Removes the scheduled background job. |
| `python3 run_pipeline.py --daemon` | Runs continuously in the foreground (polling every `180s` until `Ctrl+C`). |
| `python3 run_pipeline.py --flush-now` | Fetches mail and **immediately edits all waiting PRs** in `unedited/` (ignores `X = 5` and `45m` timer). |
| `python3 run_pipeline.py --status` | Shows waiting PR count, wait timer, today's packaged stories, skipped duplicates, and Free-Tier API calls/tokens used today. |

*(On Windows, replace `python3` with `python`.)*

### Optional OpenCode Slash Commands
If OpenCode is installed on the machine:
- `/setup` — Bootstrap `.venv`, configs, and run diagnostics.
- `/pr-status` — Inspect live queue and today's Free-Tier API usage.
- `/pr-flush` — Force-flush all queued PRs immediately.
- `/edit-prs` — Interactively edit queued PRs inside OpenCode TUI (pauses with a prompt if a buried hard-news angle is spotted).

---

## Where Human Editors Work (`workspace/`)

```text
workspace/
├── ready_for_cms/                                    # <-- SUB-EDITORS & PHOTO DESK WORK HERE
│   └── 2026-12-04/
│       └── 001_Prime_Bank_signs_MoU_with_Toyo_Auto/
│           ├── Prime_Bank_signs_MoU_with_Toyo_Auto.docx        # Review doc (Headline, Body, Stats, TO CHECK)
│           ├── Prime_Bank_signs_MoU_with_Toyo_Auto_clean.txt   # Story-only text for instant CMS copy-paste
│           ├── 00_EMAIL_BODY_NOTE.txt                          # Shown ONLY if sender wrote captions/notes in mail
│           ├── photo_01_signing_ceremony.jpg                   # Exact unedited high-res photo(s) for this PR
│           └── source/                                         # Raw original attachments + 00_EMAIL_CONTEXT.txt
│
├── needs_check/                                      # <-- HUMAN EXCEPTION QUEUE
│   └── 2026-12-04/
│       ├── CHECK_Unreadable_or_Bijoy_PR/             # Bijoy-only / scanned image PDF + its photos + 00_WHY_FLAGGED.txt
│       └── RELATED_TO_001_Partner_Agency_PR/         # Re-angled PR of Story #001 (001's .docx gets a top CAUTION box!)
│
└── uploaded_to_cms/                                  # Drag finished folders here after uploading to your CMS
```

> **Safe Disk Cleanup:** You can move or delete old folders from `ready_for_cms/` or `uploaded_to_cms/` anytime. `state/archive_ledger.db` (~300 KB/year) permanently remembers every processed email and text fingerprint so deleted stories are **never** re-downloaded.

---

## Key `config.json` Settings Cheat Sheet

`config.json` is hot-reloaded on every cycle—edit it anytime without restarting:

- **`filtering.allowed_senders`**: Only emails from these addresses are accepted.
- **`filtering.blocked_senders` / `blocked_domains` / `blocked_subject_keywords`**: Always override whitelist (also checks inner `Fwd:` headers when `inspect_forwarded_headers: true`).
- **`intake_and_conversion.prioritise_english`**: When `true`, picks English `.docx`/`.pdf` over Bengali versions in multi-file emails.
- **`batch_trigger.batch_trigger_count`**: Number of unique PRs (`X`, default `5`) required in `workspace/unedited/` before calling the AI.
- **`batch_trigger.max_wait_minutes`**: Maximum wait (`45` minutes default) before flushing fewer than `X` PRs so late-evening stories never wait overnight.
- **`llm_providers.model_chain`**: Ordered Free-Tier model failover list (`gemini-2.5-flash` $\rightarrow$ `gemini-2.5-flash-lite` $\rightarrow$ `openrouter/free`).
- **`style_guide.md`**: Plain Markdown newsroom stylebook—edit rules anytime to adjust house style.

---

## Deeper Documentation & Tests
- **[`PROJECT_EXECUTIVE_OVERVIEW.md`](./PROJECT_EXECUTIVE_OVERVIEW.md)** — Executive summary, Free-Tier token/quota math, and 4-gate duplicate/repetition guide.
- **[`TECHNICAL_ARCHITECTURE.md`](./TECHNICAL_ARCHITECTURE.md)** — Module specs, SQLite WAL schema, shingle/anchor formulas, and state machine.
- **Run Offline Test Suite:**
  ```bash
  python3 -m unittest discover -s tests -v
  ```

## License
Released under the [MIT License](./LICENSE).
