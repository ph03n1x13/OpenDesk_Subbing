---
description: Bootstrap OpenDesk_Subbing (.venv, dependencies, .env & config.json templates, and health check)
agent: build
---

Set up OpenDesk_Subbing on this machine in minimal steps:

1. Check `<env>` platform and run:
   - Linux / macOS: `python3 run_pipeline.py --setup`
   - Windows: `python run_pipeline.py --setup`
2. Inspect the `--doctor` output from the command above (do NOT read `.env` directly).
3. Report concisely:
   - Whether `.venv`, `python-docx`, `pymupdf`, and LibreOffice (`soffice`) are ready.
   - Remind the user where to fill in IMAP + Free-Tier API keys (`.env`) and whitelisted sender emails (`config.json`), plus how to enable automatic scheduling (`run_pipeline.py --install-cron`).
