---
description: Fetch new PR emails and immediately flush all queued PRs in workspace/unedited/
agent: build
---

Trigger an immediate fetch + batch flush via `run_pipeline.py`:

1. Run `python3 run_pipeline.py --flush-now` (Linux/macOS) or `python run_pipeline.py --flush-now` (Windows).
   - If `$ARGUMENTS` contains `local` or `no-fetch`, pass `--no-fetch` as well.
2. Run `--status` afterward and summarise newly packaged folders in `workspace/ready_for_cms/` and any items routed to `workspace/needs_check/`.
