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
  pendingSelectedRefresh: false,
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
  btnLogout: document.getElementById("btn-logout"),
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

let selectSeq = 0;
let listSeq = 0;
let pollTimerId = null;

// ---------------- Auth Gate ----------------
function showPinGate() {
  if (!dom.pinGate.hidden) return;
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
    startPolling();
  } catch (err) {
    dom.pinError.textContent = err.message;
    dom.pinError.hidden = false;
  }
});

if (dom.btnLogout) {
  dom.btnLogout.addEventListener("click", async () => {
    try {
      if (state.storyController) await state.storyController.flush();
      await api.logout();
    } catch {
      // Proceed to PIN gate regardless
    }
    showPinGate();
  });
}

// ---------------- Render Status & Rail ----------------
function renderStatusBar(st) {
  if (!st) return;
  const worker = (st.worker && st.worker.state) || "idle";
  const busy = worker !== "idle";
  const cfgErr = st.config_health && st.config_health.config_error;
  const lastErr = st.worker && st.worker.last_error;
  const hasErr = Boolean(cfgErr || lastErr);

  dom.statusDot.className = `dot ${busy ? "dot-busy" : hasErr ? "dot-warn" : "dot-ok"}`;

  const parts = [busy ? `${worker[0].toUpperCase()}${worker.slice(1)}...` : cfgErr ? "Config error" : "Idle"];
  if (st.queued_count > 0) parts.push(`${st.queued_count} queued`);
  parts.push(`${st.ready_today} edited today`);
  dom.statusText.textContent = parts.join(" · ");
  dom.statusText.title = cfgErr || lastErr || "";

  dom.btnFlush.hidden = st.queued_count === 0;
  dom.flushCount.textContent = String(st.queued_count);
  if (dom.btnLogout) dom.btnLogout.hidden = !st.lan_mode;

  const countMap = {
    inbox: st.inbox_count || 0,
    ready: st.ready_count || 0,
    needs_check: st.needs_check_count || 0,
    published: st.published_count || 0,
  };
  document.querySelectorAll(".tab-count").forEach((el) => {
    const key = el.dataset.count;
    if (key in countMap) {
      el.textContent = String(countMap[key]);
      if (key === "needs_check") {
        el.classList.toggle("has-issues", countMap[key] > 0);
      }
    }
  });
}

function setActiveViewTab(viewName) {
  state.view = viewName;
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const active = b.dataset.view === viewName;
    b.classList.toggle("is-active", active);
    b.setAttribute("aria-selected", String(active));
  });
}

function countUncheckedFlags(detail) {
  const flags = detail.flags || [];
  const checked = new Set(detail.checked_flags || []);
  let count = 0;
  flags.forEach((f, idx) => {
    if (f && !String(f).trim().toLowerCase().startsWith("none:") && !checked.has(idx)) {
      count += 1;
    }
  });
  return count;
}

