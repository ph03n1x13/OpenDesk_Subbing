// web/js/app.js — OpenDesk Subbing Main Controller

import { api, setUnauthorizedHandler } from "./api.js";
import { applyAppearance, getSchemeMeta, loadAppearance, toggleLightDark } from "./appearance.js";
import { renderEmptyWorkspace, renderStoryWorkspace } from "./story_view.js";
import { renderSettingsView } from "./settings.js";

const state = {
  view: "inbox",
  date: "",
  search: "",
  stories: [],
  selectedId: null,
  selectedDetail: null,
  status: null,
  inSettings: false,
  lastSettingsTab: "appearance",
  storyController: null,
};

const dom = {
  pinGate: document.getElementById("pin-gate"),
  pinForm: document.getElementById("pin-form"),
  pinInput: document.getElementById("pin-input"),
  pinError: document.getElementById("pin-error"),
  appShell: document.getElementById("app-shell"),
  deskView: document.getElementById("desk-view"),
  settingsView: document.getElementById("settings-view"),
  storyRail: document.getElementById("story-rail"),
  railBackdrop: document.getElementById("rail-backdrop"),
  storyList: document.getElementById("story-list"),
  workspacePane: document.getElementById("workspace-pane"),
  railSearch: document.getElementById("rail-search"),
  railDate: document.getElementById("rail-date"),
  statusDot: document.getElementById("status-dot"),
  statusText: document.getElementById("status-text"),
  btnFetch: document.getElementById("btn-fetch"),
  btnFlush: document.getElementById("btn-flush"),
  flushCount: document.getElementById("flush-count"),
  btnUpload: document.getElementById("btn-upload"),
  btnSettings: document.getElementById("btn-settings"),
  btnTheme: document.getElementById("btn-theme"),
  iconMoon: document.getElementById("icon-theme-moon"),
  iconSun: document.getElementById("icon-theme-sun"),
  brandHome: document.getElementById("brand-home"),
  mobileRailToggle: document.getElementById("mobile-rail-toggle"),
  uploadDialog: document.getElementById("upload-dialog"),
  uploadForm: document.getElementById("upload-form"),
  uploadFiles: document.getElementById("upload-files"),
  uploadSingleStory: document.getElementById("upload-single-story"),
  uploadSubject: document.getElementById("upload-subject"),
  uploadSender: document.getElementById("upload-sender"),
  uploadText: document.getElementById("upload-text"),
  uploadError: document.getElementById("upload-error"),
  uploadClose: document.getElementById("upload-close"),
  uploadCancel: document.getElementById("upload-cancel"),
  uploadSubmit: document.getElementById("upload-submit"),
  lightboxDialog: document.getElementById("lightbox-dialog"),
  lightboxImg: document.getElementById("lightbox-img"),
  lightboxCaption: document.getElementById("lightbox-caption"),
  lightboxDownload: document.getElementById("lightbox-download"),
  lightboxClose: document.getElementById("lightbox-close"),
  toastRegion: document.getElementById("toast-region"),
};

// ---------------- Toast ----------------
function showToast(msg) {
  const t = document.createElement("div");
  t.className = "toast";
  t.textContent = msg;
  dom.toastRegion.append(t);
  setTimeout(() => t.remove(), 2600);
}

// ---------------- Appearance & Theme ----------------
function syncThemeToggle(prefs) {
  const mode = getSchemeMeta(prefs && prefs.scheme).mode;
  const dark = mode === "dark";
  dom.iconMoon.hidden = dark;
  dom.iconSun.hidden = !dark;
}

window.addEventListener("opendesk:appearance-changed", (e) => {
  syncThemeToggle(e.detail);
});

syncThemeToggle(applyAppearance(loadAppearance(), { persist: false }));

