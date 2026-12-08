// web/js/settings.js — Clean 4-Tab Settings Panel (Mail, AI, Style Guide, Activity)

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

function linesToList(text) {
  return text
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export async function renderSettingsView(container, { onClose, onSaved, onToast }) {
  container.replaceChildren();
  let activeTab = "mail";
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
          textContent: label,
          onClick: () => {
            activeTab = key;
            render();
          },
        })
      );
    }
    inner.append(tabBar);

    if (activeTab === "mail") inner.append(buildMailTab());
    else if (activeTab === "ai") inner.append(buildAiTab());
    else if (activeTab === "style") inner.append(buildStyleTab());
    else inner.append(buildActivityTab());

    container.append(inner);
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
