---
description: Interactively edit queued PR bundles in workspace/unedited/ using OpenCode + style_guide.md
agent: build
---

Run an interactive human-in-the-loop editing pass over queued PR bundles in `workspace/unedited/`:

1. **Stage next batch locally (`0` LLM tokens on file parsing):**
   - Run `python3 run_pipeline.py --stage-manual` (Linux/macOS) or `python run_pipeline.py --stage-manual` (Windows).
   - This acquires `state/pipeline.lock` and writes a 30-minute manual staging claim (`state/manual_edit.claim`) so background cron or `--daemon` cycles skip automated batching until `--commit-manual` finishes.
   - If output says `STATUS: NO_PENDING_FILES`, report that `workspace/unedited/` is empty and stop.
   - If output says `STATUS: NO_VALID_FILES_IN_BATCH`, warn that all queued bundles were missing `primary_extracted.txt` and were moved to `NEEDS_CHECK`, and stop.
   - If output says `STATUS: LOCK_BUSY`, wait a few seconds for the active cron/`--daemon` cycle to release `state/pipeline.lock` and retry once.
2. **Load styleguide & staged batch in parallel:**
   - Call `read` on `style_guide.md` and `state/.staging/batch_in.txt` in parallel.
3. **Interactive Editorial Triage (Hidden Hard-News Radar):**
   - If any PR in `state/.staging/batch_in.txt` buries major public-interest news, documented allegations, or regulatory action inside ceremonial framing, call the `question` tool once so the human editor picks the lead angle.
4. **Draft British English Copy into `state/.staging/batch_out.txt`:**
   - Follow `style_guide.md` strictly (British English, `<statistics>`, `TO CHECK / MISSING DATA & FLAGS` with `[বাংলা]` for uncertain Bengali transliterations).
   - Write all stories in **one `write` call** to `state/.staging/batch_out.txt` using matching delimiters:
     ```text
     <<<OUT_START | id: 01 | ticket: PR-YYYYMMDD-001>>>
     [Headline]

     [Edited British English story + <statistics> + TO CHECK / MISSING DATA & FLAGS]
     <<<OUT_END | id: 01>>>
     ```
5. **Assemble Story Folders Atomically:**
   - Run `python3 run_pipeline.py --commit-manual` (Linux/macOS) or `python run_pipeline.py --commit-manual` (Windows) to build `<Headline>.docx`, `<Headline>_clean.txt`, pair unedited photos in `workspace/ready_for_cms/`, and update `state/archive_ledger.db`.
   - Report packaged story folders concisely.
