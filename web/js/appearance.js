// web/js/appearance.js — Client-side Typography, Spacing & Color Scheme Engine

export const APPEARANCE_STORAGE_KEY = "opendesk_appearance_v1";

export const APPEARANCE_DEFAULTS = Object.freeze({
  scheme: "paper",
  font: "plex",
  copySize: 17,
  lineHeight: 1.7,
  letterSpacing: "normal",
  density: "comfortable",
  measure: "editorial",
  lastLightScheme: "paper",
  lastDarkScheme: "ink",
});

export const COLOR_SCHEMES = Object.freeze([
  {
    id: "paper",
    name: "Paper Light",
    mode: "light",
    note: "Crisp neutral editorial paper",
    swatches: {
      bg: "#ffffff",
      rail: "#f7f7f5",
      border: "#e6e5e0",
      ink: "#161614",
      accent: "#181816",
    },
  },
  {
    id: "broadsheet",
    name: "Warm Newsprint",
    mode: "light",
    note: "Low-glare warm broadsheet tint",
    swatches: {
      bg: "#fbf8f1",
      rail: "#f3eee3",
      border: "#e2d9c8",
      ink: "#1e1b16",
      accent: "#26211a",
    },
  },
  {
    id: "nordic",
    name: "Cool Studio",
    mode: "light",
    note: "Cool alabaster with ink-blue accent",
    swatches: {
      bg: "#fcfcfd",
      rail: "#f4f6f8",
      border: "#e1e6ec",
      ink: "#101620",
      accent: "#1d4ed8",
    },
  },
  {
    id: "ink",
    name: "Obsidian Dark",
    mode: "dark",
    note: "Neutral carbon for night shifts",
    swatches: {
      bg: "#0c0c0e",
      rail: "#131316",
      border: "#25252b",
      ink: "#ededef",
      accent: "#ededef",
    },
  },
  {
    id: "slate",
    name: "Midnight Slate",
    mode: "dark",
    note: "Deep blue-charcoal desk theme",
    swatches: {
      bg: "#0f141a",
      rail: "#151c24",
      border: "#24303d",
      ink: "#e6edf3",
      accent: "#60a5fa",
    },
  },
  {
    id: "contrast",
    name: "High Contrast",
    mode: "light",
    note: "Maximum WCAG AAA clarity",
    swatches: {
      bg: "#ffffff",
      rail: "#f4f4f4",
      border: "#999999",
      ink: "#000000",
      accent: "#000000",
    },
  },
]);

const PLEX_SANS = '"IBM Plex Sans", "Noto Sans Bengali", "Nirmala UI", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
const PLEX_MONO = '"IBM Plex Mono", "Noto Sans Bengali", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
const NEWSREADER_SERIF = '"Newsreader", "Noto Serif Bengali", Georgia, "Times New Roman", serif';
const SOURCE_SANS = '"Source Sans 3", "Noto Sans Bengali", "Nirmala UI", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
const SYSTEM_SANS = '-apple-system, BlinkMacSystemFont, "Segoe UI", "Nirmala UI", "Noto Sans Bengali", sans-serif';

export const FONT_PRESETS = Object.freeze([
  {
    id: "plex",
    name: "IBM Plex Sans",
    subtitle: "Default · Crisp editorial sans",
    uiStack: PLEX_SANS,
    copyStack: PLEX_SANS,
    headlineStack: PLEX_SANS,
    monoStack: PLEX_MONO,
    googleFontHref: null,
  },
  {
    id: "editorial",
    name: "Editorial Serif",
    subtitle: "Newsreader copy · Sans UI",
    uiStack: PLEX_SANS,
    copyStack: NEWSREADER_SERIF,
    headlineStack: NEWSREADER_SERIF,
    monoStack: PLEX_MONO,
    googleFontHref:
      "https://fonts.googleapis.com/css2?family=Newsreader:ital,opsz,wght@0,6..72,400;0,6..72,500;0,6..72,600;0,6..72,700;1,6..72,400&family=Noto+Serif+Bengali:wght@400;500;600&display=swap",
  },
  {
    id: "humanist",
    name: "Source Sans 3",
    subtitle: "Warm humanist sans for long shifts",
    uiStack: SOURCE_SANS,
    copyStack: SOURCE_SANS,
    headlineStack: SOURCE_SANS,
    monoStack: PLEX_MONO,
    googleFontHref:
      "https://fonts.googleapis.com/css2?family=Source+Sans+3:wght@400;500;600;700&display=swap",
  },
  {
    id: "wire",
    name: "Wire Mono",
    subtitle: "IBM Plex Mono copy · Sans UI",
    uiStack: PLEX_SANS,
    copyStack: PLEX_MONO,
    headlineStack: PLEX_SANS,
    monoStack: PLEX_MONO,
    googleFontHref: null,
  },
  {
    id: "system",
    name: "System Native",
    subtitle: "OS default sans · Offline-first",
    uiStack: SYSTEM_SANS,
    copyStack: SYSTEM_SANS,
    headlineStack: SYSTEM_SANS,
    monoStack: PLEX_MONO,
    googleFontHref: null,
  },
]);

