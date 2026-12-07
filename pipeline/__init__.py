"""
OpenDesk_Subbing — Automated Newsroom Press Release Collection, Deduplication & Editing Pipeline.

Package Overview:
- `utils.py`               : Cross-platform paths, ASCII-safe logging, atomic I/O, and process lock.
- `config_loader.py`       : Hot-reloaded `config.json` + private `.env` secrets loader.
- `ledger.py`              : Permanent SQLite archive ledger & 4-gate deduplication engine.
- `converter_extractor.py` : `.doc`/`.rtf`/`.odt`/`.docx`/`.pdf`/`.txt` extraction, health checks & English-first selection.
- `mail_intake.py`         : Read-only IMAP `BODY.PEEK` fetcher, sender whitelist/blacklist & photo filter.
- `export_docx.py`         : Newsroom A4 `.docx` builder (Pre-heading Caution box, Headline, Body, Stats & Flags).
- `llm_client.py`          : Stateless 1-shot Free-Tier REST client (Google Gemini + OpenRouter failover).
- `packager.py`            : Batch output parser, story folder assembler & retroactive caution updater.
- `batch_scheduler.py`     : `X`-count + wait-timeout batch trigger & backlog slicer.
"""

__version__ = "1.0.0"
