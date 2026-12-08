# OpenDesk_Subbing — Executive Overview & Feature Guide

> **Document Purpose:** High-level executive summary and operational feature guide for the **OpenDesk_Subbing** open-source newsroom Press Release (PR) collection, deduplication, Free-Tier AI copy-editing, and CMS packaging pipeline.
> **Companion Document:** See [`TECHNICAL_ARCHITECTURE.md`](./TECHNICAL_ARCHITECTURE.md) for module specifications, SQLite schemas, exact algorithms, and configuration schemas.

---

## 1. Executive Summary

Newsrooms receive dozens of press releases every day across English and UTF-8 Bengali in mixed formats (`.docx`, legacy `.doc`, `.pdf`, `.rtf`, `.odt`, plain email bodies, and high-resolution `.jpg`/`.jpeg`/`.png` event photos). Manual downloading, sorting photos, spotting duplicate forwards from multiple colleagues, translating Bengali releases, and stripping PR puffery consumes hours of sub-editor time—while naive AI scripts burn through token budgets, mix up attachments across stories, and hit Free-Tier API rate walls.

**OpenDesk_Subbing** solves the entire pre-CMS desk workflow in **one lightweight, cross-platform standalone Python pipeline** (no Docker required, zero external database servers, only `python-docx` and `pymupdf` beyond Python's standard library).

### End-to-End Newsroom Workflow
1. **Filtered Read-Only Mail Collection:** Polls the PR inbox via `BODY.PEEK` (never altering unread flags or moving inbox emails), accepting mails strictly from configured `allowed_senders` while blocking `blocked_senders`, `blocked_domains`, and `blocked_subject_keywords` (including inspecting inner `Fwd:` headers).
2. **Strict Per-PR Isolation & Format Conversion:** Downloads each qualifying email into its own isolated container, filters out tiny email-signature logos (`< 15 KB` or `< 250×250 px`), converts `.doc`/`.rtf`/`.odt` files via headless LibreOffice, and selects **one primary text version per email (always prioritising English over Bengali)** while quarantining Bijoy-only or scanned-image PDFs alongside their photos in `workspace/needs_check/`.
3. **Multi-Layer Duplicate & Same-Event Detection (`0` Tokens):** Catches exact re-forwards, cross-format duplicates (`A.docx` vs `C.pdf`, rescuing any new attached photos!), and rewritten same-event PRs (`A.docx` vs `B.docx`, routing `B` to `needs_check/` and stamping a high-visibility **`CAUTION` banner above the headline in `A`'s `.docx`**).
4. **Smart Batch Accumulation (`X = 5` or `45 min` Timeout):** Waits until **`5` validated, unique PRs** accumulate in `workspace/unedited/` (or **`45 minutes`** elapse since the oldest waiting PR arrived, hot-reloadable in `config.json`) before calling the AI.
5. **Free-Tier Single-Shot AI Editing:** Sends **1 stateless API request per batch** to Google Gemini Free Tier or OpenRouter Free Tier (with automatic `429` quota failover), translating/editing all stories into **British English** with `<statistics>` and `TO CHECK` verification flags.
6. **Human-Ready CMS Packaging:** Outputs a numbered, headline-named folder per story (`workspace/ready_for_cms/YYYY-MM-DD/001_<Headline_Slug>/`) containing the formatted `.docx`, a pure story-only `_clean.txt` for instant CMS pasting, the exact unedited press photos for the photo desk, and a `source/` subfolder with traceable email context. Human editors review the copy, edit the photo themselves, and upload to the CMS.

---

## 2. Minimising Token Consumption & Maximising Free-Tier APIs

Free-tier LLM providers (Google AI Studio Gemini Free Tier and OpenRouter Free Models) enforce two strict ceilings:
- **TPM (Tokens Per Minute):** Typically `250,000` input tokens/minute.
- **RPD (Requests Per Day) & RPM (Requests Per Minute):** Often **far stricter than token limits**—ranging from `5–15 RPM` and **`20 to 250 RPD`** per model/key.

If an automation wastes **5–6 API requests** per batch inside a multi-turn coding-agent loop, a strict 20 RPD free-tier cap runs dry after just **3–4 batches (~20–30 PRs)**. OpenDesk_Subbing minimises **both** token volume and request count simultaneously.

### 2.1 Why Stateless Single-Shot Batching Saves ~86% Tokens & 80% Requests

All mechanical work (file extraction before the LLM, `.docx` assembly after the LLM) is deterministic Python. Invoking a general coding agent subprocess in the background forces the LLM to spend 4 extra turns calling bash/read/write tools while re-sending `4,000+` tokens of coding tool schemas (`grep`, `glob`, `edit`, `bash`) on every turn.

Instead, `OpenDesk_Subbing` runs Python before and after, making **exactly 1 plain-text HTTPS POST per batch**:

| Metric (1 Batch of 5–8 PRs) | Naive 1-by-1 Agent Loop | Multi-Turn Agent CLI Loop | **OpenDesk_Subbing Single-Shot Batch** | Net Reduction |
| :--- | :--- | :--- | :--- | :--- |
| **Coding Tool Schemas Sent** | ~96,000 tokens | ~20,000 tokens (5 turns) | **`0` tokens** | **100% eliminated** |
| **Repeated Chat History Overhead** | Snowballs every PR | Re-sent 4 times | **`0` tokens (stateless 1-turn)** | **100% eliminated** |
| **Gross Input Tokens (8 PRs)** | ~450,000+ tokens | ~50,700 tokens | **~6,800 tokens** (`~2k` styleguide + `~4.8k` PRs) | **~86% vs CLI / ~98% vs 1-by-1** |
| **Output Format Overhead** | JSON-escaped tool strings | JSON-escaped tool strings | **Raw plain UTF-8 text** (`<<<OUT_START>>>`) | **~15% fewer output tokens** |
| **API Requests Consumed (RPD)** | ~24 requests | **5–6 requests** | **1 single request** | **80%–83% fewer requests** |
| **Daily Capacity on Strict 20 RPD Cap** | ~6 PRs/day | ~25–30 PRs/day | **100–160 PRs/day at $0.00 cost** | **5x Free-Tier throughput** |

*(Note: Manual interactive `/edit-prs` inside OpenCode TUI remains 100% supported whenever an editor wants interactive terminal editing by hand.)*

---

### 2.2 Six `0`-Token Local Pre-Processing Optimisations

Before a single character ever touches a Free-Tier API, Python executes six local token-saving filters:

1. **English-First Attachment Selection (Saves 66%–75% on Multi-File Agency Mails):**
   PR agencies frequently attach an English `.docx`, a Bangla Unicode `.docx`, a `.pdf`, and a Bijoy `.doc` of the **exact same press release** in one email. Python inspects all attachments locally, selects **only the single best English text version** (falling back to UTF-8 Bengali only when no English version exists), and archives the redundant siblings directly into `source/`.
2. **Binary & Visual Stripping (`python-docx` + `pymupdf`):**
   Never sends raw PDFs or `.docx` binaries to multimodal LLM endpoints. Extracts only clean text and pipe-delimited `.docx`/HTML table rows (`Col 1 | Col 2`) plus reading-order `.pdf` text blocks, stripping company logos, embedded bitmaps, watermarks, and scanned signatures (`0` vision tokens).
3. **Forwarded Chain, Disclaimer & Repeated Footer Trimmer:**
   Automatically strips `---------- Forwarded message ---------` metadata blocks, boilerplate email confidentiality disclaimers, and corporate letterhead headers/footers repeated across pages 2..N of multi-page PDFs.
4. **Pre-LLM Quarantine of Unusable Files (`0` Wasted Error Tokens):**
   Bijoy-only files, password-locked PDFs, corrupted files, and scanned image-only PDFs (`< 15` selectable words) are caught in Python and routed straight to `workspace/needs_check/` without burning API tokens.
5. **Batch Accumulator (`X = 5`, `45m` Timeout):**
   Amortises the `~2,000`-token `style_guide.md` system prompt across **5 to 8 stories at once** rather than paying the system-prompt tax on every single email arrival.
6. **Dual-Provider Free-Tier Failover (Google Gemini $\leftrightarrow$ OpenRouter):**
   Steps smoothly from `gemini-2.5-flash` $\rightarrow$ `gemini-2.5-flash-lite` (separate Google free quota buckets) $\rightarrow$ OpenRouter Free Tier (`OPENROUTER_API_KEY`) on `HTTP 429` limits—plus `65s` RPM pacing between multi-slice backlogs and partial-batch self-healing.

---

## 3. Deduplication, Repetition Handling & Same-Event Caution System

Real newsroom inboxes face complex repetition patterns when multiple reporters/editors forward PRs. Simple filename checks or raw file hashes miss cross-format and rewritten duplicates.

`state/archive_ledger.db` (SQLite WAL) runs a **4-Gate Deduplication Ladder** at **`0` LLM tokens**:

### Gate 1 & Gate 2: Email-Level Identity (`UIDVALIDITY:UID` + `Message-ID`)
- Uses `BODY.PEEK[HEADER]` to inspect `UID` and `Message-ID` before downloading heavy attachments.
- Already-seen emails are skipped in `< 5 ms` with zero attachment download bandwidth.

### Gate 3: Exact Binary / Normalized Text Match (`SHA-256`)
- If Editor X and Editor Y both forward the exact same `.docx` file, its SHA-256 hash matches instantly in `archive_ledger.db` $\rightarrow$ skipped (`0` tokens), while rescuing any new attached photos.

### Gate 4A: Cross-Format Repetition (`A.docx` vs `C.pdf` — Same PR, Different File Format)
- **The Corner Case:** User X sends `A.docx` (text only). Later, User Y sends `C.pdf` (same PR text, plus embedded images/logos, page numbers, and attached `.jpg` event photos). Raw SHA-256 hashes do not match.
- **How OpenDesk_Subbing Solves It:**
  1. Python strips all embedded images/page numbers, normalises text (including converting Bengali digits `০-৯` to `0-9`), and computes **4-word sliding phrase shingles**.
  2. When **Shingle Containment $\ge 85\%$**, `C.pdf` is confirmed to contain the **same PR copy** as `A.docx`.
  3. **Zero-Token Skip + Automatic Photo Rescue:** `C.pdf` is **not** sent to the LLM (`0` tokens). Instead, Python hashes any high-resolution `.jpg`/`.jpeg`/`.png` attachments in `C.pdf`'s email; if they are new (not already in `A`'s folder), Python **automatically copies those rescued photos into `A`'s PR folder**!

### Gate 4B: Re-Angled Same-Event PR (`A.docx` vs `B.docx` — Same Event, Different Angle/Wording)
- **The Corner Case:** User X sends `A.docx` (*"Prime Bank signs MoU with Toyo Auto..."*), while User Y sends `B.docx` from the partner agency's perspective (*"Toyo Auto partners with Prime Bank to expand car financing..."*). Sentence wording differs (shingle overlap `< 85%`), so `B.docx` might contain a unique quote or figure—yet publishing both blindly would create duplicate stories on the CMS.
- **How OpenDesk_Subbing Solves It (`0` LLM Tokens + Pre-Heading Caution Banner):**
  1. Python extracts **Hard Event Anchors** from every PR: Named Proper Nouns/Acronyms + Exact Figures/Amounts + Canonical Dates.
  2. When **Anchor Overlap $\ge 55\%$** (with $\ge 2$ shared named entities) within a 3-day window, `B.docx` is flagged as a **Related Same-Event PR**.
  3. **Automatic Editorial Action:**
     - `A.docx` proceeds as the primary story (`001_Prime_Bank_signs_MoU_with_Toyo_Auto/`).
     - `B.docx` (along with its photos and email context) is **never auto-merged or discarded**—it is routed straight to `workspace/needs_check/YYYY-MM-DD/RELATED_TO_001_<B_Slug>/` (`0` LLM tokens spent on `B`).
     - **Pre-Heading Caution Banner in `A`'s `.docx`:** Right **above the Headline** at the top of Page 1 in `A`'s `<Headline>.docx`, Python injects a crimson callout box alerting the sub-editor where `B.docx` is parked so they can check it for extra quotes/angles before CMS upload.
     - **Works Retroactively Too:** If `A` was *already* edited hours earlier and is sitting in `ready_for_cms/`, `apply_retroactive_caution_to_packaged_pr()` upserts the crimson `CAUTION` banner in place at the top of Page 1 in `A`'s `.docx` (`< 50 ms`, `0` tokens) so human edits made to `A`'s headline or body are preserved, and drops `00_CAUTION_RELATED_PR_IN_NEEDS_CHECK.txt` at `A`'s folder root (even if Word currently has the `.docx` locked). Meanwhile, `<Headline>_clean.txt` stays pure story copy.

---

## 4. Clutter-Free Traceability at Scale & Foolproof Archiving

### 4.1 Zero Confusion Even at 50–100+ PRs/Day
- **Sequential Daily Ticket IDs (`001`, `002`, ... / `PR-YYYYMMDD-001`):** Every PR accepted on a given day gets a sequential prefix (`ready_for_cms/2026-12-04/001_.../`). Any related item parked in `needs_check/` uses that exact matching number (`RELATED_TO_001_...`).
- **Clean Root Folder, Tucked-Away `source/` Subfolder:** Opening `001_<Headline>/` shows only what editors need:
  1. `<Headline>.docx` *(Review doc: Pre-heading Caution if any + Headline + Body + Key Statistics + TO CHECK flags with `Nirmala UI` Bengali script)*
  2. `<Headline>_clean.txt` *(Clean CMS paste file: Headline + Body only)*
  3. `photo_01_...jpg` *(Exact unedited press photos from this PR only)*
  4. `00_EMAIL_BODY_NOTE.txt` *(Created at root **only** if the sender wrote meaningful caption/instruction notes in the email body)*
  5. `source/` *(Holds `00_EMAIL_CONTEXT.txt` with sender, subject, timestamp, Ticket ID, full raw email body, plus all original unedited attachments)*

### 4.2 Deletion-Proof Permanent Archiving
- **Read-Only Inbox (`BODY.PEEK`):** The shared PR mailbox is never modified—unread states remain intact for human staff.
- **Permanent SQLite Memory (`state/archive_ledger.db`):** Because all 4 deduplication fingerprints live inside `state/archive_ledger.db` (~300 KB per year), **dragging finished folders to `uploaded_to_cms/` or deleting old folders from disk never causes previously processed emails or duplicate PRs to be downloaded again.**