export const TRACKING_OPTIONS = Object.freeze([
  { id: "tight", label: "Tight", value: "-0.015em" },
  { id: "normal", label: "Normal", value: "0em" },
  { id: "relaxed", label: "Relaxed", value: "0.02em" },
  { id: "wide", label: "Wide", value: "0.045em" },
]);

export const DENSITY_OPTIONS = Object.freeze([
  { id: "compact", label: "Compact" },
  { id: "comfortable", label: "Comfortable" },
  { id: "spacious", label: "Spacious" },
]);

export const MEASURE_OPTIONS = Object.freeze([
  { id: "narrow", label: "60ch", value: "60ch", splitMax: "1120px" },
  { id: "editorial", label: "70ch", value: "70ch", splitMax: "1360px" },
  { id: "wide", label: "84ch", value: "84ch", splitMax: "1580px" },
  { id: "full", label: "Full", value: "100%", splitMax: "100%" },
]);

const SCHEME_MAP = new Map(COLOR_SCHEMES.map((s) => [s.id, s]));
const FONT_MAP = new Map(FONT_PRESETS.map((f) => [f.id, f]));
const TRACKING_MAP = new Map(TRACKING_OPTIONS.map((t) => [t.id, t]));
const DENSITY_SET = new Set(DENSITY_OPTIONS.map((d) => d.id));
const MEASURE_MAP = new Map(MEASURE_OPTIONS.map((m) => [m.id, m]));

function clamp(val, min, max, fallback) {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.min(max, Math.max(min, n));
}

export function getSchemeMeta(schemeId) {
  return SCHEME_MAP.get(schemeId) || SCHEME_MAP.get(APPEARANCE_DEFAULTS.scheme);
}

export function getFontPreset(fontId) {
  return FONT_MAP.get(fontId) || FONT_MAP.get(APPEARANCE_DEFAULTS.font);
}

export function normalizeAppearance(raw = {}) {
  const obj = raw && typeof raw === "object" ? raw : {};
  const scheme = SCHEME_MAP.has(obj.scheme) ? obj.scheme : APPEARANCE_DEFAULTS.scheme;
  const font = FONT_MAP.has(obj.font) ? obj.font : APPEARANCE_DEFAULTS.font;
  const copySize = Math.round(clamp(obj.copySize, 14, 22, APPEARANCE_DEFAULTS.copySize));
  const lineHeight = Math.round(clamp(obj.lineHeight, 1.45, 2.15, APPEARANCE_DEFAULTS.lineHeight) * 20) / 20;
  const letterSpacing = TRACKING_MAP.has(obj.letterSpacing)
    ? obj.letterSpacing
    : APPEARANCE_DEFAULTS.letterSpacing;
  const density = DENSITY_SET.has(obj.density) ? obj.density : APPEARANCE_DEFAULTS.density;
  const measure = MEASURE_MAP.has(obj.measure) ? obj.measure : APPEARANCE_DEFAULTS.measure;

  const schemeMeta = getSchemeMeta(scheme);
  let lastLightScheme =
    SCHEME_MAP.has(obj.lastLightScheme) && getSchemeMeta(obj.lastLightScheme).mode === "light"
      ? obj.lastLightScheme
      : APPEARANCE_DEFAULTS.lastLightScheme;
  let lastDarkScheme =
    SCHEME_MAP.has(obj.lastDarkScheme) && getSchemeMeta(obj.lastDarkScheme).mode === "dark"
      ? obj.lastDarkScheme
      : APPEARANCE_DEFAULTS.lastDarkScheme;

  if (schemeMeta.mode === "light") lastLightScheme = scheme;
  else lastDarkScheme = scheme;

  return {
    scheme,
    font,
    copySize,
    lineHeight,
    letterSpacing,
    density,
    measure,
    lastLightScheme,
    lastDarkScheme,
  };
}

