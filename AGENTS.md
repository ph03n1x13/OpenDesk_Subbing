# OpenDesk_Subbing — Agent Rules

See `README.md` for architecture/CLI and `style_guide.md` for British English editorial rules.

1. **Secrets & privacy:** Never read, print, commit, or expose `.env` or personal emails in `config.json`. API responses must never return raw passwords, API keys, or `DESK_PIN`.
2. **Binary documents:** Never read raw `.docx`, `.doc`, or `.pdf` files directly with LLM file tools; use `pipeline/extractor.py` or `run_pipeline.py`.
3. **Editorial accuracy:** Output British English (`organisation`, `programme`, `per cent`, `Tk5,000 crore`) with zero fabrication and zero silent fixes of inconsistent figures or dates.
4. **Cross-platform safety:** Use `pathlib.Path`, `encoding="utf-8"` on all file I/O, and ASCII-safe terminal `stdout`.
5. **Frontend XSS safety:** Never interpolate untrusted PR copy, subjects, or filenames into `innerHTML`; use `textContent`.