// ---------------- Formatting ----------------
function relativeTime(iso) {
  if (!iso) return "";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 1000));
  if (diffSec < 60) return "now";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h`;
  return `${Math.floor(diffSec / 86400)}d`;
}

function statusDotClass(status) {
  if (status === "READY") return "dot-ok";
  if (status === "NEEDS_CHECK") return "dot-warn";
  if (status === "RELATED") return "dot-caution";
  return "dot-idle";
}

function shortSender(sender) {
  if (!sender) return "";
  if (sender.includes("@")) return sender.split("@")[0];
  return sender;
}

// ---------------- Auth Gate ----------------
function showPinGate() {
  dom.appShell.hidden = true;
  dom.pinGate.hidden = false;
  dom.pinInput.value = "";
  dom.pinError.hidden = true;
  dom.pinInput.focus();
}

function showAppShell() {
  dom.pinGate.hidden = true;
  dom.appShell.hidden = false;
}

setUnauthorizedHandler(showPinGate);

dom.pinForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  dom.pinError.hidden = true;
  try {
    await api.login(dom.pinInput.value.trim());
    showAppShell();
    await refreshAll();
  } catch (err) {
    dom.pinError.textContent = err.message;
    dom.pinError.hidden = false;
  }
});

// ---------------- Render Status & Rail ----------------
function renderStatusBar(st) {
  if (!st) return;
  const worker = (st.worker && st.worker.state) || "idle";
  const busy = worker !== "idle";
  dom.statusDot.className = `dot ${busy ? "dot-busy" : "dot-ok"}`;

  const parts = [busy ? `${worker[0].toUpperCase()}${worker.slice(1)}...` : "Idle"];
  if (st.queued_count > 0) parts.push(`${st.queued_count} queued`);
  parts.push(`${st.ready_today} edited today`);
  dom.statusText.textContent = parts.join(" · ");

  dom.btnFlush.hidden = st.queued_count === 0;
  dom.flushCount.textContent = String(st.queued_count);

  const countMap = {
    inbox: st.inbox_count || 0,
    ready: st.ready_count || 0,
    needs_check: st.needs_check_count || 0,
    published: st.published_count || 0,
  };
  document.querySelectorAll(".tab-count").forEach((el) => {
    const key = el.dataset.count;
    if (key in countMap) el.textContent = String(countMap[key]);
  });
}

function renderStoryList() {
  dom.storyList.replaceChildren();
  if (state.stories.length === 0) {
    const empty = document.createElement("div");
    empty.className = "rail-empty";
    empty.textContent = state.search
      ? "No stories match that search."
      : "No stories in this view.";
    dom.storyList.append(empty);
    return;
  }

  for (const item of state.stories) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = `story-row${item.id === state.selectedId ? " is-selected" : ""}`;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", String(item.id === state.selectedId));

    const top = document.createElement("div");
    top.className = "row-top";

    const topLeft = document.createElement("div");
    topLeft.className = "row-top-left";
    const dot = document.createElement("span");
    dot.className = `dot ${statusDotClass(item.status)}`;
    const seq = document.createElement("span");
    seq.className = "row-seq";
    seq.textContent = `#${String(item.seq_num).padStart(3, "0")}`;
    topLeft.append(dot, seq);

    const time = document.createElement("span");
    time.className = "row-time";
    time.textContent = relativeTime(item.created_at);
    top.append(topLeft, time);

    const title = document.createElement("div");
    title.className = "row-title";
    title.textContent = item.headline || item.subject || "(Untitled PR)";

    const meta = document.createElement("div");
    meta.className = "row-meta";
    const metaParts = [shortSender(item.sender)];
    if (item.word_count) metaParts.push(`${item.word_count}w`);
    if (item.photo_count > 0) metaParts.push(`${item.photo_count} photo${item.photo_count > 1 ? "s" : ""}`);
    meta.append(document.createTextNode(metaParts.join(" · ")));

    if (item.related_count > 0) {
      const span = document.createElement("span");
      span.className = "meta-caution";
      span.textContent = "· Related PR";
      meta.append(span);
    } else if (item.status === "NEEDS_CHECK") {
      const span = document.createElement("span");
      span.className = "meta-warn";
      span.textContent = "· Needs check";
      meta.append(span);
    } else if (item.unchecked_flag_count > 0) {
      const span = document.createElement("span");
      span.className = "meta-warn";
      span.textContent = `· ${item.unchecked_flag_count} flag${item.unchecked_flag_count > 1 ? "s" : ""}`;
      meta.append(span);
    }

    row.append(top, title, meta);
    row.addEventListener("click", () => {
      selectStory(item.id);
      setRailOpen(false);
    });
    dom.storyList.append(row);
  }
}

async function selectStory(storyId) {
  state.selectedId = storyId;
  renderStoryList();
  try {
    const detail = await api.getStory(storyId);
    state.selectedDetail = detail;
    mountStoryDetail(detail);
  } catch (err) {
    showToast(err.message);
  }
}

function mountStoryDetail(detail) {
  state.storyController = renderStoryWorkspace(dom.workspacePane, detail, {
    onStoryUpdated: (updated, opts = {}) => {
      state.selectedDetail = updated;
      const idx = state.stories.findIndex((s) => s.id === updated.id);
      if (idx !== -1) {
        state.stories[idx] = {
          ...state.stories[idx],
          headline: updated.headline,
          status: updated.status,
          editor_edited: updated.editor_edited,
        };
        renderStoryList();
      }
      if (!opts.quiet) mountStoryDetail(updated);
    },
    onRefreshAll: () => refreshAll(),
    onToast: showToast,
    onOpenLightbox: ({ url, caption }) => {
      dom.lightboxImg.src = url;
      dom.lightboxCaption.textContent = caption;
      dom.lightboxDownload.href = url;
      dom.lightboxDialog.showModal();
    },
  });
}

