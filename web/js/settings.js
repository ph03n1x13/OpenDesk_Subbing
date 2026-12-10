// web/js/settings.js — Clean 5-Tab Settings Panel (Appearance, Mail, AI, Style Guide, Activity)

import { api } from "./api.js";
import { el, linesToList } from "./dom.js";
import { buildAppearanceSettingsTab } from "./settings_appearance.js";

function formatLocalDateTimeSeconds(d = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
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

  // Persist unsaved form drafts across tab switches until saved
  let mailDraft = null;
  let aiDraft = null;
  let styleDraft = null;

  function resetMailDraft() {
    const cfg = data.config;
    const sec = data.secrets;
    mailDraft = {
      host: sec.imap_host || "",
      port: String(sec.imap_port || 993),
      email: sec.email_address || "",
      password: "",
      clearPassword: false,
      folder: cfg.mailbox.imap_folder || "INBOX",
      moveFolder: cfg.mailbox.optional_move_to_folder || "",
      pollInterval: String(cfg.mailbox.poll_interval_seconds),
      collectSince: cfg.mailbox.collect_since || "",
      lookbackDays: String(cfg.mailbox.lookback_days || 5),
      allowedSenders: (cfg.filtering.allowed_senders || []).join("\n"),
      blockedKw: (cfg.filtering.blocked_subject_keywords || []).join(", "),
      leaveUntouched: Boolean(cfg.mailbox.leave_untouched_in_inbox),
      inspectFwd: Boolean(cfg.filtering.inspect_forwarded_headers),
    };
  }

  function resetAiDraft() {
    const cfg = data.config;
    aiDraft = {
      geminiKey: "",
      clearGeminiKey: false,
      openrouterKey: "",
      clearOpenrouterKey: false,
      deskPin: "",
      clearDeskPin: false,
      trigCount: String(cfg.batch_trigger.batch_trigger_count),
      waitMin: String(cfg.batch_trigger.max_wait_minutes),
      flushTimes: (cfg.batch_trigger.daily_flush_times || []).join(", "),
      modelChain: (cfg.llm_providers.model_chain || [])
        .map((m) => `${m.provider}/${m.model}`)
        .join("\n"),
    };
  }

  function resetStyleDraft() {
    styleDraft = data.style_guide || "";
  }

  resetMailDraft();
  resetAiDraft();
  resetStyleDraft();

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

    const cfgErr = data.diagnostics && data.diagnostics.config_error;
    if (cfgErr) {
      inner.append(
        el(
          "div",
          { className: "banner banner-issue" },
          el(
            "div",
            { className: "banner-title-row" },
            el("span", { className: "dot dot-warn" }),
            el("div", { className: "banner-title", textContent: "config.json needs attention" })
          ),
          el("div", { className: "banner-detail", textContent: `${cfgErr} — saving Mail or AI settings will write a valid config.json.` })
        )
      );
    }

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

  const buildAppearanceTab = () => buildAppearanceSettingsTab({ onToast });

  function buildMailTab() {
    const sec = data.secrets;
    const form = el("form", { className: "settings-form", autocomplete: "off" });

    const hostInput = el("input", {
      id: "set-imap-host",
      className: "input",
      type: "text",
      placeholder: "imap.gmail.com",
      value: mailDraft.host,
    });
    hostInput.addEventListener("input", () => { mailDraft.host = hostInput.value; });

    const portInput = el("input", {
      id: "set-imap-port",
      className: "input",
      type: "number",
      value: mailDraft.port,
    });
    portInput.addEventListener("input", () => { mailDraft.port = portInput.value; });

    const emailInput = el("input", {
      id: "set-imap-email",
      className: "input",
      type: "email",
      autocomplete: "off",
      placeholder: "pr.inbox@newsroom.org",
      value: mailDraft.email,
    });
    emailInput.addEventListener("input", () => { mailDraft.email = emailInput.value; });

    const passInput = el("input", {
      id: "set-imap-pass",
      className: "input",
      type: "password",
      autocomplete: "new-password",
      placeholder: sec.imap_password_set ? "Password saved (leave blank to keep)" : "16-char App Password",
    });
    passInput.value = mailDraft.password;
    passInput.addEventListener("input", () => {
      mailDraft.password = passInput.value;
      if (passInput.value) {
        mailDraft.clearPassword = false;
        if (clearPassCb) clearPassCb.checked = false;
      }
    });

    const clearPassCb = sec.imap_password_set
      ? el("input", { id: "set-clear-imap-pass", type: "checkbox", checked: mailDraft.clearPassword })
      : null;
    if (clearPassCb) {
      clearPassCb.addEventListener("change", () => {
        mailDraft.clearPassword = clearPassCb.checked;
        if (clearPassCb.checked) {
          passInput.value = "";
          mailDraft.password = "";
        }
      });
    }

    const folderInput = el("input", {
      id: "set-imap-folder",
      className: "input",
      type: "text",
      value: mailDraft.folder,
    });
    folderInput.addEventListener("input", () => { mailDraft.folder = folderInput.value; });

    const pollInput = el("input", {
      id: "set-poll-interval",
      className: "input",
      type: "number",
      min: "15",
      value: mailDraft.pollInterval,
    });
    pollInput.addEventListener("input", () => { mailDraft.pollInterval = pollInput.value; });

    const collectSinceInput = el("input", {
      id: "set-collect-since",
      className: "input",
      type: "datetime-local",
      step: "1",
      value: mailDraft.collectSince,
    });
    collectSinceInput.addEventListener("input", () => {
      mailDraft.collectSince = collectSinceInput.value;
    });

    const fromNowBtn = el("button", {
      id: "btn-collect-since-now",
      className: "btn btn-secondary",
      type: "button",
      textContent: "From Now",
      onClick: () => {
        const nowStr = formatLocalDateTimeSeconds();
        collectSinceInput.value = nowStr;
        mailDraft.collectSince = nowStr;
      },
    });

    const clearCutoffBtn = el("button", {
      id: "btn-collect-since-clear",
      className: "btn btn-secondary",
      type: "button",
      textContent: "Clear",
      onClick: () => {
        collectSinceInput.value = "";
        mailDraft.collectSince = "";
      },
    });

    const lookbackInput = el("input", {
      id: "set-lookback-days",
      className: "input",
      type: "number",
      min: "1",
      max: "90",
      value: mailDraft.lookbackDays,
    });
    lookbackInput.addEventListener("input", () => {
      mailDraft.lookbackDays = lookbackInput.value;
    });

    const allowedArea = el("textarea", {
      id: "set-allowed-senders",
      className: "textarea",
      rows: 4,
      placeholder: "editor@newsroom.org\ndesk@newsroom.org",
    });
    allowedArea.value = mailDraft.allowedSenders;
    allowedArea.addEventListener("input", () => { mailDraft.allowedSenders = allowedArea.value; });

    const blockedKwInput = el("input", {
      id: "set-blocked-kw",
      className: "input",
      type: "text",
      value: mailDraft.blockedKw,
    });
    blockedKwInput.addEventListener("input", () => { mailDraft.blockedKw = blockedKwInput.value; });

    const moveFolderInput = el("input", {
      id: "set-move-folder",
      className: "input",
      type: "text",
      placeholder: "e.g. Processed_PRs (leave blank to keep in inbox as read)",
      value: mailDraft.moveFolder,
      disabled: mailDraft.leaveUntouched,
    });
    moveFolderInput.addEventListener("input", () => { mailDraft.moveFolder = moveFolderInput.value; });

    const untouchedCb = el("input", { id: "set-leave-untouched", type: "checkbox", checked: mailDraft.leaveUntouched });
    untouchedCb.addEventListener("change", () => {
      mailDraft.leaveUntouched = untouchedCb.checked;
      moveFolderInput.disabled = untouchedCb.checked;
    });

    const fwdCb = el("input", { id: "set-inspect-fwd", type: "checkbox", checked: mailDraft.inspectFwd });
    fwdCb.addEventListener("change", () => { mailDraft.inspectFwd = fwdCb.checked; });

    const testResult = el("span", { className: "field-hint" });
    const errEl = el("p", { className: "form-error", hidden: true });

    const testBtn = el("button", {
      className: "btn btn-secondary",
      type: "button",
      textContent: "Test IMAP Connection",
      onClick: async () => {
        testBtn.disabled = true;
        testResult.className = "field-hint";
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
        nextCfg.mailbox.collect_since = collectSinceInput.value.trim();
        const rawLookback = Number(lookbackInput.value);
        nextCfg.mailbox.lookback_days = Math.min(
          90,
          Math.max(1, Math.trunc(Number.isFinite(rawLookback) && lookbackInput.value.trim() !== "" ? rawLookback : 5))
        );
        nextCfg.mailbox.leave_untouched_in_inbox = untouchedCb.checked;
        nextCfg.mailbox.optional_move_to_folder = moveFolderInput.value.trim();
        nextCfg.filtering.allowed_senders = linesToList(allowedArea.value);
        nextCfg.filtering.blocked_subject_keywords = linesToList(blockedKwInput.value);
        nextCfg.filtering.inspect_forwarded_headers = fwdCb.checked;

        // Only write changed IMAP secrets so saving filters never clobbers or writes placeholder hosts
        const secUpdates = {};
        const nextHost = hostInput.value.trim();
        const nextPort = String(Number(portInput.value || 993));
        const nextEmail = emailInput.value.trim();
        if (nextHost !== (sec.imap_host || "")) secUpdates.IMAP_HOST = nextHost;
        if (nextPort !== String(sec.imap_port || 993)) secUpdates.IMAP_PORT = nextPort;
        if (nextEmail !== (sec.email_address || "")) secUpdates.EMAIL_ADDRESS = nextEmail;
        if (passInput.value) secUpdates.EMAIL_PASSWORD = passInput.value;
        else if (mailDraft.clearPassword) secUpdates.EMAIL_PASSWORD = "";

        data = await api.saveSettings({
          config: nextCfg,
          secrets: Object.keys(secUpdates).length ? secUpdates : null,
        });
        resetMailDraft();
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
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-imap-host", textContent: "IMAP Host" }), hostInput),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-imap-port", textContent: "IMAP Port" }), portInput)
      ),
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-imap-email", textContent: "Mailbox Email" }), emailInput),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-imap-pass", textContent: "App Password" }), passInput)
      ),
      clearPassCb
        ? el("label", { className: "checkbox-row", for: "set-clear-imap-pass" }, clearPassCb, el("span", { textContent: "Clear saved mailbox password" }))
        : null,
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-imap-folder", textContent: "IMAP Folder" }), folderInput),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-poll-interval", textContent: "Poll Interval (seconds)" }), pollInput)
      ),
      el("div", { className: "field-row" },
        el("div", { className: "field-group" },
          el("label", { className: "field-label", for: "set-collect-since", textContent: "Collect PRs From (Start Date & Time)" }),
          el("div", { className: "range-row", style: "gap: 8px;" }, collectSinceInput, fromNowBtn, clearCutoffBtn),
          el("span", { className: "field-hint", textContent: "Only emails received at or after this local timestamp are collected." })
        ),
        el("div", { className: "field-group" },
          el("label", { className: "field-label", for: "set-lookback-days", textContent: "Rolling Lookback Window (days)" }),
          lookbackInput,
          el("span", { className: "field-hint", textContent: "Used when Start Date & Time is empty (1-90 days)." })
        )
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-allowed-senders", textContent: "Allowed Senders (one email per line)" }),
        allowedArea
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-blocked-kw", textContent: "Blocked Subject Keywords (comma-separated)" }),
        blockedKwInput
      ),
      el("label", { className: "checkbox-row", for: "set-leave-untouched" }, untouchedCb, el("span", { textContent: "Leave emails unread & untouched in inbox (BODY.PEEK read-only)" })),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-move-folder", textContent: "Optional Move-To IMAP Folder (active when read-only is unchecked)" }),
        moveFolderInput
      ),
      el("label", { className: "checkbox-row", for: "set-inspect-fwd" }, fwdCb, el("span", { textContent: "Inspect inner Forwarded-From headers against blacklists" })),
      errEl,
      el("div", { className: "form-actions" }, saveBtn, testBtn, testResult)
    );
    return form;
  }

  function buildAiTab() {
    const sec = data.secrets;
    const form = el("form", { className: "settings-form", autocomplete: "off" });

    const geminiInput = el("input", {
      id: "set-gemini-key",
      className: "input",
      type: "password",
      autocomplete: "new-password",
      placeholder: sec.gemini_key_set ? `Saved (${sec.gemini_key_hint}) — leave blank to keep` : "Paste Google AI Studio API key",
    });
    geminiInput.value = aiDraft.geminiKey;
    geminiInput.addEventListener("input", () => {
      aiDraft.geminiKey = geminiInput.value;
      if (geminiInput.value.trim()) {
        aiDraft.clearGeminiKey = false;
        if (clearGeminiCb) clearGeminiCb.checked = false;
      }
    });

    const clearGeminiCb = sec.gemini_key_set
      ? el("input", { id: "set-clear-gemini", type: "checkbox", checked: aiDraft.clearGeminiKey })
      : null;
    if (clearGeminiCb) {
      clearGeminiCb.addEventListener("change", () => {
        aiDraft.clearGeminiKey = clearGeminiCb.checked;
        if (clearGeminiCb.checked) {
          geminiInput.value = "";
          aiDraft.geminiKey = "";
        }
      });
    }

    const openrouterInput = el("input", {
      id: "set-openrouter-key",
      className: "input",
      type: "password",
      autocomplete: "new-password",
      placeholder: sec.openrouter_key_set ? `Saved (${sec.openrouter_key_hint}) — leave blank to keep` : "Optional OpenRouter failover key",
    });
    openrouterInput.value = aiDraft.openrouterKey;
    openrouterInput.addEventListener("input", () => {
      aiDraft.openrouterKey = openrouterInput.value;
      if (openrouterInput.value.trim()) {
        aiDraft.clearOpenrouterKey = false;
        if (clearOpenrouterCb) clearOpenrouterCb.checked = false;
      }
    });

    const clearOpenrouterCb = sec.openrouter_key_set
      ? el("input", { id: "set-clear-openrouter", type: "checkbox", checked: aiDraft.clearOpenrouterKey })
      : null;
    if (clearOpenrouterCb) {
      clearOpenrouterCb.addEventListener("change", () => {
        aiDraft.clearOpenrouterKey = clearOpenrouterCb.checked;
        if (clearOpenrouterCb.checked) {
          openrouterInput.value = "";
          aiDraft.openrouterKey = "";
        }
      });
    }

    const pinInput = el("input", {
      id: "set-desk-pin",
      className: "input",
      type: "password",
      autocomplete: "new-password",
      placeholder: sec.desk_pin_set ? "LAN PIN saved — leave blank to keep" : "Optional 6-digit PIN for --lan mode",
    });
    pinInput.value = aiDraft.deskPin;
    pinInput.addEventListener("input", () => {
      aiDraft.deskPin = pinInput.value;
      if (pinInput.value.trim()) {
        aiDraft.clearDeskPin = false;
        if (clearPinCb) clearPinCb.checked = false;
      }
    });

    const clearPinCb = sec.desk_pin_set
      ? el("input", { id: "set-clear-pin", type: "checkbox", checked: aiDraft.clearDeskPin })
      : null;
    if (clearPinCb) {
      clearPinCb.addEventListener("change", () => {
        aiDraft.clearDeskPin = clearPinCb.checked;
        if (clearPinCb.checked) {
          pinInput.value = "";
          aiDraft.deskPin = "";
        }
      });
    }

    const trigCount = el("input", {
      id: "set-batch-count",
      className: "input",
      type: "number",
      min: "1",
      value: aiDraft.trigCount,
    });
    trigCount.addEventListener("input", () => { aiDraft.trigCount = trigCount.value; });

    const waitMin = el("input", {
      id: "set-wait-min",
      className: "input",
      type: "number",
      min: "0",
      step: "1",
      value: aiDraft.waitMin,
    });
    waitMin.addEventListener("input", () => { aiDraft.waitMin = waitMin.value; });

    const flushTimes = el("input", {
      id: "set-flush-times",
      className: "input",
      type: "text",
      value: aiDraft.flushTimes,
    });
    flushTimes.addEventListener("input", () => { aiDraft.flushTimes = flushTimes.value; });

    const modelChainArea = el("textarea", {
      id: "set-model-chain",
      className: "textarea",
      rows: 4,
      placeholder: "gemini/gemini-4-hydrogen\ngemini/gemini-3.8-flash\ngemini/gemini-3.5-flash-lite\nopenrouter/openrouter/free",
    });
    modelChainArea.value = aiDraft.modelChain;
    modelChainArea.addEventListener("input", () => { aiDraft.modelChain = modelChainArea.value; });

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
        else if (aiDraft.clearGeminiKey) secUpdates.GEMINI_API_KEY = "";
        if (openrouterInput.value.trim()) secUpdates.OPENROUTER_API_KEY = openrouterInput.value.trim();
        else if (aiDraft.clearOpenrouterKey) secUpdates.OPENROUTER_API_KEY = "";
        if (pinInput.value.trim()) secUpdates.DESK_PIN = pinInput.value.trim();
        else if (aiDraft.clearDeskPin) secUpdates.DESK_PIN = "";

        data = await api.saveSettings({
          config: nextCfg,
          secrets: Object.keys(secUpdates).length ? secUpdates : null,
        });
        resetAiDraft();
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
        el("label", { className: "field-label", for: "set-gemini-key", textContent: "Gemini API Key (Google AI Studio)" }),
        geminiInput
      ),
      clearGeminiCb
        ? el("label", { className: "checkbox-row", for: "set-clear-gemini" }, clearGeminiCb, el("span", { textContent: "Clear saved Gemini API key" }))
        : null,
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-openrouter-key", textContent: "OpenRouter API Key (optional failover)" }),
        openrouterInput
      ),
      clearOpenrouterCb
        ? el("label", { className: "checkbox-row", for: "set-clear-openrouter" }, clearOpenrouterCb, el("span", { textContent: "Clear saved OpenRouter API key" }))
        : null,
      el("div", { className: "field-row" },
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-batch-count", textContent: "Batch Trigger Count (PRs)" }), trigCount),
        el("div", { className: "field-group" }, el("label", { className: "field-label", for: "set-wait-min", textContent: "Max Wait Timeout (minutes)" }), waitMin)
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-model-chain", textContent: "Model Failover Chain (provider/model, one per line)" }),
        modelChainArea
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-flush-times", textContent: "Daily Flush Times (HH:MM, comma-separated)" }),
        flushTimes
      ),
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-desk-pin", textContent: "Shared LAN Desk PIN (used only with --lan)" }),
        pinInput
      ),
      clearPinCb
        ? el("label", { className: "checkbox-row", for: "set-clear-pin" }, clearPinCb, el("span", { textContent: "Clear saved Desk PIN (revert to auto-generated session PIN)" }))
        : null,
      errEl,
      el("div", { className: "form-actions" }, saveBtn)
    );
    return form;
  }

  function buildStyleTab() {
    const form = el("form", { className: "settings-form" });
    const diag = data.diagnostics || {};
    const isOverridden = Boolean(diag.style_guide_overridden);
    const area = el("textarea", { id: "set-style-guide", className: "textarea", rows: 20 });
    area.value = styleDraft;
    area.addEventListener("input", () => { styleDraft = area.value; });

    const errEl = el("p", { className: "form-error", hidden: true });
    const saveBtn = el("button", { className: "btn btn-primary", type: "submit", textContent: "Save Style Guide" });
    const resetBtn = el("button", {
      className: "btn btn-secondary",
      type: "button",
      textContent: "Reset to Default",
      disabled: !isOverridden,
      onClick: async () => {
        errEl.hidden = true;
        resetBtn.disabled = true;
        saveBtn.disabled = true;
        try {
          data = await api.saveSettings({ reset_style_guide: true });
          resetStyleDraft();
          onToast("Restored default house style guide.");
          render();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.hidden = false;
          resetBtn.disabled = !isOverridden;
        } finally {
          saveBtn.disabled = false;
        }
      },
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.hidden = true;
      if (!area.value.trim()) {
        errEl.textContent = "Style guide cannot be empty. Click Reset to Default to restore house rules.";
        errEl.hidden = false;
        return;
      }
      saveBtn.disabled = true;
      resetBtn.disabled = true;
      try {
        data = await api.saveSettings({ style_guide: area.value });
        resetStyleDraft();
        onToast("Style guide updated (saved to state/style_guide.md).");
        render();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.hidden = false;
        resetBtn.disabled = !isOverridden;
      } finally {
        saveBtn.disabled = false;
      }
    });

    form.append(
      el("div", { className: "field-group" },
        el("label", { className: "field-label", for: "set-style-guide", textContent: "British English House Rules" }),
        area,
        el("span", { className: "field-hint", textContent: `Active source: ${diag.style_guide_source || "style_guide.md"}` })
      ),
      errEl,
      el("div", { className: "form-actions" }, saveBtn, resetBtn)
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
        el("span", { className: `dot ${diag.config_error ? "dot-warn" : "dot-ok"}` }),
        el("span", { textContent: diag.config_error ? `Config error: ${diag.config_error}` : `Config: ${diag.config_source || "config.json"}` })
      ),
      el("div", { className: "setup-check-row" },
        el("span", { className: "dot dot-ok" }),
        el("span", { textContent: `Style Guide: ${diag.style_guide_source || "style_guide.md"}` })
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
