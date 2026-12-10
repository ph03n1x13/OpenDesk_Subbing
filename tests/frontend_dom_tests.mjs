// tests/frontend_dom_tests.mjs — Zero-dependency Node ES-module DOM tests for web/js/*
// Exercises 409 save conflict (no infinite PATCH loop), dirty-flush before .docx/.zip
// download, focus/idle deferred refresh callback, and appearance engine tokens.

import test from "node:test";
import assert from "node:assert/strict";

// ---------------- Minimal DOM & Browser Environment Shim ----------------
class FakeClassList {
  constructor(el) {
    this._el = el;
    this._set = new Set();
  }
  _syncFromString(str) {
    this._set = new Set(String(str || "").split(/\s+/).filter(Boolean));
  }
  _toString() {
    return Array.from(this._set).join(" ");
  }
  add(...names) {
    for (const n of names) if (n) this._set.add(n);
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
  }
  toggle(name, force) {
    const shouldHave = force === undefined ? !this._set.has(name) : Boolean(force);
    if (shouldHave) this._set.add(name);
    else this._set.delete(name);
    return shouldHave;
  }
  contains(name) {
    return this._set.has(name);
  }
}

class FakeStyle {
  constructor() {
    this._props = new Map();
  }
  setProperty(k, v) {
    this._props.set(k, String(v));
  }
  getPropertyValue(k) {
    return this._props.get(k) || "";
  }
}

class FakeNode {
  constructor(tagName) {
    this.tagName = String(tagName || "DIV").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = new Map();
    this.dataset = {};
    this.style = new FakeStyle();
    this.classList = new FakeClassList(this);
    this._listeners = new Map();
    this._text = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.href = "";
    this.download = "";
    this.offsetParent = null;
    this.scrollHeight = 40;
  }
  get className() {
    return this.classList._toString();
  }
  set className(v) {
    this.classList._syncFromString(v);
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? "");
  }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === globalThis.document?.body || cur === globalThis.document?.head || cur === globalThis.document?.documentElement) {
        return true;
      }
      cur = cur.parentNode;
    }
    return false;
  }
  setAttribute(k, v) {
    const sv = String(v);
    this.attributes.set(k, sv);
    if (k === "id") this.id = sv;
    if (k === "href") this.href = sv;
    if (k === "download") this.download = sv;
    if (k === "value") this.value = sv;
    if (k === "checked") this.checked = true;
    if (k === "disabled") this.disabled = true;
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = sv;
    }
  }
  getAttribute(k) {
    return this.attributes.has(k) ? this.attributes.get(k) : null;
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n == null) continue;
      const child = typeof n === "string" ? globalThis.document.createTextNode(n) : n;
      child.parentNode = this;
      this.children.push(child);
    }
  }
  appendChild(n) {
    this.append(n);
    return n;
  }
  replaceChildren(...nodes) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    this.parentNode = null;
  }
  contains(target) {
    let cur = target;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const arr = this._listeners.get(type);
    if (!arr) return;
    this._listeners.set(type, arr.filter((f) => f !== fn));
  }
  async dispatch(type, eventInit = {}) {
    let prevented = false;
    const evt = {
      type,
      target: eventInit.target || this,
      currentTarget: this,
      preventDefault() {
        prevented = true;
      },
      get defaultPrevented() {
        return prevented;
      },
      ...eventInit,
    };
    const handlers = [...(this._listeners.get(type) || [])];
    for (const h of handlers) {
      await h(evt);
    }
    return evt;
  }
  focus() {
    globalThis.document.activeElement = this;
  }
  blur() {
    if (globalThis.document.activeElement === this) {
      globalThis.document.activeElement = globalThis.document.body;
    }
  }
  click() {
    globalThis.__clickedAnchors.push({ tag: this.tagName, href: this.href, download: this.download });
    return this.dispatch("click");
  }
  _walk(fn) {
    for (const c of this.children) {
      fn(c);
      if (typeof c._walk === "function") c._walk(fn);
    }
  }
  querySelectorAll(selector) {
    const matches = [];
    const parts = selector.split(",").map((s) => s.trim());
    this._walk((node) => {
      for (const p of parts) {
        if (p.startsWith("textarea.") && node.tagName === "TEXTAREA" && node.classList.contains(p.slice(9))) {
          matches.push(node);
          break;
        }
        if (p.startsWith("#") && (node.id === p.slice(1) || node.getAttribute?.("id") === p.slice(1))) {
          matches.push(node);
          break;
        }
        if (p.startsWith(".")) {
          if (node.classList && node.classList.contains(p.slice(1))) {
            matches.push(node);
            break;
          }
          continue;
        }
        const linkMatch = p.match(/^link\[data-font-preset="([^"]+)"\]$/);
        if (linkMatch && node.tagName === "LINK" && node.dataset.fontPreset === linkMatch[1]) {
          matches.push(node);
          break;
        }
        if (p.toUpperCase() === node.tagName) {
          matches.push(node);
          break;
        }
      }
    });
    return matches;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function installDomGlobals() {
  const storage = new Map();
  globalThis.__clickedAnchors = [];
  globalThis.localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    clear: () => storage.clear(),
  };
  const docEl = new FakeNode("HTML");
  const head = new FakeNode("HEAD");
  const body = new FakeNode("BODY");
  docEl.append(head, body);
  globalThis.document = {
    documentElement: docEl,
    head,
    body,
    activeElement: body,
    createElement: (tag) => new FakeNode(tag),
    createTextNode: (txt) => {
      const n = new FakeNode("#TEXT");
      n._text = String(txt ?? "");
      return n;
    },
    execCommand: () => true,
  };
  globalThis.window = {
    isSecureContext: true,
    confirm: () => false,
    dispatchEvent: () => true,
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  globalThis.CustomEvent = class CustomEvent {
    constructor(name, opts = {}) {
      this.type = name;
      this.detail = opts.detail;
    }
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { clipboard: { writeText: async () => {} } },
  });
  globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
}