export function loadAppearance() {
  try {
    const raw = localStorage.getItem(APPEARANCE_STORAGE_KEY);
    if (raw) {
      return normalizeAppearance(JSON.parse(raw));
    }
    const legacy = localStorage.getItem("opendesk_theme");
    if (legacy === "dark") {
      return normalizeAppearance({ ...APPEARANCE_DEFAULTS, scheme: "ink" });
    }
  } catch {
    // Ignore storage read/JSON errors
  }
  return { ...APPEARANCE_DEFAULTS };
}

export function ensureFontLoaded(fontId) {
  const preset = getFontPreset(fontId);
  if (!preset || !preset.googleFontHref) return;
  const selector = `link[data-font-preset="${preset.id}"]`;
  if (document.head.querySelector(selector)) return;
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = preset.googleFontHref;
  link.dataset.fontPreset = preset.id;
  document.head.append(link);
}

export function ensureAllPresetFontsLoaded() {
  for (const preset of FONT_PRESETS) {
    if (preset.googleFontHref) ensureFontLoaded(preset.id);
  }
}

export function applyAppearance(patchOrFull = {}, { persist = true, suppressTransition = false } = {}) {
  const current = loadAppearance();
  const next = normalizeAppearance({ ...current, ...patchOrFull });
  const schemeMeta = getSchemeMeta(next.scheme);
  const fontPreset = getFontPreset(next.font);
  const tracking = TRACKING_MAP.get(next.letterSpacing);
  const measure = MEASURE_MAP.get(next.measure);

  const root = document.documentElement;
  if (suppressTransition) {
    root.classList.add("theme-switching");
  }

  root.dataset.scheme = next.scheme;
  root.dataset.theme = schemeMeta.mode;
  root.dataset.font = next.font;
  root.dataset.density = next.density;

  const uiSize = Math.round(clamp(next.copySize * 0.88, 13, 18, 15) * 2) / 2;
  const uiSm = Math.round(clamp(next.copySize * 0.8, 12, 16, 13.5) * 2) / 2;
  const uiXs = Math.round(clamp(next.copySize * 0.72, 11, 14.5, 12) * 2) / 2;

  root.style.setProperty("--copy-size", `${next.copySize}px`);
  root.style.setProperty("--ui-size", `${uiSize}px`);
  root.style.setProperty("--ui-sm", `${uiSm}px`);
  root.style.setProperty("--ui-xs", `${uiXs}px`);
  root.style.setProperty("--copy-leading", String(next.lineHeight.toFixed(2)));
  root.style.setProperty("--copy-tracking", tracking.value);
  root.style.setProperty("--copy-measure", measure.value);
  root.style.setProperty("--split-max-w", measure.splitMax);
  root.style.setProperty("--font-ui", fontPreset.uiStack);
  root.style.setProperty("--font-copy", fontPreset.copyStack);
  root.style.setProperty("--font-headline", fontPreset.headlineStack);
  root.style.setProperty("--font-mono", fontPreset.monoStack);

  ensureFontLoaded(next.font);

  if (suppressTransition) {
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        root.classList.remove("theme-switching");
      });
    });
  }

  if (persist) {
    try {
      localStorage.setItem(APPEARANCE_STORAGE_KEY, JSON.stringify(next));
      localStorage.setItem("opendesk_theme", schemeMeta.mode);
    } catch {
      // Ignore storage quota errors
    }
  }

  window.dispatchEvent(new CustomEvent("opendesk:appearance-changed", { detail: next }));
  return next;
}

export function toggleLightDark() {
  const cur = loadAppearance();
  const mode = getSchemeMeta(cur.scheme).mode;
  const targetScheme = mode === "dark" ? cur.lastLightScheme : cur.lastDarkScheme;
  return applyAppearance({ scheme: targetScheme }, { persist: true, suppressTransition: true });
}

export function resetAppearance() {
  return applyAppearance(
    { ...APPEARANCE_DEFAULTS },
    { persist: true, suppressTransition: true }
  );
}
