// web/js/settings.js — Clean 5-Tab Settings Panel (Appearance, Mail, AI, Style Guide, Activity)

import { api } from "./api.js";
import {
  COLOR_SCHEMES,
  DENSITY_OPTIONS,
  FONT_PRESETS,
  MEASURE_OPTIONS,
  TRACKING_OPTIONS,
  applyAppearance,
  ensureAllPresetFontsLoaded,
  getFontPreset,
  getSchemeMeta,
  loadAppearance,
  resetAppearance,
} from "./appearance.js";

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

function linesToList(text) {
  return text
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export async function renderSettingsView(
  container,
  { onClose, onSaved, onToast, initialTab = "appearance", onTabChange = null }
) {
  container.replaceChildren();
  let activeTab = initialTab || "appearance";
  let data = null;
  let activityItems = [];

  try {
    [data, { items: activityItems }] = await Promise.all([api.getSettings(), api.activity(80)]);
  } catch (err) {
    container.append(el("div", { className: "settings-inner" }, el("p", { className: "form-error", textContent: err.message })));
    return;
  }

  function render() {
    container.replaceChildren();
    const inner = el("div", { className: "settings-inner" });
    inner.append(
      el(
        "div",
        { className: "settings-header" },
        el("h1", { textContent: "Desk Settings" }),
        el("button", { className: "btn btn-secondary", type: "button", textContent: "Back to Desk", onClick: onClose })
      )
    );

    const tabs = [
      ["appearance", "Appearance"],
      ["mail", "Mail & Filters"],
      ["ai", "AI & Batching"],
      ["style", "Style Guide"],
      ["activity", "Activity & Health"],
    ];
    const tabBar = el("div", { className: "settings-tabs", role: "tablist" });
    for (const [key, label] of tabs) {
      tabBar.append(
        el("button", {
          className: `subtab${activeTab === key ? " is-active" : ""}`,
          type: "button",
          role: "tab",
          "aria-selected": String(activeTab === key),
          textContent: label,
          onClick: () => {
            activeTab = key;
            if (onTabChange) onTabChange(key);
            render();
          },
        })
      );
    }
    inner.append(tabBar);

    if (activeTab === "appearance") inner.append(buildAppearanceTab());
    else if (activeTab === "mail") inner.append(buildMailTab());
    else if (activeTab === "ai") inner.append(buildAiTab());
    else if (activeTab === "style") inner.append(buildStyleTab());
    else inner.append(buildActivityTab());

    container.append(inner);
  }

  function buildAppearanceTab() {
    ensureAllPresetFontsLoaded();
    let prefs = loadAppearance();
    const wrap = el("div", { className: "settings-form" });

    // Live editorial preview (sticky on desktop so changes stay visible while adjusting controls)
    const previewMetaRight = el("span", { className: "mono-meta" });
    const previewArticle = el(
      "div",
      { className: "preview-article" },
      el("h3", {
        className: "preview-headline",
        textContent: "Apex Green Bank signs Tk5,000 crore solar financing pact",
      }),
      el("p", {
        className: "preview-subhead",
        textContent: "Programme covers 120 export-oriented factories across four industrial belts",
      }),
      el("p", {
        className: "preview-body",
        textContent:
          "DHAKA — Apex Green Bank PLC and SolarGrid Ltd signed a Tk5,000 crore clean-energy financing agreement at Pan Pacific Sonargaon on 26 November to expand rooftop solar generation across Bangladesh, said a press release.",
      }),
      el("p", {
        className: "preview-bn",
        textContent: "যাচাই: মোঃ শফিকুল ইসলাম (যুগ্ম সচিব) · ১২৫টি কারখানা",
      })
    );
    const previewCard = el(
      "div",
      { className: "appearance-preview", "aria-label": "Live editorial typography preview" },
      el(
        "div",
        { className: "preview-meta" },
        el("span", { className: "mono-meta", textContent: "PR-20261209-012 · EN · Live Preview" }),
        previewMetaRight
      ),
      previewArticle
    );
    const previewSticky = el("div", { className: "appearance-preview-sticky" }, previewCard);

    // 1. Color Scheme Picker
    const schemeCards = new Map();
    const schemeGrid = el("div", { className: "scheme-grid", role: "radiogroup", "aria-label": "Color scheme" });
    for (const scheme of COLOR_SCHEMES) {
      const thumb = el("div", { className: "scheme-thumb" });
      thumb.style.borderColor = scheme.swatches.border;
      thumb.style.backgroundColor = scheme.swatches.bg;

      const rail = el("div", { className: "scheme-thumb-rail" });
      rail.style.backgroundColor = scheme.swatches.rail;
      rail.style.borderRightColor = scheme.swatches.border;
      const r1 = el("div", { className: "scheme-bar" });
      r1.style.backgroundColor = scheme.swatches.ink;
      const r2 = el("div", { className: "scheme-bar scheme-bar-short" });
      r2.style.backgroundColor = scheme.swatches.ink;
      rail.append(r1, r2);

      const canvas = el("div", { className: "scheme-thumb-canvas" });
      canvas.style.backgroundColor = scheme.swatches.bg;
      const c1 = el("div", { className: "scheme-bar" });
      c1.style.backgroundColor = scheme.swatches.ink;
      const c2 = el("div", { className: "scheme-pill" });
      c2.style.backgroundColor = scheme.swatches.accent;
      canvas.append(c1, c2);

      thumb.append(rail, canvas);

      const card = el(
        "button",
        {
          type: "button",
          className: "scheme-card",
          role: "radio",
          onClick: () => {
            prefs = applyAppearance({ scheme: scheme.id }, { suppressTransition: true });
            syncControls();
          },
        },
        thumb,
        el("div", { className: "scheme-card-title", textContent: scheme.name }),
        el("div", { className: "scheme-card-note", textContent: scheme.note })
      );
      schemeCards.set(scheme.id, card);
      schemeGrid.append(card);
    }

    // 2. Font Family Picker
    const fontCards = new Map();
    const fontGrid = el("div", { className: "font-grid", role: "radiogroup", "aria-label": "Font family" });
    for (const preset of FONT_PRESETS) {
      const specimen = el("div", { className: "font-specimen", textContent: "Aa" });
      specimen.style.fontFamily = preset.copyStack;

      const card = el(
        "button",
        {
          type: "button",
          className: "font-card",
          role: "radio",
          onClick: () => {
            prefs = applyAppearance({ font: preset.id });
            syncControls();
          },
        },
        specimen,
        el("div", { className: "font-name", textContent: preset.name }),
        el("div", { className: "font-note", textContent: preset.subtitle })
      );
      fontCards.set(preset.id, card);
      fontGrid.append(card);
    }

    // 3. Text Size & Spacing Controls
    const sizeValEl = el("span", { className: "control-value" });
    const sizeSlider = el("input", {
      type: "range",
      className: "range-input",
      min: "14",
      max: "22",
      step: "1",
      "aria-label": "Font size in pixels",
    });
    sizeSlider.addEventListener("input", () => {
      prefs = applyAppearance({ copySize: Number(sizeSlider.value) });
      syncControls();
    });
    const sizeMinus = el("button", {
      type: "button",
      className: "stepper-btn",
      "aria-label": "Decrease font size",
      textContent: "-",
      onClick: () => {
        prefs = applyAppearance({ copySize: prefs.copySize - 1 });
        syncControls();
      },
    });
    const sizePlus = el("button", {
      type: "button",
      className: "stepper-btn",
      "aria-label": "Increase font size",
      textContent: "+",
      onClick: () => {
        prefs = applyAppearance({ copySize: prefs.copySize + 1 });
        syncControls();
      },
    });

    const lhValEl = el("span", { className: "control-value" });
    const lhSlider = el("input", {
      type: "range",
      className: "range-input",
      min: "1.45",
      max: "2.15",
      step: "0.05",
      "aria-label": "Line spacing",
    });
    lhSlider.addEventListener("input", () => {
      prefs = applyAppearance({ lineHeight: Number(lhSlider.value) });
      syncControls();
    });
    const lhMinus = el("button", {
      type: "button",
      className: "stepper-btn",
      "aria-label": "Decrease line spacing",
      textContent: "-",
      onClick: () => {
        prefs = applyAppearance({ lineHeight: Number((prefs.lineHeight - 0.05).toFixed(2)) });
        syncControls();
      },
    });
    const lhPlus = el("button", {
      type: "button",
      className: "stepper-btn",
      "aria-label": "Increase line spacing",
      textContent: "+",
      onClick: () => {
        prefs = applyAppearance({ lineHeight: Number((prefs.lineHeight + 0.05).toFixed(2)) });
        syncControls();
      },
    });

    const trackingBtns = new Map();
    const trackingGroup = el("div", { className: "segmented-group", role: "radiogroup", "aria-label": "Letter spacing" });
    for (const opt of TRACKING_OPTIONS) {
      const btn = el("button", {
        type: "button",
        className: "seg-btn",
        role: "radio",
        textContent: opt.label,
        onClick: () => {
          prefs = applyAppearance({ letterSpacing: opt.id });
          syncControls();
        },
      });
      trackingBtns.set(opt.id, btn);
      trackingGroup.append(btn);
    }

    const densityBtns = new Map();
    const densityGroup = el("div", { className: "segmented-group", role: "radiogroup", "aria-label": "Layout spacing" });
    for (const opt of DENSITY_OPTIONS) {
      const btn = el("button", {
        type: "button",
        className: "seg-btn",
        role: "radio",
        textContent: opt.label,
        onClick: () => {
          prefs = applyAppearance({ density: opt.id });
          syncControls();
        },
      });
      densityBtns.set(opt.id, btn);
      densityGroup.append(btn);
    }

    const measureBtns = new Map();
    const measureGroup = el("div", { className: "segmented-group", role: "radiogroup", "aria-label": "Reading width" });
    for (const opt of MEASURE_OPTIONS) {
      const btn = el("button", {
        type: "button",
        className: "seg-btn",
        role: "radio",
        textContent: opt.label,
        onClick: () => {
          prefs = applyAppearance({ measure: opt.id });
          syncControls();
        },
      });
      measureBtns.set(opt.id, btn);
      measureGroup.append(btn);
    }

    const controlsGrid = el(
      "div",
      { className: "appearance-controls-grid" },
      el(
        "div",
        { className: "control-card" },
        el("div", { className: "control-head" }, el("span", { className: "field-label", textContent: "Font Size" }), sizeValEl),
        el("div", { className: "range-row" }, sizeMinus, sizeSlider, sizePlus)
      ),
      el(
        "div",
        { className: "control-card" },
        el("div", { className: "control-head" }, el("span", { className: "field-label", textContent: "Line Spacing" }), lhValEl),
        el("div", { className: "range-row" }, lhMinus, lhSlider, lhPlus)
      ),
      el(
        "div",
        { className: "control-card" },
        el("div", { className: "control-head" }, el("span", { className: "field-label", textContent: "Letter Spacing" })),
        trackingGroup
      ),
      el(
        "div",
        { className: "control-card" },
        el("div", { className: "control-head" }, el("span", { className: "field-label", textContent: "Layout Spacing" })),
        densityGroup
      ),
      el(
        "div",
        { className: "control-card control-card-wide" },
        el("div", { className: "control-head" }, el("span", { className: "field-label", textContent: "Reading Line Width" })),
        measureGroup
      )
    );

    const resetBtn = el("button", {
      type: "button",
      className: "btn btn-secondary",
      textContent: "Reset to Defaults",
      onClick: () => {
        prefs = resetAppearance();
        syncControls();
        onToast("Appearance reset to defaults.");
      },
    });

    function syncControls() {
      const schemeMeta = getSchemeMeta(prefs.scheme);
      const fontMeta = getFontPreset(prefs.font);
      previewMetaRight.textContent = `${schemeMeta.name} · ${fontMeta.name} · ${prefs.copySize}px / ${prefs.lineHeight.toFixed(2)}`;
      previewArticle.classList.toggle("is-full-measure", prefs.measure === "full");

      for (const [id, node] of schemeCards) {
        const active = id === prefs.scheme;
        node.classList.toggle("is-active", active);
        node.setAttribute("aria-checked", String(active));
      }
      for (const [id, node] of fontCards) {
        const active = id === prefs.font;
        node.classList.toggle("is-active", active);
        node.setAttribute("aria-checked", String(active));
      }

      sizeSlider.value = String(prefs.copySize);
      sizeValEl.textContent = `${prefs.copySize}px`;
      sizeMinus.disabled = prefs.copySize <= 14;
      sizePlus.disabled = prefs.copySize >= 22;

      lhSlider.value = prefs.lineHeight.toFixed(2);
      lhValEl.textContent = prefs.lineHeight.toFixed(2);
      lhMinus.disabled = prefs.lineHeight <= 1.45;
      lhPlus.disabled = prefs.lineHeight >= 2.15;

      for (const [id, btn] of trackingBtns) {
        const active = id === prefs.letterSpacing;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-checked", String(active));
      }
      for (const [id, btn] of densityBtns) {
        const active = id === prefs.density;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-checked", String(active));
      }
      for (const [id, btn] of measureBtns) {
        const active = id === prefs.measure;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-checked", String(active));
      }
    }

    syncControls();

    const onExternalAppearance = (e) => {
      if (!wrap.isConnected) {
        window.removeEventListener("opendesk:appearance-changed", onExternalAppearance);
        return;
      }
      prefs = e.detail;
      syncControls();
    };
    window.addEventListener("opendesk:appearance-changed", onExternalAppearance);

    wrap.append(
      previewSticky,
      el(
        "div",
        { className: "appearance-section" },
        el("div", { className: "appearance-section-head" }, el("h2", { textContent: "Color Scheme" })),
        schemeGrid
      ),
      el(
        "div",
        { className: "appearance-section" },
        el("div", { className: "appearance-section-head" }, el("h2", { textContent: "Font Family" })),
        fontGrid
      ),
      el(
        "div",
        { className: "appearance-section" },
        el("div", { className: "appearance-section-head" }, el("h2", { textContent: "Text & Spacing" })),
        controlsGrid
      ),
      el(
        "div",
        { className: "form-actions" },
        resetBtn,
        el("span", { className: "field-hint", textContent: "Changes apply immediately and are saved in this browser." })
      )
    );
    return wrap;
  }

  function buildMailTab() {
    const cfg = data.config;
    const sec = data.secrets;
    const form = el("form", { className: "settings-form" });

    const hostInput = el("input", { className: "input", type: "text", value: sec.imap_host || "imap.gmail.com" });
    const portInput = el("input", { className: "input", type: "number", value: String(sec.imap_port || 993) });
    const emailInput = el("input", { className: "input", type: "email", value: sec.email_address || "" });
    const passInput = el("input", {
      className: "input",
      type: "password",
      placeholder: sec.imap_password_set ? "Password saved (leave blank to keep)" : "16-char App Password",
    });
    const folderInput = el("input", { className: "input", type: "text", value: cfg.mailbox.imap_folder || "INBOX" });
    const pollInput = el("input", { className: "input", type: "number", min: "15", value: String(cfg.mailbox.poll_interval_seconds) });

    const allowedArea = el("textarea", {
      className: "textarea",
      rows: 4,
      placeholder: "editor@newsroom.org\ndesk@newsroom.org",
    });
    allowedArea.value = (cfg.filtering.allowed_senders || []).join("\n");

    const blockedKwInput = el("input", {
      className: "input",
      type: "text",
      value: (cfg.filtering.blocked_subject_keywords || []).join(", "),
    });

    const untouchedCb = el("input", { type: "checkbox", checked: Boolean(cfg.mailbox.leave_untouched_in_inbox) });
    const fwdCb = el("input", { type: "checkbox", checked: Boolean(cfg.filtering.inspect_forwarded_headers) });
    const testResult = el("span", { className: "field-hint" });
    const errEl = el("p", { className: "form-error", hidden: true });

    const testBtn = el("button", {
      className: "btn btn-secondary",
      type: "button",
      textContent: "Test IMAP Connection",
      onClick: async () => {
        testBtn.disabled = true;
        testResult.textContent = "Testing...";
        try {
          const res = await api.testImap({
            imap_host: hostInput.value.trim(),
            imap_port: Number(portInput.value || 993),
            email_address: emailInput.value.trim(),
            email_password: passInput.value || undefined,
            imap_folder: folderInput.value.trim() || "INBOX",
          });
          testResult.className = res.ok ? "form-ok" : "form-error";
          testResult.textContent = res.message;
        } catch (err) {
          testResult.className = "form-error";
          testResult.textContent = err.message;
        } finally {
          testBtn.disabled = false;
        }
      },
    });

    const saveBtn = el("button", { className: "btn btn-primary", type: "submit", textContent: "Save Mail Settings" });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.hidden = true;
      saveBtn.disabled = true;
      try {
        const nextCfg = structuredClone(data.config);
        nextCfg.mailbox.imap_folder = folderInput.value.trim() || "INBOX";
        nextCfg.mailbox.poll_interval_seconds = Math.max(15, Number(pollInput.value || 180));
        nextCfg.mailbox.leave_untouched_in_inbox = untouchedCb.checked;
        nextCfg.filtering.allowed_senders = linesToList(allowedArea.value);
        nextCfg.filtering.blocked_subject_keywords = linesToList(blockedKwInput.value);
        nextCfg.filtering.inspect_forwarded_headers = fwdCb.checked;

        const secUpdates = {
          IMAP_HOST: hostInput.value.trim(),
          IMAP_PORT: String(Number(portInput.value || 993)),
          EMAIL_ADDRESS: emailInput.value.trim(),
        };
        if (passInput.value) secUpdates.EMAIL_PASSWORD = passInput.value;

        data = await api.saveSettings({ config: nextCfg, secrets: secUpdates });
        onToast("Mail & filter settings saved.");
        onSaved();
        render();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.hidden = false;
      } finally {
        saveBtn.disabled = false;
      }
    });

    form.append(
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "IMAP Host" }), hostInput),
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "IMAP Port" }), portInput)
      ),
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "Mailbox Email" }), emailInput),
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "App Password" }), passInput)
      ),
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "IMAP Folder" }), folderInput),
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "Poll Interval (seconds)" }), pollInput)
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "Allowed Senders (one email per line)" }),
        allowedArea
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "Blocked Subject Keywords (comma-separated)" }),
        blockedKwInput
      ),
      el("label", { className: "checkbox-row" }, untouchedCb, el("span", { textContent: "Leave emails unread & untouched in inbox (BODY.PEEK read-only)" })),
      el("label", { className: "checkbox-row" }, fwdCb, el("span", { textContent: "Inspect inner Forwarded-From headers against blacklists" })),
      errEl,
      el("div", { className: "form-actions" }, saveBtn, testBtn, testResult)
    );
    return form;
  }

  function buildAiTab() {
    const cfg = data.config;
    const sec = data.secrets;
    const form = el("form", { className: "settings-form" });

    const geminiInput = el("input", {
      className: "input",
      type: "password",
      placeholder: sec.gemini_key_set ? `Saved (${sec.gemini_key_hint}) — leave blank to keep` : "Paste Google AI Studio API key",
    });
    const openrouterInput = el("input", {
      className: "input",
      type: "password",
      placeholder: sec.openrouter_key_set ? `Saved (${sec.openrouter_key_hint}) — leave blank to keep` : "Optional OpenRouter failover key",
    });
    const pinInput = el("input", {
      className: "input",
      type: "password",
      placeholder: sec.desk_pin_set ? "LAN PIN saved — leave blank to keep" : "Optional 6-digit PIN for --lan mode",
    });

    const trigCount = el("input", { className: "input", type: "number", min: "1", value: String(cfg.batch_trigger.batch_trigger_count) });
    const waitMin = el("input", { className: "input", type: "number", min: "0", step: "1", value: String(cfg.batch_trigger.max_wait_minutes) });
    const flushTimes = el("input", { className: "input", type: "text", value: (cfg.batch_trigger.daily_flush_times || []).join(", ") });
    const modelChainArea = el("textarea", {
      className: "textarea",
      rows: 4,
      placeholder: "gemini/gemini-4-hydrogen\ngemini/gemini-3.8-flash\ngemini/gemini-3.5-flash-lite\nopenrouter/openrouter/free",
    });
    modelChainArea.value = (cfg.llm_providers.model_chain || [])
      .map((m) => `${m.provider}/${m.model}`)
      .join("\n");
    const errEl = el("p", { className: "form-error", hidden: true });
    const saveBtn = el("button", { className: "btn btn-primary", type: "submit", textContent: "Save AI & Batch Settings" });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.hidden = true;
      saveBtn.disabled = true;
      try {
        const nextCfg = structuredClone(data.config);
        nextCfg.batch_trigger.batch_trigger_count = Math.max(1, Number(trigCount.value || 5));
        nextCfg.batch_trigger.max_wait_minutes = Math.max(0, Number(waitMin.value || 45));
        nextCfg.batch_trigger.daily_flush_times = linesToList(flushTimes.value);

        const parsedChain = modelChainArea.value
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean)
          .map((line) => {
            const slash = line.indexOf("/");
            if (slash <= 0 || slash === line.length - 1) {
              throw new Error(`Invalid model entry '${line}'. Use provider/model (e.g. gemini/gemini-4-hydrogen).`);
            }
            return {
              provider: line.slice(0, slash).trim().toLowerCase(),
              model: line.slice(slash + 1).trim(),
            };
          });
        nextCfg.llm_providers.model_chain = parsedChain;

        const secUpdates = {};
        if (geminiInput.value.trim()) secUpdates.GEMINI_API_KEY = geminiInput.value.trim();
        if (openrouterInput.value.trim()) secUpdates.OPENROUTER_API_KEY = openrouterInput.value.trim();
        if (pinInput.value.trim()) secUpdates.DESK_PIN = pinInput.value.trim();

        data = await api.saveSettings({
          config: nextCfg,
          secrets: Object.keys(secUpdates).length ? secUpdates : null,
        });
        onToast("AI & batch settings saved.");
        onSaved();
        render();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.hidden = false;
      } finally {
        saveBtn.disabled = false;
      }
    });

    form.append(
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "Gemini API Key (Google AI Studio)" }),
        geminiInput
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "OpenRouter API Key (optional failover)" }),
        openrouterInput
      ),
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "Batch Trigger Count (PRs)" }), trigCount),
        el("div", { className: "field-group" }, el("label", { className: "field-label", textContent: "Max Wait Timeout (minutes)" }), waitMin)
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "Model Failover Chain (provider/model, one per line)" }),
        modelChainArea
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "Daily Flush Times (HH:MM, comma-separated)" }),
        flushTimes
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "Shared LAN Desk PIN (used only with --lan)" }),
        pinInput
      ),
      errEl,
      el("div", { className: "form-actions" }, saveBtn)
    );
    return form;
  }

  function buildStyleTab() {
    const form = el("form", { className: "settings-form" });
    const area = el("textarea", { className: "textarea", rows: 20 });
    area.value = data.style_guide || "";
    const errEl = el("p", { className: "form-error", hidden: true });
    const saveBtn = el("button", { className: "btn btn-primary", type: "submit", textContent: "Save Style Guide" });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.hidden = true;
      saveBtn.disabled = true;
      try {
        data = await api.saveSettings({ style_guide: area.value });
        onToast("Style guide updated.");
      } catch (err) {
        errEl.textContent = err.message;
        errEl.hidden = false;
      } finally {
        saveBtn.disabled = false;
      }
    });

    form.append(
      el("div", { className: "field-group" },
        el("label", { className: "field-label", textContent: "style_guide.md — British English House Rules" }),
        area
      ),
      errEl,
      el("div", { className: "form-actions" }, saveBtn)
    );
    return form;
  }

  function buildActivityTab() {
    const wrap = el("div", { className: "settings-form" });
    const diag = data.diagnostics || {};
    const info = el(
      "div",
      { className: "setup-checklist" },
      el("div", { className: "setup-check-row" },
        el("span", { className: `dot ${diag.libreoffice_path ? "dot-ok" : "dot-warn"}` }),
        el("span", { textContent: diag.libreoffice_path ? `LibreOffice: ${diag.libreoffice_path}` : "LibreOffice not found (legacy .doc/.rtf conversion unavailable)" })
      ),
      el("div", { className: "setup-check-row" },
        el("span", { className: "dot dot-ok" }),
        el("span", { textContent: `Config: ${diag.config_source || "config.json"}` })
      )
    );
    wrap.append(info);

    const table = el("table", { className: "activity-table" });
    table.append(
      el("thead", {},
        el("tr", {},
          el("th", { textContent: "Time" }),
          el("th", { textContent: "Event" }),
          el("th", { textContent: "Detail" })
        )
      )
    );
    const tbody = el("tbody");
    if (activityItems.length === 0) {
      tbody.append(el("tr", {}, el("td", { colSpan: "3", className: "field-hint", textContent: "No activity recorded yet." })));
    } else {
      for (const item of activityItems) {
        tbody.append(
          el("tr", {},
            el("td", { className: "mono-meta", textContent: (item.created_at || "").replace("T", " ") }),
            el("td", { className: "mono-meta", textContent: item.stage }),
            el("td", { textContent: item.message })
          )
        );
      }
    }
    table.append(tbody);
    wrap.append(el("div", { className: "table-scroll" }, table));
    return wrap;
  }

  render();
}
