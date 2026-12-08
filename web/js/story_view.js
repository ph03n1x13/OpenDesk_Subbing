// web/js/story_view.js — Editorial Story Workspace (XSS-safe DOM builders only)

import { api } from "./api.js";

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "className") node.className = v;
    else if (k === "textContent") node.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (v === true) {
      node.setAttribute(k, "");
    } else {
      node.setAttribute(k, String(v));
    }
  }
  for (const ch of children) {
    if (ch === null || ch === undefined || ch === false) continue;
    node.append(typeof ch === "string" ? document.createTextNode(ch) : ch);
  }
  return node;
}

function autoResize(textarea) {
  if (!textarea || textarea.offsetParent === null) return;
  textarea.style.height = "auto";
  if (textarea.scrollHeight > 0) {
    textarea.style.height = `${textarea.scrollHeight}px`;
  }
}

function formatBytes(n) {
  if (!n) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function buildCmsTextFromFields(headline, subhead, bodyText) {
  const h = (headline || "").trim();
  const s = (subhead || "").trim();
  const paras = (bodyText || "")
    .split(/\n{2,}/)
    .map((p) => p.trim())
    .filter(Boolean);
  const head = s ? `${h}\n${s}` : h;
  return [head, ...paras].filter(Boolean).join("\n\n");
}

export function renderEmptyWorkspace(container, status, { onOpenSettings, onOpenUpload }) {
  container.replaceChildren();
  const health = (status && status.config_health) || {};
  const llmReady = Boolean(health.llm_configured);

  const block = el("div", { className: "empty-block" });
  if (!llmReady) {
    block.append(
      el("h2", { textContent: "Finish desk setup" }),
      el("p", {
        textContent:
          "Add a Gemini or OpenRouter API key in Settings to start editing press releases, or connect your newsroom email inbox for automatic fetching.",
      })
    );
    const list = el("div", { className: "setup-checklist" });
    list.append(
      el(
        "div",
        { className: "setup-check-row" },
        el("span", { className: "dot dot-warn" }),
        el("span", { textContent: "Gemini or OpenRouter API key missing" })
      ),
      el(
        "div",
        { className: "setup-check-row" },
        el("span", { className: `dot ${health.imap_configured ? "dot-ok" : "dot-idle"}` }),
        el("span", {
          textContent: health.imap_configured
            ? "Email inbox (IMAP) connected"
            : "Email inbox (optional — configure in Settings for auto-fetch)",
        })
      )
    );
    block.append(
      list,
      el(
        "div",
        { className: "empty-actions" },
        el("button", { className: "btn btn-primary", type: "button", textContent: "Open Settings", onClick: onOpenSettings }),
        el("button", { className: "btn btn-secondary", type: "button", textContent: "Upload PR", onClick: onOpenUpload })
      )
    );
  } else {
    block.append(
      el("h2", { textContent: "Desk ready" }),
      el("p", {
        textContent:
          "Drop a .zip archive, press release documents (.docx, .doc, .pdf), or paste raw copy to start editing. Connect an email inbox in Settings anytime for automatic polling.",
      }),
      el(
        "div",
        { className: "empty-actions" },
        el("button", { className: "btn btn-primary", type: "button", textContent: "Upload PR", onClick: onOpenUpload }),
        el("button", { className: "btn btn-secondary", type: "button", textContent: "Open Settings", onClick: onOpenSettings })
      )
    );
  }

  container.append(el("div", { className: "workspace-empty" }, block));
}

export function renderStoryWorkspace(container, story, callbacks) {
  const {
    onStoryUpdated,
    onRefreshAll,
    onToast,
    onOpenLightbox,
    initialTab = null,
    compareRelatedId = null,
  } = callbacks;

  let activeTab =
    initialTab ||
    (story.status === "READY" || story.status === "PUBLISHED" ? "edit" : "split");
  let activeCompareId = compareRelatedId;
  let showReeditBar = false;
  let dirty = false;
  let saving = false;
  let saveTimer = null;

  let draftHeadline = story.headline || story.subject || "";
  let draftSubhead = story.subhead || "";
  let draftBody = (story.body_paragraphs || []).join("\n\n");
  let draftCheckedFlags = new Set(story.checked_flags || []);

  const photos = (story.attachments || []).filter((a) => a.role === "photo");
  const sourceDocs = (story.attachments || []).filter((a) => a.role !== "photo");
  const relatedStories = story.related_stories || [];

  let saveIndicatorEl = null;

  function setSaveIndicator(text) {
    if (saveIndicatorEl) saveIndicatorEl.textContent = text;
  }

  async function saveEditsNow() {
    if (!dirty || saving) return;
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    saving = true;
    setSaveIndicator("Saving...");
    try {
      const paras = draftBody
        .split(/\n{2,}/)
        .map((p) => p.trim())
        .filter(Boolean);
      const updated = await api.patchStory(story.id, {
        headline: draftHeadline,
        subhead: draftSubhead,
        body_paragraphs: paras,
      });
      dirty = false;
      setSaveIndicator("Saved");
      onStoryUpdated(updated, { quiet: true });
    } catch (err) {
      setSaveIndicator("Save failed");
      onToast(err.message);
    } finally {
      saving = false;
    }
  }

  function scheduleSave() {
    dirty = true;
    setSaveIndicator("Unsaved");
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveEditsNow();
    }, 900);
  }

  async function copyCleanCms() {
    if (dirty) await saveEditsNow();
    const text =
      story.status === "READY" || story.status === "PUBLISHED"
        ? buildCmsTextFromFields(draftHeadline, draftSubhead, draftBody)
        : story.raw_text || "";
    if (!text.trim()) {
      onToast("Nothing to copy yet.");
      return;
    }
    try {
      await navigator.clipboard.writeText(text.trim() + "\n");
      onToast("Copied clean copy for CMS.");
    } catch {
      onToast("Clipboard blocked by browser; select text manually.");
    }
  }

  async function togglePublished() {
    if (dirty) await saveEditsNow();
    const nextStatus = story.status === "PUBLISHED" ? "READY" : "PUBLISHED";
    try {
      const updated = await api.patchStory(story.id, { status: nextStatus });
      onToast(nextStatus === "PUBLISHED" ? "Marked published." : "Moved back to Ready.");
      onStoryUpdated(updated);
      onRefreshAll();
    } catch (err) {
      onToast(err.message);
    }
  }

  async function runReedit(instruction, btnEl) {
    if (btnEl) btnEl.disabled = true;
    try {
      const updated = await api.reeditStory(story.id, instruction);
      onToast("Story edited cleanly.");
      onStoryUpdated(updated);
      onRefreshAll();
    } catch (err) {
      onToast(err.message);
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  let currentScrollEl = null;

  function resizeEditors() {
    if (!currentScrollEl || !currentScrollEl.isConnected || currentScrollEl.offsetParent === null) return;
    currentScrollEl
      .querySelectorAll("textarea.ed-headline, textarea.ed-subhead, textarea.ed-body")
      .forEach(autoResize);
  }

  function render() {
    container.replaceChildren();

    // 1. Sticky Action Bar
    const langTag =
      story.detected_language === "bn"
        ? "BN -> EN"
        : (story.detected_language || "EN").toUpperCase();
    saveIndicatorEl = el("span", {
      className: "save-indicator",
      textContent: dirty ? "Unsaved" : story.editor_edited ? "Edited" : "Saved",
    });

    const leftMeta = el(
      "div",
      { className: "action-bar-left" },
      el("span", { className: "mono-meta", textContent: story.id }),
      el("span", { className: "meta-sep", "aria-hidden": "true", textContent: "·" }),
      el("span", { className: "mono-meta", textContent: langTag }),
      story.primary_filename
        ? el("span", { className: "meta-sep action-bar-filename-sep", "aria-hidden": "true", textContent: "·" })
        : null,
      story.primary_filename
        ? el("span", { className: "field-hint action-bar-filename", textContent: story.primary_filename })
        : null,
      el("span", { className: "meta-sep", "aria-hidden": "true", textContent: "·" }),
      saveIndicatorEl
    );

    const copyBtn = el("button", {
      className: "btn btn-primary",
      type: "button",
      textContent: "Copy for CMS",
      title: "Copy clean Headline + Body (Ctrl/Cmd+Shift+C)",
      onClick: copyCleanCms,
    });

    const pubBtn =
      story.status === "READY" || story.status === "PUBLISHED"
        ? el("button", {
            className: "btn btn-secondary",
            type: "button",
            textContent: story.status === "PUBLISHED" ? "Move to Ready" : "Mark Published",
            onClick: togglePublished,
          })
        : null;

    const reeditBtn = story.raw_text
      ? el("button", {
          className: `btn btn-secondary${showReeditBar ? " is-active" : ""}`,
          type: "button",
          textContent: story.status === "QUEUED" ? "Edit Now" : "Re-edit",
          onClick: () => {
            showReeditBar = !showReeditBar;
            render();
          },
        })
      : null;

    const docxLink =
      story.status === "READY" || story.status === "PUBLISHED"
        ? el("a", {
            className: "btn btn-ghost",
            href: api.docxUrl(story.id),
            download: "",
            textContent: ".docx",
          })
        : null;

    const zipLink = el("a", {
      className: "btn btn-ghost",
      href: api.zipUrl(story.id),
      download: "",
      textContent: ".zip",
    });

    let confirmDelete = false;
    const delBtn = el("button", {
      className: "btn btn-ghost",
      type: "button",
      textContent: "Delete",
      onClick: async () => {
        if (!confirmDelete) {
          confirmDelete = true;
          delBtn.textContent = "Confirm delete?";
          delBtn.classList.add("meta-caution");
          setTimeout(() => {
            if (confirmDelete) {
              confirmDelete = false;
              delBtn.textContent = "Delete";
              delBtn.classList.remove("meta-caution");
            }
          }, 3500);
          return;
        }
        delBtn.disabled = true;
        try {
          await api.deleteStory(story.id);
          onToast(`Deleted ${story.id}.`);
          onRefreshAll();
        } catch (err) {
          onToast(err.message);
          delBtn.disabled = false;
        }
      },
    });

    const actionBar = el(
      "div",
      { className: "story-action-bar" },
      leftMeta,
      el(
        "div",
        { className: "action-bar-right" },
        copyBtn,
        pubBtn,
        reeditBtn,
        el("span", { className: "action-sep", "aria-hidden": "true" }),
        docxLink,
        zipLink,
        delBtn
      )
    );
    container.append(actionBar);

    // 2. Inline Re-edit Bar (no modal)
    if (showReeditBar) {
      const instrInput = el("input", {
        type: "text",
        className: "input input-compact",
        placeholder: "Optional note (e.g. Lead with the Tk5,000 crore investment figure)",
      });
      const goBtn = el("button", {
        className: "btn btn-primary btn-sm",
        type: "button",
        textContent: "Run Edit",
        onClick: () => runReedit(instrInput.value.trim(), goBtn),
      });
      const cancelBtn = el("button", {
        className: "btn btn-ghost btn-sm",
        type: "button",
        textContent: "Close",
        onClick: () => {
          showReeditBar = false;
          render();
        },
      });
      container.append(el("div", { className: "reedit-bar" }, instrInput, goBtn, cancelBtn));
    }

    // 3. View Switcher Sub-bar
    const mediaCount = photos.length + sourceDocs.length;
    const subtabs = el(
      "div",
      { className: "subtabs", role: "tablist" },
      el("button", {
        className: `subtab${activeTab === "edit" ? " is-active" : ""}`,
        type: "button",
        role: "tab",
        textContent: "Edit Copy",
        onClick: () => {
          activeTab = "edit";
          activeCompareId = null;
          render();
        },
      }),
      el("button", {
        className: `subtab${activeTab === "split" ? " is-active" : ""}`,
        type: "button",
        role: "tab",
        textContent: activeCompareId ? "Split: Related PR | Edited" : "Split: Source | Edited",
        onClick: () => {
          activeTab = "split";
          render();
        },
      }),
      el("button", {
        className: `subtab${activeTab === "media" ? " is-active" : ""}`,
        type: "button",
        role: "tab",
        textContent: `Photos & Source (${mediaCount})`,
        onClick: () => {
          activeTab = "media";
          render();
        },
      })
    );

    const modelNote = story.llm_model
      ? el("span", { className: "mono-meta subbar-model", textContent: `${story.llm_provider}/${story.llm_model}` })
      : el("span", { className: "mono-meta subbar-model", textContent: story.status });
    container.append(el("div", { className: "story-subbar" }, subtabs, modelNote));

    // 4. Scrollable Content Area
    const scroll = el("div", { className: "story-scroll" });
    currentScrollEl = scroll;
    container.append(scroll);

    const banners = buildContextualBanners();

    if (activeTab === "media") {
      scroll.append(renderMediaTab(banners));
    } else if (activeTab === "split") {
      scroll.append(renderSplitTab(banners));
    } else {
      scroll.append(renderEditTab(banners));
    }

    // Auto-size textareas once mounted
    const resizeAll = () => {
      if (!scroll.isConnected || scroll.offsetParent === null) return;
      scroll.querySelectorAll("textarea.ed-headline, textarea.ed-subhead, textarea.ed-body").forEach(autoResize);
    };
    requestAnimationFrame(resizeAll);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => requestAnimationFrame(resizeAll));
    }

    const onLayoutChange = () => {
      if (!scroll.isConnected) {
        window.removeEventListener("opendesk:appearance-changed", onLayoutChange);
        window.removeEventListener("resize", onLayoutChange);
        return;
      }
      if (scroll.offsetParent === null) return;
      requestAnimationFrame(resizeAll);
    };
    window.addEventListener("opendesk:appearance-changed", onLayoutChange);
    window.addEventListener("resize", onLayoutChange);
  }

  function buildContextualBanners() {
    const nodes = [];

    // Related same-event PRs banner
    if (relatedStories.length > 0) {
      for (const rel of relatedStories) {
        const compareBtn = el("button", {
          className: "btn btn-secondary btn-sm",
          type: "button",
          textContent: "Compare side-by-side",
          onClick: () => {
            activeCompareId = rel.id;
            activeTab = "split";
            render();
          },
        });
        const promoteBtn = el("button", {
          className: "btn btn-ghost btn-sm",
          type: "button",
          textContent: "Promote to Queue",
          onClick: async () => {
            try {
              await api.patchStory(rel.id, { status: "QUEUED" });
              onToast(`Promoted ${rel.id} to edit queue.`);
              onRefreshAll();
            } catch (err) {
              onToast(err.message);
            }
          },
        });
        nodes.push(
          el(
            "div",
            { className: "banner banner-caution" },
            el(
              "div",
              { className: "banner-row" },
              el(
                "div",
                {},
                el(
                  "div",
                  { className: "banner-title-row" },
                  el("span", { className: "dot dot-caution" }),
                  el("div", {
                    className: "banner-title",
                    textContent: `Related same-event PR arrived (${rel.id})`,
                  })
                ),
                el("div", {
                  className: "banner-detail",
                  textContent: `${rel.primary_filename || rel.subject} from ${rel.sender} — ${rel.quarantine_reason || "Review before publishing."}`,
                })
              ),
              el("div", { className: "banner-actions" }, compareBtn, promoteBtn)
            )
          )
        );
      }
    }

    // NEEDS_CHECK salvage banner
    if (story.status === "NEEDS_CHECK") {
      const pasteArea = el("textarea", {
        className: "textarea",
        rows: 5,
        placeholder: "Paste clean Unicode text recovered from the Bijoy file or scanned PDF...",
      });
      const salvageBtn = el("button", {
        className: "btn btn-primary btn-sm",
        type: "button",
        textContent: "Save Text & Queue for Editing",
        onClick: async () => {
          const text = pasteArea.value.trim();
          if (text.split(/\s+/).length < 15) {
            onToast("Paste at least 15 words of readable press release text.");
            return;
          }
          salvageBtn.disabled = true;
          try {
            const updated = await api.patchStory(story.id, { raw_text: text, status: "QUEUED" });
            onToast("Recovered text saved and queued for editing.");
            onStoryUpdated(updated);
            onRefreshAll();
          } catch (err) {
            onToast(err.message);
          } finally {
            salvageBtn.disabled = false;
          }
        },
      });
      nodes.push(
        el(
          "div",
          { className: "banner banner-warn" },
          el(
            "div",
            { className: "banner-title-row" },
            el("span", { className: "dot dot-warn" }),
            el("div", { className: "banner-title", textContent: "Human check required" })
          ),
          el("div", {
            className: "banner-detail",
            textContent: story.quarantine_reason || "Document could not be extracted automatically.",
          }),
          pasteArea,
          el("div", { className: "banner-actions" }, salvageBtn)
        )
      );
    }

    // QUEUED banner
    if (story.status === "QUEUED") {
      const editNowBtn = el("button", {
        className: "btn btn-primary btn-sm",
        type: "button",
        textContent: "Edit This Now",
        onClick: () => runReedit("", editNowBtn),
      });
      nodes.push(
        el(
          "div",
          { className: "banner banner-neutral" },
          el(
            "div",
            { className: "banner-row" },
            el(
              "div",
              {},
              el("div", { className: "banner-title", textContent: "Queued for next batch edit" }),
              el("div", {
                className: "field-hint",
                textContent: `${story.word_count} words extracted from ${story.primary_filename || "email"}. Will be edited automatically on the next batch trigger, or edit immediately.`,
              })
            ),
            el("div", { className: "banner-actions" }, editNowBtn)
          )
        )
      );
    }

    return nodes;
  }

  function buildEditorFields() {
    if (story.status === "NEEDS_CHECK") {
      const nodes = [
        el("h2", { className: "story-title-static", textContent: story.subject || story.primary_filename || story.id }),
      ];
      if ((story.email_body_note || "").trim()) {
        nodes.push(
          el(
            "div",
            { className: "editorial-section" },
            el("h3", { textContent: "Email Note from Sender" }),
            el("pre", { className: "raw-text-pre", textContent: story.email_body_note })
          )
        );
      }
      return nodes;
    }

    const headlineInput = el("textarea", {
      className: "ed-headline",
      rows: 1,
      placeholder: "Headline in sentence case",
      "aria-label": "Headline",
    });
    headlineInput.value = draftHeadline;
    headlineInput.addEventListener("input", () => {
      draftHeadline = headlineInput.value;
      autoResize(headlineInput);
      scheduleSave();
    });

    const subheadInput = el("textarea", {
      className: "ed-subhead",
      rows: 1,
      placeholder: "Optional subhead",
      "aria-label": "Subhead",
    });
    subheadInput.value = draftSubhead;
    subheadInput.addEventListener("input", () => {
      draftSubhead = subheadInput.value;
      autoResize(subheadInput);
      scheduleSave();
    });

    const bodyInput = el("textarea", {
      className: "ed-body",
      rows: 10,
      placeholder:
        story.status === "QUEUED" || story.status === "NEEDS_CHECK"
          ? "No edited copy yet. Click 'Edit This Now' or inspect the Source tab."
          : "Edited British English news copy...",
      "aria-label": "Story body",
    });
    bodyInput.value = draftBody;
    bodyInput.addEventListener("input", () => {
      draftBody = bodyInput.value;
      autoResize(bodyInput);
      scheduleSave();
    });

    const headerGroup = el("div", { className: "ed-header-group" }, headlineInput, subheadInput);
    const nodes = [headerGroup, bodyInput];

    // Email body note (if present)
    if ((story.email_body_note || "").trim()) {
      nodes.push(
        el(
          "div",
          { className: "editorial-section" },
          el("h3", { textContent: "Email Note from Sender" }),
          el("pre", { className: "raw-text-pre", textContent: story.email_body_note })
        )
      );
    }

    // Key Statistics
    const stats = story.statistics || [];
    if (stats.length > 0) {
      const ul = el("ul", { className: "stats-list" });
      for (const s of stats) ul.append(el("li", { textContent: s }));
      nodes.push(el("div", { className: "editorial-section" }, el("h3", { textContent: "Key Statistics" }), ul));
    }

    // TO CHECK interactive checklist
    const flags = (story.flags || []).filter((f) => f && !f.toLowerCase().startsWith("none:"));
    if (flags.length > 0) {
      const list = el("div", { className: "flags-list" });
      flags.forEach((flagText, idx) => {
        const checked = draftCheckedFlags.has(idx);
        const cb = el("input", { type: "checkbox", checked });
        const row = el(
          "label",
          { className: `flag-item${checked ? " is-checked" : ""}` },
          cb,
          el("span", { className: "dot dot-warn flag-dot" }),
          el("span", { textContent: flagText })
        );
        cb.addEventListener("change", async () => {
          if (cb.checked) draftCheckedFlags.add(idx);
          else draftCheckedFlags.delete(idx);
          row.classList.toggle("is-checked", cb.checked);
          try {
            const updated = await api.patchStory(story.id, {
              checked_flags: Array.from(draftCheckedFlags),
            });
            onStoryUpdated(updated, { quiet: true });
          } catch (err) {
            onToast(err.message);
          }
        });
        list.append(row);
      });
      nodes.push(
        el(
          "div",
          { className: "editorial-section" },
          el("h3", { textContent: `To Check (${flags.length})` }),
          list
        )
      );
    }

    return nodes;
  }

  function renderEditTab(banners) {
    return el("div", { className: "editor-column" }, ...banners, ...buildEditorFields());
  }

  function renderSplitTab(banners) {
    const compareTarget = activeCompareId
      ? relatedStories.find((r) => r.id === activeCompareId)
      : null;

    const sourceTitle = compareTarget
      ? `Related PR: ${compareTarget.primary_filename || compareTarget.subject} (${compareTarget.id})`
      : `Original Source: ${story.primary_filename || story.subject}`;
    const sourceText = compareTarget
      ? compareTarget.raw_text || "(No text extracted)"
      : story.raw_text || "(No text extracted)";

    const resetCompareBtn = compareTarget
      ? el("button", {
          className: "btn btn-ghost btn-sm",
          type: "button",
          textContent: "Show Primary Source",
          onClick: () => {
            activeCompareId = null;
            render();
          },
        })
      : null;

    const leftPane = el(
      "div",
      { className: "split-pane split-pane-source" },
      el(
        "div",
        { className: "split-pane-header" },
        el("span", { textContent: sourceTitle }),
        resetCompareBtn || el("span", { className: "mono-meta", textContent: `${(compareTarget ? compareTarget.word_count : story.word_count) || 0}w` })
      ),
      el("pre", { className: "raw-text-pre", textContent: sourceText })
    );

    const rightPane = el("div", { className: "split-pane" }, ...banners, ...buildEditorFields());
    return el("div", { className: "split-grid" }, leftPane, rightPane);
  }

  function renderMediaTab(banners) {
    const wrap = el("div", { className: "media-container" }, ...banners);

    // Photos section
    const photoHeader = el("h3", { textContent: `Press Photos (${photos.length})` });
    if (photos.length === 0) {
      wrap.append(
        el(
          "div",
          { className: "editorial-section" },
          photoHeader,
          el("p", { className: "field-hint", textContent: "No qualifying press photos attached to this story." })
        )
      );
    } else {
      const grid = el("div", { className: "photo-grid" });
      for (const p of photos) {
        const url = api.blobUrl(p.sha256);
        const dims = p.width_px && p.height_px ? `${p.width_px}x${p.height_px}` : "";
        const meta = [dims, formatBytes(p.size_bytes), p.rescued_from ? "Rescued" : ""]
          .filter(Boolean)
          .join(" · ");

        const img = el("img", { src: url, alt: p.original_filename });
        const thumbBtn = el(
          "button",
          {
            className: "photo-thumb-btn",
            type: "button",
            onClick: () => onOpenLightbox({ url, caption: `${p.original_filename} (${meta})` }),
          },
          img
        );
        grid.append(
          el(
            "div",
            { className: "photo-tile" },
            thumbBtn,
            el(
              "div",
              { className: "photo-info" },
              el(
                "div",
                { style: "min-width:0" },
                el("div", { className: "photo-name", textContent: p.original_filename }),
                el("div", { className: "photo-sub", textContent: meta })
              ),
              el("a", {
                className: "btn btn-secondary btn-sm",
                href: url,
                download: p.original_filename,
                textContent: "Save",
              })
            )
          )
        );
      }
      wrap.append(el("div", { className: "editorial-section" }, photoHeader, grid));
    }

    // Source files section
    const srcList = el("div", { className: "source-files-list" });
    if (sourceDocs.length === 0) {
      srcList.append(
        el("div", { className: "source-file-row" }, el("span", { className: "field-hint", textContent: "Email body only (no document attachments)." }))
      );
    } else {
      for (const d of sourceDocs) {
        srcList.append(
          el(
            "div",
            { className: "source-file-row" },
            el(
              "div",
              {},
              el("div", { textContent: d.original_filename }),
              el("div", { className: "field-hint", textContent: formatBytes(d.size_bytes) })
            ),
            el("a", {
              className: "btn btn-secondary btn-sm",
              href: api.blobUrl(d.sha256),
              download: d.original_filename,
              textContent: "Download",
            })
          )
        );
      }
    }
    wrap.append(
      el(
        "div",
        { className: "editorial-section" },
        el("h3", { textContent: `Source Documents (${sourceDocs.length})` }),
        srcList
      )
    );

    return wrap;
  }

  render();

  return {
    copyCleanCms,
    saveEditsNow,
    resizeEditors,
  };
}