function renderWorkspaceEmpty() {
  state.selectedDetail = null;
  state.storyController = null;
  const llmReady = Boolean(state.status && state.status.config_health && state.status.config_health.llm_configured);
  renderEmptyWorkspace(dom.workspacePane, state.status, {
    onOpenSettings: () => openSettings(llmReady ? "appearance" : "ai"),
    onOpenUpload: openUploadDialog,
  });
}

// ---------------- Data Refresh ----------------
async function refreshStories({ keepSelection = true } = {}) {
  const { items } = await api.listStories({
    view: state.view,
    date: state.date,
    q: state.search,
  });
  state.stories = items;
  renderStoryList();

  if (items.length === 0) {
    state.selectedId = null;
    renderWorkspaceEmpty();
    return;
  }

  const stillPresent = keepSelection && items.some((s) => s.id === state.selectedId);
  if (stillPresent) {
    if (!state.selectedDetail || state.selectedDetail.id !== state.selectedId) {
      await selectStory(state.selectedId);
    }
  } else {
    await selectStory(items[0].id);
  }
}

async function refreshAll() {
  try {
    state.status = await api.status();
    renderStatusBar(state.status);
    if (!state.inSettings) {
      await refreshStories({ keepSelection: true });
    }
  } catch (err) {
    if (err.message !== "Desk PIN required.") showToast(err.message);
  }
}

// ---------------- Settings Navigation ----------------
function openSettings(initialTab = null) {
  state.inSettings = true;
  dom.deskView.hidden = true;
  dom.settingsView.hidden = false;
  dom.btnSettings.classList.add("is-active");
  renderSettingsView(dom.settingsView, {
    initialTab: initialTab || state.lastSettingsTab || "appearance",
    onTabChange: (tab) => {
      state.lastSettingsTab = tab;
    },
    onClose: closeSettings,
    onSaved: () => refreshAll(),
    onToast: showToast,
  });
}

function closeSettings() {
  state.inSettings = false;
  dom.settingsView.hidden = true;
  dom.deskView.hidden = false;
  dom.btnSettings.classList.remove("is-active");
  if (state.storyController && state.storyController.resizeEditors) {
    requestAnimationFrame(() => state.storyController && state.storyController.resizeEditors());
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => {
        requestAnimationFrame(() => state.storyController && state.storyController.resizeEditors());
      });
    }
  }
  refreshAll();
}

// ---------------- Upload Dialog ----------------
function openUploadDialog() {
  dom.uploadForm.reset();
  dom.uploadError.hidden = true;
  dom.uploadDialog.showModal();
}

dom.btnUpload.addEventListener("click", openUploadDialog);
dom.uploadClose.addEventListener("click", () => dom.uploadDialog.close());
dom.uploadCancel.addEventListener("click", () => dom.uploadDialog.close());

dom.uploadForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  dom.uploadError.hidden = true;
  const fd = new FormData();
  for (const f of dom.uploadFiles.files) fd.append("files", f);
  fd.append("subject", dom.uploadSubject.value.trim());
  fd.append("sender", dom.uploadSender.value.trim());
  fd.append("raw_text", dom.uploadText.value);
  fd.append("single_story", dom.uploadSingleStory.checked ? "true" : "false");

  dom.uploadSubmit.disabled = true;
  try {
    const res = await api.uploadPr(fd);
    dom.uploadDialog.close();
    if (res.batch) {
      const parts = [];
      if (res.accepted) parts.push(`${res.accepted} queued`);
      if (res.needs_check) parts.push(`${res.needs_check} need check`);
      if (res.skipped_dup) parts.push(`${res.skipped_dup} duplicate${res.skipped_dup > 1 ? "s" : ""}`);
      if (res.same_event) parts.push(`${res.same_event} related`);
      showToast(`Imported: ${parts.join(" · ") || `${res.total_bundles} processed`}.`);
    } else if (res.disposition === "SKIPPED_DUP") {
      showToast(`Duplicate skipped (${res.reason || "already in desk"}).`);
    } else if (res.disposition === "SAME_EVENT_CHECK") {
      showToast(`Linked as related PR to ${res.related_to_id}.`);
    } else if (res.disposition === "NEEDS_CHECK") {
      showToast(`Quarantined to Check (${res.story_id}).`);
    } else {
      showToast(`Added ${res.story_id} to queue.`);
    }
    if (state.inSettings) closeSettings();
    await refreshAll();
    if (res.story_id) await selectStory(res.story_id);
  } catch (err) {
    dom.uploadError.textContent = err.message;
    dom.uploadError.hidden = false;
  } finally {
    dom.uploadSubmit.disabled = false;
  }
});

