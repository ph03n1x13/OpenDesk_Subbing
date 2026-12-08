# OpenDesk_Subbing v2 — Executive Overview

## Problem Solved
Newsroom sub-editors receive dozens of press releases daily across `.docx`, `.pdf`, `.doc`, and forwarded emails — often duplicated across formats, re-angled by partner agencies, mixed with Bengali/English attachments, or cluttered with email signature icons.

## How v2 Solves It at Near-Zero Cost
- **Zero-Token Pre-Processing:** IMAP filtering, document conversion, English-first selection, press photo filtering, and 4-gate deduplication (exact hash, cross-format shingle containment with photo rescue, and same-event anchor linking) run 100% locally before spending a single LLM token.
- **Free-Tier Quota Efficiency:** Waiting PRs are batched (`X=5` or `45m` timeout or daily flush slots) into a single stateless HTTPS call using native Structured JSON Output, sharing the `style_guide.md` system prompt across the batch and automatically failing over from Google Gemini Free Tier to OpenRouter Free Tier on HTTP 429.
- **Editorial-Grade Local Web Desk:** Sub-editors work in a fast, minimalist browser inbox (`http://127.0.0.1:8765` or `--lan` with a shared PIN) featuring side-by-side Source vs. Edited comparison, interactive `TO CHECK` checklists, live Related PR alerts, 1-click Copy for CMS, and on-demand A4 `.docx` / `.zip` downloads — with zero cloud hosting, zero Docker, and zero Node.js setup.
