// web/js/story_view.js — Editorial Story Workspace (XSS-safe DOM builders only)

import { api } from "./api.js";
import { autoResize, copyTextToClipboard, el } from "./dom.js";
import { buildStoryBanners } from "./story_banners.js";
import { buildStoryMediaTab } from "./story_media.js";

const INLINE_MD_TOKEN_RE = /(\*\*[^*\n]+\*\*|\*(?!\s)[^*\n]+(?<!\s)\*|`[^`\n]+`)/;

function stripInlineMarkdown(text) {
  let cleaned = String(text || "").replace(/^\s*#{1,6}\s*/, "").trim();
  while (true) {
    const next = cleaned
      .split(INLINE_MD_TOKEN_RE)
      .map((tok) => {
        if (tok.startsWith("**") && tok.endsWith("**") && tok.length > 4) return tok.slice(2, -2);
        if (tok.startsWith("*") && tok.endsWith("*") && tok.length > 2) return tok.slice(1, -1);
        if (tok.startsWith("`") && tok.endsWith("`") && tok.length > 2) return tok.slice(1, -1);
        return tok;
      })
      .join("")
      .trim();
    if (next === cleaned) return next;
    cleaned = next;
  }
}

export function buildCmsTextFromFields(headline, subhead, bodyText) {
  const h = stripInlineMarkdown(headline);
  const s = stripInlineMarkdown(subhead);
  const paras = (bodyText || "")
    .split(/\n{2,}/)
    .map((p) => stripInlineMarkdown(p))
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
    onSelectStory,
    onToast,
    onOpenLightbox,
    onIdleClean = null,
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
  let pendingSave = false;
  let conflictStory = null;
  let destroyed = false;
  let rev = 0;
  let savedRev = 0;
  let saveTimer = null;
  let confirmDeleteTimer = null;
  let currentSavePromise = null;

  let draftHeadline = story.headline || story.subject || "";
  let draftSubhead = story.subhead || "";
  let draftBody = (story.body_paragraphs || []).join("\n\n");
  let draftCheckedFlags = new Set(story.checked_flags || []);
  let draftReeditInstruction = "";
  let draftSalvageText = "";

  const isCopyEditable = story.status === "READY" || story.status === "PUBLISHED";
  const photos = (story.attachments || []).filter((a) => a.role === "photo");
  const sourceDocs = (story.attachments || []).filter((a) => a.role !== "photo");
  const relatedStories = story.related_stories || [];

  let saveIndicatorEl = null;
  let activeLayoutCleanup = null;

  function setSaveIndicator(text) {
    if (saveIndicatorEl && !destroyed) saveIndicatorEl.textContent = text;
  }

  function clearSaveTimer() {
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
  }

  function hasEditorFocus() {
    const active = typeof document !== "undefined" ? document.activeElement : null;
    return Boolean(active && container.contains(active) && active.tagName === "TEXTAREA");
  }

  function handleFocusOut() {
    setTimeout(() => {
      if (!destroyed && !dirty && !saving && !pendingSave && !conflictStory && !hasEditorFocus() && onIdleClean) {
        onIdleClean();
      }
    }, 0);
  }
  container.addEventListener("focusout", handleFocusOut);

  function destroy() {
    destroyed = true;
    clearSaveTimer();
    container.removeEventListener("focusout", handleFocusOut);
    if (confirmDeleteTimer) {
      clearTimeout(confirmDeleteTimer);
      confirmDeleteTimer = null;
    }
    if (activeLayoutCleanup) {
      activeLayoutCleanup();
      activeLayoutCleanup = null;
    }
  }

  async function saveEditsNow({ interactive = false } = {}) {
    if (!isCopyEditable || destroyed) return;
    clearSaveTimer();
    if (conflictStory) {
      if (interactive && typeof window !== "undefined" && typeof window.confirm === "function" && conflictStory.revision) {
        const overwrite = window.confirm(
          "This story was updated in another session. Click OK to overwrite with your draft, or Cancel to load the latest version."
        );
        if (overwrite) {
          story = { ...story, revision: conflictStory.revision };
          conflictStory = null;
        } else {
          const latest = conflictStory;
          conflictStory = null;
          dirty = false;
          savedRev = rev;
          story = latest;
          onStoryUpdated(latest, { quiet: false });
          return;
        }
      } else {
        return;
      }
    }
    if (saving) {
      if (dirty || rev > savedRev) pendingSave = true;
      if (currentSavePromise) await currentSavePromise;
      return;
    }
    if (!dirty && rev <= savedRev) return;

    const runSave = async () => {
      saving = true;
      setSaveIndicator("Saving...");
      const snapRev = rev;
      const snapHeadline = draftHeadline;
      const snapSubhead = draftSubhead;
      const snapBody = draftBody;
      let failed = false;
      try {
        const paras = snapBody
          .split(/\n{2,}/)
          .map((p) => p.trim())
          .filter(Boolean);
        const updated = await api.patchStory(story.id, {
          headline: snapHeadline,
          subhead: snapSubhead,
          body_paragraphs: paras,
          expected_revision: story.revision,
        });
        conflictStory = null;
        savedRev = snapRev;
        if (rev === snapRev) {
          dirty = false;
          setSaveIndicator("Saved");
        } else {
          dirty = true;
          setSaveIndicator("Unsaved");
        }
        if (!destroyed) {
          story = updated;
          onStoryUpdated(updated, { quiet: true });
        }
      } catch (err) {
        failed = true;
        if (err && err.status === 409) {
          conflictStory = (err.data && err.data.current) || { id: story.id };
          setSaveIndicator("Conflict — reload story");
        } else {
          setSaveIndicator("Save failed");
        }
        if (!destroyed) onToast(err.message);
      } finally {
        saving = false;
        currentSavePromise = null;
        const newerEditsArrived = pendingSave || rev > snapRev;
        pendingSave = false;
        if (!destroyed && !conflictStory && newerEditsArrived) {
          if (failed) {
            saveTimer = setTimeout(() => {
              saveEditsNow();
            }, 900);
          } else {
            await saveEditsNow();
          }
        }
        if (!destroyed && !dirty && !saving && !pendingSave && !conflictStory && !hasEditorFocus() && onIdleClean) {
          onIdleClean();
        }
      }
    };

    currentSavePromise = runSave();
    await currentSavePromise;
  }

  function scheduleSave() {
    if (!isCopyEditable || destroyed) return;
    rev += 1;
    dirty = true;
    if (conflictStory) {
      setSaveIndicator("Conflict — press Ctrl+S to resolve");
      return;
    }
    setSaveIndicator("Unsaved");
    clearSaveTimer();
    saveTimer = setTimeout(() => {
      saveEditsNow();
    }, 900);
  }

  async function copyCleanCms() {
    if (dirty || saving) await saveEditsNow({ interactive: true });
    if (conflictStory) return;
    const text = isCopyEditable
      ? (!dirty && story.clean_cms_text
          ? story.clean_cms_text
          : buildCmsTextFromFields(draftHeadline, draftSubhead, draftBody))
      : story.raw_text || "";
    if (!text.trim()) {
      onToast("Nothing to copy yet.");
      return;
    }
    const ok = await copyTextToClipboard(text.trim() + "\n");
    if (ok) onToast("Copied clean copy for CMS.");
    else onToast("Clipboard blocked by browser; select text manually.");
  }

  async function togglePublished() {
    if (dirty || saving) await saveEditsNow({ interactive: true });
    if (dirty || conflictStory) return;
    const nextStatus = story.status === "PUBLISHED" ? "READY" : "PUBLISHED";
    try {
      const updated = await api.patchStory(story.id, {
        status: nextStatus,
        expected_revision: story.revision,
      });
      onToast(nextStatus === "PUBLISHED" ? "Marked published." : "Moved back to Ready.");
      onStoryUpdated(updated);
      onRefreshAll();
    } catch (err) {
      onToast(err.message);
    }
  }

  function triggerDownload(url) {
    const a = document.createElement("a");
    a.href = url;
    a.download = "";
    document.body.append(a);
    a.click();
    a.remove();
  }

  async function handleExportClick(e, url) {
    if (!dirty && !saving && !pendingSave && !conflictStory) return;
    e.preventDefault();
    await saveEditsNow({ interactive: true });
    if (!dirty && !conflictStory && !destroyed) {
      triggerDownload(url);
    }
  }

  async function runReedit(instruction, btnEl) {
    if (story.editor_edited || story.status === "PUBLISHED" || dirty) {
      const msg =
        story.status === "PUBLISHED"
          ? "This story is already marked Published. Re-editing with AI will replace its copy and move it back to Ready. Continue?"
          : "This story has manual edits. Re-editing with AI will replace your current copy. Continue?";
      if (!window.confirm(msg)) return;
    }
    clearSaveTimer();
    dirty = false;
    pendingSave = false;
    if (btnEl) btnEl.disabled = true;
    try {
      const updated = await api.reeditStory(story.id, instruction);
      onToast("Story edited cleanly.");
      onStoryUpdated(updated);
      onRefreshAll();
    } catch (err) {
      onToast(err.message);
    } finally {
      if (btnEl && btnEl.isConnected) btnEl.disabled = false;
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
          "aria-expanded": String(showReeditBar),
          "aria-pressed": String(showReeditBar),
          textContent: story.status === "QUEUED" ? "Edit Now" : "Re-edit",
          onClick: () => {
            showReeditBar = !showReeditBar;
            render();
          },
        })
      : null;

    const docxUrl = api.docxUrl(story.id);
    const docxLink =
      story.status === "READY" || story.status === "PUBLISHED"
        ? el("a", {
            className: "btn btn-ghost",
            href: docxUrl,
            download: "",
            textContent: ".docx",
            onClick: (e) => handleExportClick(e, docxUrl),
          })
        : null;

    const zipUrl = api.zipUrl(story.id);
    const zipLink = el("a", {
      className: "btn btn-ghost",
      href: zipUrl,
      download: "",
      textContent: ".zip",
      onClick: (e) => handleExportClick(e, zipUrl),
    });

    let confirmDelete = false;
    if (confirmDeleteTimer) {
      clearTimeout(confirmDeleteTimer);
      confirmDeleteTimer = null;
    }
    const delBtn = el("button", {
      className: "btn btn-ghost",
      type: "button",
      textContent: "Delete",
      onClick: async () => {
        if (!confirmDelete) {
          confirmDelete = true;
          delBtn.textContent = "Confirm delete?";
          delBtn.classList.add("btn-danger-confirm");
          confirmDeleteTimer = setTimeout(() => {
            confirmDeleteTimer = null;
            if (confirmDelete && delBtn.isConnected) {
              confirmDelete = false;
              delBtn.textContent = "Delete";
              delBtn.classList.remove("btn-danger-confirm");
            }
          }, 3500);
          return;
        }
        if (confirmDeleteTimer) {
          clearTimeout(confirmDeleteTimer);
          confirmDeleteTimer = null;
        }
        destroy();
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
        "aria-label": "Re-edit instruction",
        placeholder: "Optional note (e.g. Lead with the Tk5,000 crore investment figure)",
      });
      instrInput.value = draftReeditInstruction;
      instrInput.addEventListener("input", () => {
        draftReeditInstruction = instrInput.value;
      });
      const goBtn = el("button", {
        className: "btn btn-primary btn-sm",
        type: "button",
        textContent: "Run Edit",
        onClick: () => runReedit(draftReeditInstruction.trim(), goBtn),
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
        "aria-selected": String(activeTab === "edit"),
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
        "aria-selected": String(activeTab === "split"),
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
        "aria-selected": String(activeTab === "media"),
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

    if (activeLayoutCleanup) {
      activeLayoutCleanup();
      activeLayoutCleanup = null;
    }

    // Auto-size textareas once mounted
    const resizeAll = () => {
      if (destroyed || !scroll.isConnected || scroll.offsetParent === null) return;
      scroll.querySelectorAll("textarea.ed-headline, textarea.ed-subhead, textarea.ed-body").forEach(autoResize);
    };
    requestAnimationFrame(resizeAll);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => requestAnimationFrame(resizeAll));
    }

    const onLayoutChange = () => {
      if (destroyed || !scroll.isConnected) {
        if (activeLayoutCleanup) activeLayoutCleanup();
        return;
      }
      if (scroll.offsetParent === null) return;
      requestAnimationFrame(resizeAll);
    };
    window.addEventListener("opendesk:appearance-changed", onLayoutChange);
    window.addEventListener("resize", onLayoutChange);
    activeLayoutCleanup = () => {
      window.removeEventListener("opendesk:appearance-changed", onLayoutChange);
      window.removeEventListener("resize", onLayoutChange);
    };
  }

  const buildContextualBanners = () =>
    buildStoryBanners({
      story,
      relatedStories,
      onSelectStory,
      onStoryUpdated,
      onRefreshAll,
      onToast,
      getSalvageText: () => draftSalvageText,
      setSalvageText: (val) => {
        draftSalvageText = val;
      },
      onCompare: (relId) => {
        activeCompareId = relId;
        activeTab = "split";
        render();
      },
      runReedit,
    });

  function buildEditorFields() {
    if (!isCopyEditable) {
      const nodes = [
        el("h2", { className: "story-title-static", textContent: story.subject || story.primary_filename || story.id }),
      ];
      if (story.status === "QUEUED") {
        nodes.push(
          el("p", {
            className: "field-hint",
            textContent:
              "Copy fields become editable once the batch finishes or after clicking 'Edit This Now'.",
          })
        );
      } else if (story.status === "RELATED") {
        nodes.push(
          el("p", {
            className: "field-hint",
            textContent:
              "Inspect the raw press release on the left, open the primary story to compare side-by-side, or promote this PR to the edit queue.",
          })
        );
      }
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

    // TO CHECK interactive checklist (preserve original server flag indices)
    const flagEntries = (story.flags || [])
      .map((text, origIdx) => ({ text, origIdx }))
      .filter(({ text }) => text && !text.trim().toLowerCase().startsWith("none:"));
    if (flagEntries.length > 0) {
      const list = el("div", { className: "flags-list" });
      for (const { text: flagText, origIdx } of flagEntries) {
        const checked = draftCheckedFlags.has(origIdx);
        const cb = el("input", { type: "checkbox", checked });
        const row = el(
          "label",
          { className: `flag-item${checked ? " is-checked" : ""}` },
          cb,
          el("span", { className: "dot dot-warn flag-dot" }),
          el("span", { textContent: flagText })
        );
        cb.addEventListener("change", async () => {
          if (cb.checked) draftCheckedFlags.add(origIdx);
          else draftCheckedFlags.delete(origIdx);
          row.classList.toggle("is-checked", cb.checked);
          try {
            const updated = await api.patchStory(story.id, {
              checked_flags: Array.from(draftCheckedFlags),
              expected_revision: story.revision,
            });
            if (!destroyed) {
              story = updated;
              onStoryUpdated(updated, { quiet: true });
            }
          } catch (err) {
            if (cb.checked) draftCheckedFlags.delete(origIdx);
            else draftCheckedFlags.add(origIdx);
            cb.checked = !cb.checked;
            row.classList.toggle("is-checked", cb.checked);
            onToast(err.message);
          }
        });
        list.append(row);
      }
      nodes.push(
        el(
          "div",
          { className: "editorial-section" },
          el("h3", { textContent: `To Check (${flagEntries.length})` }),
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

  const renderMediaTab = (banners) =>
    buildStoryMediaTab({ photos, sourceDocs, onOpenLightbox }, banners);

  render();

  return {
    copyCleanCms,
    saveEditsNow: () => saveEditsNow({ interactive: true }),
    flush: () => saveEditsNow({ interactive: false }),
    destroy,
    isDirty: () => dirty || saving || pendingSave || Boolean(conflictStory),
    hasEditorFocus,
    resizeEditors,
  };
}
