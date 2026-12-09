// web/js/settings_appearance.js — Appearance & Typography Settings Tab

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
import { el } from "./dom.js";

export function buildAppearanceSettingsTab({ onToast }) {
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