function renderStoryList({ scrollSelected = false } = {}) {
  const hadFocusInList =
    document.activeElement && dom.storyList.contains(document.activeElement);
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

  let selectedRowEl = null;
  for (const item of state.stories) {
    const row = document.createElement("button");
    row.type = "button";
    const isSel = item.id === state.selectedId;
    const hasIssue =
      item.status !== "PUBLISHED" &&
      (item.status === "NEEDS_CHECK" ||
        item.status === "RELATED" ||
        item.related_count > 0 ||
        item.unchecked_flag_count > 0);
    row.className = `story-row${hasIssue ? " has-issue" : ""}${isSel ? " is-selected" : ""}`;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", String(isSel));
    if (isSel) selectedRowEl = row;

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

  if (selectedRowEl) {
    if (scrollSelected) selectedRowEl.scrollIntoView({ block: "nearest" });
    if (hadFocusInList) selectedRowEl.focus({ preventScroll: true });
  }
}

async function selectStory(storyId, { scrollSelected = false } = {}) {
  const prevId = state.selectedId;
  if (state.storyController && prevId && prevId !== storyId) {
    await state.storyController.flush();
    state.storyController.destroy();
    state.storyController = null;
  }

  const mySeq = ++selectSeq;
  state.selectedId = storyId;
  state.pendingSelectedRefresh = false;
  renderStoryList({ scrollSelected });
  try {
    const detail = await api.getStory(storyId);
    if (mySeq !== selectSeq || state.selectedId !== storyId) return;
    state.selectedDetail = detail;
    mountStoryDetail(detail);
  } catch (err) {
    if (mySeq === selectSeq) showToast(err.message);
  }
}

function mountStoryDetail(detail) {
  if (state.storyController) {
    state.storyController.destroy();
    state.storyController = null;
  }
  state.storyController = renderStoryWorkspace(dom.workspacePane, detail, {
    onStoryUpdated: (updated, opts = {}) => {
      const idx = state.stories.findIndex((s) => s.id === updated.id);
      const nextUnchecked = countUncheckedFlags(updated);
      let flagBucketChanged = false;
      if (idx !== -1) {
        const prevUnchecked = state.stories[idx].unchecked_flag_count || 0;
        flagBucketChanged = (prevUnchecked > 0) !== (nextUnchecked > 0);
        state.stories[idx] = {
          ...state.stories[idx],
          headline: updated.headline,
          status: updated.status,
          editor_edited: updated.editor_edited,
          revision: updated.revision,
          unchecked_flag_count: nextUnchecked,
        };
        renderStoryList();
      }
      if (flagBucketChanged) {
        api.status().then((st) => {
          state.status = st;
          renderStatusBar(st);
        }).catch(() => {});
      }
      // Guard against stale async callbacks (e.g. slow re-edit finishing after switching stories)
      if (updated.id !== state.selectedId) return;
      state.selectedDetail = updated;
      if (!opts.quiet && !state.inSettings) mountStoryDetail(updated);
    },
    onRefreshAll: () => refreshAll(),
    onSelectStory: async (targetId, targetStatus = "") => {
      if (!state.stories.some((s) => s.id === targetId)) {
        const nextView =
          targetStatus === "PUBLISHED"
            ? "published"
            : targetStatus === "NEEDS_CHECK" || targetStatus === "RELATED"
            ? "needs_check"
            : "inbox";
        setActiveViewTab(nextView);
        const myListSeq = ++listSeq;
        try {
          const { items } = await api.listStories({
            view: state.view,
            date: state.date,
            q: state.search,
          });
          if (myListSeq === listSeq) state.stories = items;
        } catch {
          // Fall through to direct story load
        }
      }
      await selectStory(targetId, { scrollSelected: true });
    },
      onToast: showToast,
    onIdleClean: () => {
      if (state.pendingSelectedRefresh && state.selectedId && !state.inSettings) {
        state.pendingSelectedRefresh = false;
        selectStory(state.selectedId);
      }
    },
    onOpenLightbox: ({ url, caption }) => {
      dom.lightboxImg.src = url;
      dom.lightboxCaption.textContent = caption;
      dom.lightboxDownload.href = url;
      dom.lightboxDialog.showModal();
    },
  });
}

function renderWorkspaceEmpty() {
  if (state.storyController) {
    state.storyController.destroy();
    state.storyController = null;
  }
  state.selectedDetail = null;
  const llmReady = Boolean(state.status && state.status.config_health && state.status.config_health.llm_configured);
  renderEmptyWorkspace(dom.workspacePane, state.status, {
    onOpenSettings: () => openSettings(llmReady ? "appearance" : "ai"),
    onOpenUpload: openUploadDialog,
  });
}

// ---------------- Data Refresh ----------------
async function refreshStories({ keepSelection = true } = {}) {
  const myListSeq = ++listSeq;
  const { items } = await api.listStories({
    view: state.view,
    date: state.date,
    q: state.search,
  });
  if (myListSeq !== listSeq) return;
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
  if (state.storyController) state.storyController.flush();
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

function closeSettings({ refresh = true } = {}) {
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
  if (refresh) refreshAll();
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

    let targetView = null;
    if (res.batch) {
      const parts = [];
      if (res.accepted) parts.push(`${res.accepted} queued`);
      if (res.needs_check) parts.push(`${res.needs_check} need check`);
      if (res.skipped_dup) parts.push(`${res.skipped_dup} duplicate${res.skipped_dup > 1 ? "s" : ""}`);
      if (res.same_event) parts.push(`${res.same_event} related`);
      showToast(`Imported: ${parts.join(" · ") || `${res.total_bundles} processed`}.`);
      targetView = res.accepted > 0 ? "inbox" : res.needs_check > 0 || res.same_event > 0 ? "needs_check" : null;
    } else if (res.disposition === "NO_CONTENT" || !res.story_id) {
      showToast(res.reason || "No readable press release content found.");
    } else if (res.disposition === "SKIPPED_DUP") {
      showToast(`Duplicate skipped (${res.reason || "already in desk"}).`);
    } else if (res.disposition === "SAME_EVENT_CHECK") {
      showToast(`Linked as related PR to ${res.related_to_id}.`);
      targetView = "needs_check";
    } else if (res.disposition === "NEEDS_CHECK") {
      showToast(`Quarantined to Check (${res.story_id}).`);
      targetView = "needs_check";
    } else {
      showToast(`Added ${res.story_id} to queue.`);
      targetView = "inbox";
    }

    if (Array.isArray(res.warnings)) {
      for (const warn of res.warnings) showToast(warn);
    }

    if (state.inSettings) closeSettings({ refresh: false });
    if (targetView) setActiveViewTab(targetView);
    if (res.story_id) state.selectedId = res.story_id;
    await refreshAll();
    if (res.story_id) await selectStory(res.story_id, { scrollSelected: true });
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

const mobileRailQuery = window.matchMedia("(max-width: 900px)");

function syncMobileRailInert() {
  const isOpen = dom.storyRail.classList.contains("is-open");
  dom.storyRail.inert = mobileRailQuery.matches && !isOpen;
}

function setRailOpen(open) {
  dom.storyRail.classList.toggle("is-open", open);
  dom.railBackdrop.hidden = !open;
  dom.mobileRailToggle.setAttribute("aria-expanded", String(open));
  syncMobileRailInert();
}

mobileRailQuery.addEventListener("change", () => {
  if (!mobileRailQuery.matches) {
    dom.storyRail.classList.remove("is-open");
    dom.railBackdrop.hidden = true;
    dom.mobileRailToggle.setAttribute("aria-expanded", "false");
  }
  syncMobileRailInert();
});
syncMobileRailInert();

dom.mobileRailToggle.addEventListener("click", () => {
  setRailOpen(!dom.storyRail.classList.contains("is-open"));
});

dom.railBackdrop.addEventListener("click", () => setRailOpen(false));

dom.btnFetch.addEventListener("click", async () => {
  if (state.status && state.status.config_health && !state.status.config_health.imap_configured) {
    showToast("Configure IMAP in Settings -> Mail & Filters first to fetch mail.");
    return;
  }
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
    if (res.failed > 0 && res.edited > 0) {
      showToast(`Edited ${res.edited} story(s); ${res.failed} failed${res.error ? ` (${res.error})` : ""}.`);
    } else if (res.error) {
      showToast(`Batch failed: ${res.error}`);
    } else if (res.triggered === false && res.reason) {
      showToast(res.reason);
    } else {
      showToast(`Edited ${res.edited || 0} story(s).`);
    }
    await refreshAll();
  } catch (err) {
    showToast(err.message);
  } finally {
    dom.btnFlush.disabled = false;
  }
});

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    setActiveViewTab(btn.dataset.view);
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

window.addEventListener("beforeunload", (e) => {
  if (state.storyController && state.storyController.isDirty()) {
    e.preventDefault();
    e.returnValue = "";
  }
});

// ---------------- Keyboard Shortcuts ----------------
document.addEventListener("keydown", (e) => {
  if (document.querySelector("dialog[open]")) return;

  const active = document.activeElement;
  const tag = (active && active.tagName) || "";
  const inInput =
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    Boolean(active && active.isContentEditable);

  if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "c") {
    if (state.storyController && !state.inSettings) {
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
  if (inInput || state.inSettings || e.ctrlKey || e.metaKey || e.altKey) return;

  const focusInRail = Boolean(active && dom.storyRail.contains(active));
  if (e.key === "/") {
    e.preventDefault();
    dom.railSearch.focus();
  } else if (
    (e.key === "j" || (e.key === "ArrowDown" && focusInRail)) &&
    state.stories.length > 0
  ) {
    e.preventDefault();
    const cur = state.stories.findIndex((s) => s.id === state.selectedId);
    const next = Math.min(state.stories.length - 1, cur + 1);
    selectStory(state.stories[next].id, { scrollSelected: true });
  } else if (
    (e.key === "k" || (e.key === "ArrowUp" && focusInRail)) &&
    state.stories.length > 0
  ) {
    e.preventDefault();
    const cur = state.stories.findIndex((s) => s.id === state.selectedId);
    const prev = Math.max(0, cur - 1);
    selectStory(state.stories[prev].id, { scrollSelected: true });
  }
});

// ---------------- Background Status Polling ----------------
function startPolling() {
  if (pollTimerId !== null) return;
  pollTimerId = setInterval(async () => {
    if (dom.appShell.hidden) return;
    try {
      const prev = state.status;
      const next = await api.status();
      state.status = next;
      renderStatusBar(next);

      const changed =
        prev &&
        (prev.state_token !== next.state_token ||
          prev.queued_count !== next.queued_count ||
          prev.ready_count !== next.ready_count ||
          prev.needs_check_count !== next.needs_check_count ||
          prev.published_count !== next.published_count);

      if (changed && !state.inSettings) {
        const prevDetail = state.selectedDetail;
        await refreshStories({ keepSelection: true });
        if (prevDetail && state.selectedId && prevDetail.id === state.selectedId) {
          const updatedRow = state.stories.find((s) => s.id === state.selectedId);
          if (updatedRow) {
            const prevRelated = (prevDetail.related_stories || []).length;
            const prevPhotos = (prevDetail.attachments || []).filter((a) => a.role === "photo").length;
            const metaChanged =
              updatedRow.related_count !== prevRelated ||
              updatedRow.photo_count !== prevPhotos;
            const copyOrStatusChanged =
              updatedRow.status !== prevDetail.status ||
              (updatedRow.revision && prevDetail.revision && updatedRow.revision !== prevDetail.revision);
            const editorBusy = Boolean(
              state.storyController &&
                (state.storyController.isDirty() || state.storyController.hasEditorFocus())
            );

            if (metaChanged || copyOrStatusChanged) {
              if (editorBusy) {
                state.pendingSelectedRefresh = true;
              } else {
                await selectStory(state.selectedId);
              }
            }
          }
        }
      }
    } catch {
      // Ignore transient poll errors
    }
  }, 10000);
}

// ---------------- Boot ----------------
async function boot() {
  try {
    const auth = await api.authStatus();
    if (dom.btnLogout) dom.btnLogout.hidden = !auth.lan_mode;
    if (auth.lan_mode && !auth.authenticated) {
      showPinGate();
      return;
    }
    showAppShell();
    await refreshAll();
    startPolling();
  } catch (err) {
    showToast(`Failed to connect: ${err.message}`);
  }
}

boot();