installDomGlobals();

const { renderStoryWorkspace, buildCmsTextFromFields } = await import("../web/js/story_view.js");
const { applyAppearance, toggleLightDark } = await import("../web/js/appearance.js");
const { renderSettingsView } = await import("../web/js/settings.js");

function makeStory(overrides = {}) {
  return {
    id: "PR-20261209-001",
    seq_num: 1,
    status: "READY",
    revision: 3,
    detected_language: "en",
    primary_filename: "Apex_Solar.docx",
    headline: "Apex signs Tk5,000 crore solar deal",
    subhead: "",
    body_paragraphs: ["DHAKA — Apex signed a Tk5,000 crore agreement on Tuesday, said a press release."],
    statistics: ["Tk5,000 crore outlay"],
    flags: ["Verify signing date"],
    checked_flags: [],
    attachments: [],
    related_stories: [],
    editor_edited: false,
    ...overrides,
  };
}

// ---------------- Tests ----------------

test("1. HTTP 409 Conflict on autosave does NOT enter an infinite PATCH loop", async () => {
  installDomGlobals();
  let patchCalls = 0;
  const toasts = [];
  globalThis.fetch = async (url, opts = {}) => {
    if (opts.method === "PATCH") {
      patchCalls += 1;
      return {
        ok: false,
        status: 409,
        headers: { get: () => "application/json" },
        json: async () => ({
          detail: "Story was modified in another session.",
          current: makeStory({ revision: 4, headline: "Other editor headline" }),
        }),
      };
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  const container = document.createElement("section");
  document.body.append(container);
  const ctrl = renderStoryWorkspace(container, makeStory(), {
    onStoryUpdated: () => {},
    onRefreshAll: () => {},
    onSelectStory: () => {},
    onToast: (m) => toasts.push(m),
    onOpenLightbox: () => {},
  });

  const headlineTa = container.querySelector(".ed-headline");
  assert.ok(headlineTa, "headline textarea mounted");
  headlineTa.value = "Local conflicting draft headline";
  await headlineTa.dispatch("input");

  // Flush directly (as autosave timer or blur would do)
  await ctrl.flush();

  assert.equal(patchCalls, 1, "must make exactly 1 PATCH call on 409, never loop");
  assert.equal(toasts.length, 1);
  assert.match(toasts[0], /modified in another session/);
  const indicator = container.querySelector(".save-indicator");
  assert.match(indicator.textContent, /Conflict/);

  // Subsequent background flush while unresolved must be a no-op (0 extra PATCH calls)
  await ctrl.flush();
  assert.equal(patchCalls, 1);
  ctrl.destroy();
});

test("2. Dirty .docx download flushes pending PATCH before triggering browser download", async () => {
  installDomGlobals();
  const events = [];
  globalThis.fetch = async (_url, opts = {}) => {
    const body = JSON.parse(opts.body);
    events.push(`PATCH:${body.headline}:rev=${body.expected_revision}`);
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => makeStory({ headline: body.headline, revision: 4, editor_edited: true }),
    };
  };

  const container = document.createElement("section");
  document.body.append(container);
  const ctrl = renderStoryWorkspace(container, makeStory(), {
    onStoryUpdated: () => {},
    onRefreshAll: () => {},
    onSelectStory: () => {},
    onToast: () => {},
    onOpenLightbox: () => {},
  });

  const headlineTa = container.querySelector(".ed-headline");
  headlineTa.value = "Updated headline right before docx click";
  await headlineTa.dispatch("input");
  assert.equal(ctrl.isDirty(), true);

  const links = container.querySelectorAll("a");
  const docxAnchor = links.find((a) => a.textContent === ".docx");
  assert.ok(docxAnchor);

  globalThis.__clickedAnchors = [];
  const clickEvt = await docxAnchor.dispatch("click");
  assert.equal(clickEvt.defaultPrevented, true, "dirty click must prevent stale anchor navigation");
  assert.equal(events.length, 1);
  assert.equal(events[0], "PATCH:Updated headline right before docx click:rev=3");
  assert.equal(globalThis.__clickedAnchors.length, 1, "programmatic download fires after PATCH completes");
  assert.match(globalThis.__clickedAnchors[0].href, /\/export\/docx$/);
  assert.equal(ctrl.isDirty(), false);
  ctrl.destroy();
});

test("3. Focused editor textarea reports hasEditorFocus() and triggers onIdleClean on focusout", async () => {
  installDomGlobals();
  let idleCleanCount = 0;
  const container = document.createElement("section");
  document.body.append(container);

  const ctrl = renderStoryWorkspace(container, makeStory(), {
    onStoryUpdated: () => {},
    onRefreshAll: () => {},
    onSelectStory: () => {},
    onToast: () => {},
    onOpenLightbox: () => {},
    onIdleClean: () => {
      idleCleanCount += 1;
    },
  });

  const bodyTa = container.querySelector(".ed-body");
  bodyTa.focus();
  assert.equal(ctrl.hasEditorFocus(), true);

  bodyTa.blur();
  await container.dispatch("focusout");
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(ctrl.hasEditorFocus(), false);
  assert.equal(idleCleanCount, 1, "onIdleClean fires once focus leaves clean editor");
  ctrl.destroy();
});

test("4. Appearance engine scales UI tokens, injects preset font link once, and toggles light/dark", () => {
  installDomGlobals();
  const prefs = applyAppearance({ scheme: "broadsheet", font: "editorial", copySize: 19 });
  assert.equal(prefs.scheme, "broadsheet");
  assert.equal(document.documentElement.dataset.theme, "light");
  assert.equal(document.documentElement.dataset.font, "editorial");
  assert.equal(document.documentElement.style.getPropertyValue("--copy-size"), "19px");

  // Re-applying editorial must not duplicate <link data-font-preset="editorial">
  applyAppearance({ font: "editorial" });
  const fontLinks = document.head.querySelectorAll('link[data-font-preset="editorial"]');
  assert.equal(fontLinks.length, 1);

  const toggled = toggleLightDark();
  assert.equal(toggled.scheme, "ink");
  assert.equal(document.documentElement.dataset.theme, "dark");

  const toggledBack = toggleLightDark();
  assert.equal(toggledBack.scheme, "broadsheet");
});

test("5. buildCmsTextFromFields formats clean CMS copy and strips stray markdown", () => {
  const out = buildCmsTextFromFields(
    "  ## **Headline**  ",
    "  *Subhead*  ",
    "Para 1 with **bold** and `code`\n\n\nPara 2  "
  );
  assert.equal(out, "Headline\nSubhead\n\nPara 1 with bold and code\n\nPara 2");
});

test("6. Interactive Ctrl+S after 409 Conflict rebases onto current revision when confirmed", async () => {
  installDomGlobals();
  const seenRevisions = [];
  globalThis.fetch = async (_url, opts = {}) => {
    const body = JSON.parse(opts.body);
    seenRevisions.push(body.expected_revision);
    if (body.expected_revision === 3) {
      return {
        ok: false,
        status: 409,
        headers: { get: () => "application/json" },
        json: async () => ({
          detail: "Story was modified in another session.",
          current: makeStory({ revision: 7, headline: "Server v7" }),
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      json: async () => makeStory({ revision: 8, headline: body.headline, editor_edited: true }),
    };
  };

  const container = document.createElement("section");
  document.body.append(container);
  const ctrl = renderStoryWorkspace(container, makeStory({ revision: 3 }), {
    onStoryUpdated: () => {},
    onRefreshAll: () => {},
    onSelectStory: () => {},
    onToast: () => {},
    onOpenLightbox: () => {},
  });

  const headlineTa = container.querySelector(".ed-headline");
  headlineTa.value = "Editor intentional override";
  await headlineTa.dispatch("input");
  await ctrl.flush();
  assert.deepEqual(seenRevisions, [3]);

  // Editor presses Ctrl+S and confirms overwrite -> rebases onto revision 7 and saves cleanly
  globalThis.window.confirm = () => true;
  await ctrl.saveEditsNow();
  assert.deepEqual(seenRevisions, [3, 7]);
  assert.equal(ctrl.isDirty(), false);
  ctrl.destroy();
});

test("7. Mail & Filters settings tab renders collect_since & lookback_days, populates local From Now, Clear, and saves", async () => {
  installDomGlobals();
  let savedPayloads = [];
  let currentSettings = {
    config: {
      mailbox: {
        poll_interval_seconds: 180,
        lookback_days: 7,
        collect_since: "2026-12-10T09:15:30",
        imap_folder: "INBOX",
        leave_untouched_in_inbox: true,
        optional_move_to_folder: "",
      },
      filtering: {
        allowed_senders: ["editor@newsroom.org"],
        blocked_senders: [],
        blocked_domains: [],
        blocked_subject_keywords: ["invoice"],
        inspect_forwarded_headers: true,
      },
      batch_trigger: {
        batch_trigger_count: 5,
        max_wait_minutes: 45,
        daily_flush_times: ["17:00"],
      },
      llm_providers: {
        model_chain: [{ provider: "gemini", model: "gemini-4-hydrogen" }],
      },
    },
    secrets: {
      imap_host: "imap.newsroom.org",
      imap_port: 993,
      email_address: "desk@newsroom.org",
      imap_password_set: true,
      gemini_key_set: true,
      gemini_key_hint: "...1234",
      openrouter_key_set: false,
      openrouter_key_hint: "",
      desk_pin_set: false,
    },
    style_guide: "# Rules",
    diagnostics: {},
  };

  globalThis.fetch = async (url, opts = {}) => {
    if (url === "/api/settings" && (!opts.method || opts.method === "GET")) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => structuredClone(currentSettings),
      };
    }
    if (url.startsWith("/api/activity")) {
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => ({ items: [] }),
      };
    }
    if (url === "/api/settings" && opts.method === "PUT") {
      const payload = JSON.parse(opts.body);
      savedPayloads.push(payload);
      currentSettings.config = structuredClone(payload.config);
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => structuredClone(currentSettings),
      };
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  const container = document.createElement("section");
  document.body.append(container);
  const toasts = [];
  let savedCount = 0;

  await renderSettingsView(container, {
    initialTab: "mail",
    onClose: () => {},
    onSaved: () => { savedCount += 1; },
    onToast: (m) => toasts.push(m),
  });

  const collectInput = container.querySelector("#set-collect-since");
  const lookbackInput = container.querySelector("#set-lookback-days");
  const fromNowBtn = container.querySelector("#btn-collect-since-now");
  const clearBtn = container.querySelector("#btn-collect-since-clear");
  assert.ok(collectInput, "collect_since input mounted");
  assert.ok(lookbackInput, "lookback_days input mounted");
  assert.equal(collectInput.getAttribute("type"), "datetime-local");
  assert.equal(collectInput.getAttribute("step"), "1");
  assert.equal(collectInput.value, "2026-12-10T09:15:30");
  assert.equal(lookbackInput.value, "7");

  // Click Clear -> empties value
  await clearBtn.dispatch("click");
  assert.equal(collectInput.value, "");

  // Click From Now -> populates local wall-clock YYYY-MM-DDTHH:MM:SS
  const before = new Date();
  await fromNowBtn.dispatch("click");
  const after = new Date();
  assert.match(collectInput.value, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/);
  const parsedLocal = new Date(collectInput.value);
  assert.ok(
    parsedLocal.getTime() >= before.getTime() - 1000 && parsedLocal.getTime() <= after.getTime() + 1000,
    `From Now timestamp ${collectInput.value} matches local wall-clock time`
  );
  const pickedCutoff = collectInput.value;

  // Edit lookback_days above 90 to verify clamping on save, and switch tabs to verify draft persistence
  lookbackInput.value = "120";
  await lookbackInput.dispatch("input");

  const tabs = container.querySelectorAll(".subtab");
  const aiTabBtn = tabs.find((b) => b.textContent === "AI & Batching");
  const mailTabBtn = tabs.find((b) => b.textContent === "Mail & Filters");
  await aiTabBtn.dispatch("click");
  const mailTabBtnAfter = container.querySelectorAll(".subtab").find((b) => b.textContent === "Mail & Filters");
  assert.ok(mailTabBtn || mailTabBtnAfter);
  await mailTabBtnAfter.dispatch("click");

  assert.equal(container.querySelector("#set-collect-since").value, pickedCutoff);
  assert.equal(container.querySelector("#set-lookback-days").value, "120");

  // Submit form -> PUT /api/settings persists collect_since and clamps lookback_days to 90
  const form = container.querySelector("form");
  await form.dispatch("submit");
  assert.equal(savedPayloads.length, 1);
  assert.equal(savedPayloads[0].config.mailbox.collect_since, pickedCutoff);
  assert.equal(savedPayloads[0].config.mailbox.lookback_days, 90);
  assert.equal(savedCount, 1);
});
