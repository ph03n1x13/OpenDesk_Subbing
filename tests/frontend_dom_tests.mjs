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
        if (p.startsWith(".") && node.classList.contains(p.slice(1))) {
          matches.push(node);
          break;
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