// ---------------- Lightbox ----------------
dom.lightboxClose.addEventListener("click", () => dom.lightboxDialog.close());
dom.lightboxDialog.addEventListener("click", (e) => {
  if (e.target === dom.lightboxDialog) dom.lightboxDialog.close();
});

// ---------------- Topbar & Rail Events ----------------
dom.btnTheme.addEventListener("click", () => {
  toggleLightDark();
});

dom.btnSettings.addEventListener("click", () => {
  if (state.inSettings) closeSettings();
  else openSettings();
});

dom.brandHome.addEventListener("click", () => {
  if (state.inSettings) closeSettings();
});

function setRailOpen(open) {
  dom.storyRail.classList.toggle("is-open", open);
  dom.railBackdrop.hidden = !open;
  dom.mobileRailToggle.setAttribute("aria-expanded", String(open));
}

dom.mobileRailToggle.addEventListener("click", () => {
  setRailOpen(!dom.storyRail.classList.contains("is-open"));
});

dom.railBackdrop.addEventListener("click", () => setRailOpen(false));

dom.btnFetch.addEventListener("click", async () => {
  dom.btnFetch.disabled = true;
  try {
    const res = await api.fetchMail();
    showToast(`Fetched ${res.fetched || 0} new PR(s).`);
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  } finally {
    dom.btnFetch.disabled = false;
  }
});

dom.btnFlush.addEventListener("click", async () => {
  dom.btnFlush.disabled = true;
  try {
    const res = await api.flushQueue();
    if (res.error) showToast(`Batch failed: ${res.error}`);
    else showToast(`Edited ${res.edited || 0} story(s).`);
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  } finally {
    dom.btnFlush.disabled = false;
  }
});

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.remove("is-active");
      b.setAttribute("aria-selected", "false");
    });
    btn.classList.add("is-active");
    btn.setAttribute("aria-selected", "true");
    state.view = btn.dataset.view;
    refreshStories({ keepSelection: false });
  });
});

let searchTimer = null;
dom.railSearch.addEventListener("input", () => {
  state.search = dom.railSearch.value.trim();
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => refreshStories({ keepSelection: true }), 180);
});

dom.railDate.addEventListener("change", () => {
  state.date = dom.railDate.value;
  refreshStories({ keepSelection: true });
});

// ---------------- Keyboard Shortcuts ----------------
document.addEventListener("keydown", (e) => {
  const tag = (document.activeElement && document.activeElement.tagName) || "";
  const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";

  if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "c") {
    if (state.storyController) {
      e.preventDefault();
      state.storyController.copyCleanCms();
    }
    return;
  }
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
    if (state.storyController && !state.inSettings) {
      e.preventDefault();
      state.storyController.saveEditsNow();
    }
    return;
  }
  if (e.key === "Escape" && dom.storyRail.classList.contains("is-open")) {
    setRailOpen(false);
    return;
  }
  if (inInput || state.inSettings) return;

  if (e.key === "/") {
    e.preventDefault();
    dom.railSearch.focus();
  } else if ((e.key === "j" || e.key === "ArrowDown") && state.stories.length > 0) {
    e.preventDefault();
    const cur = state.stories.findIndex((s) => s.id === state.selectedId);
    const next = Math.min(state.stories.length - 1, cur + 1);
    selectStory(state.stories[next].id);
  } else if ((e.key === "k" || e.key === "ArrowUp") && state.stories.length > 0) {
    e.preventDefault();
    const cur = state.stories.findIndex((s) => s.id === state.selectedId);
    const prev = Math.max(0, cur - 1);
    selectStory(state.stories[prev].id);
  }
});

// ---------------- Boot ----------------
async function boot() {
  try {
    const auth = await api.authStatus();
    if (auth.lan_mode && !auth.authenticated) {
      showPinGate();
      return;
    }
    showAppShell();
    await refreshAll();
    setInterval(async () => {
      if (dom.appShell.hidden) return;
      try {
        const prev = state.status;
        const next = await api.status();
        state.status = next;
        renderStatusBar(next);

        const changed =
          prev &&
          (prev.queued_count !== next.queued_count ||
            prev.ready_count !== next.ready_count ||
            prev.needs_check_count !== next.needs_check_count ||
            prev.published_count !== next.published_count);

        if (changed && !state.inSettings) {
          const wasQueued = state.selectedDetail && state.selectedDetail.status === "QUEUED";
          await refreshStories({ keepSelection: true });
          if (wasQueued && state.selectedId) {
            const updatedRow = state.stories.find((s) => s.id === state.selectedId);
            if (updatedRow && updatedRow.status !== "QUEUED") {
              await selectStory(state.selectedId);
            }
          }
        }
      } catch {
        // Ignore transient poll errors
      }
    }, 10000);
  } catch (err) {
    showToast(`Failed to connect: ${err.message}`);
  }
}

boot();
