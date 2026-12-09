// web/js/api.js — Minimal fetch client with LAN PIN 401 handling

let onUnauthorized = () => {};

export function setUnauthorizedHandler(fn) {
  onUnauthorized = fn;
}

async function request(url, options = {}) {
  const resp = await fetch(url, {
    credentials: "same-origin",
    ...options,
  });
  if (resp.status === 401 && !url.startsWith("/api/auth/")) {
    onUnauthorized();
    throw new Error("Desk PIN required.");
  }
  const isJson = (resp.headers.get("content-type") || "").includes("application/json");
  const data = isJson ? await resp.json() : await resp.text();
  if (!resp.ok) {
    let detailMsg = "";
    if (data && Array.isArray(data.detail)) {
      detailMsg = data.detail.map((item) => (item && item.msg) || String(item)).join("; ");
    } else if (data && typeof data.detail === "string") {
      detailMsg = data.detail;
    } else if (data && data.detail) {
      detailMsg = JSON.stringify(data.detail);
    }
    const msg = detailMsg || (typeof data === "string" && data) || `HTTP ${resp.status}`;
    const err = new Error(msg);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

export const api = {
  authStatus: () => request("/api/auth/status"),
  login: (pin) =>
    request("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pin }),
    }),
  logout: () => request("/api/auth/logout", { method: "POST" }),

  status: () => request("/api/status"),
  activity: (limit = 80) => request(`/api/activity?limit=${limit}`),

  listStories: ({ view = "inbox", date = "", q = "" } = {}) => {
    const params = new URLSearchParams({ view });
    if (date) params.set("date", date);
    if (q) params.set("q", q);
    return request(`/api/stories?${params.toString()}`);
  },
  getStory: (id) => request(`/api/stories/${encodeURIComponent(id)}`),
  patchStory: (id, body) =>
    request(`/api/stories/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  reeditStory: (id, instruction = "") =>
    request(`/api/stories/${encodeURIComponent(id)}/reedit`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ instruction }),
    }),
  deleteStory: (id) =>
    request(`/api/stories/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  uploadPr: (formData) =>
    request("/api/stories/upload", {
      method: "POST",
      body: formData,
    }),

  fetchMail: () => request("/api/actions/fetch", { method: "POST" }),
  flushQueue: () => request("/api/actions/flush", { method: "POST" }),

  getSettings: () => request("/api/settings"),
  saveSettings: (payload) =>
    request("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  testImap: (payload) =>
    request("/api/settings/test-imap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),

  docxUrl: (id) => `/api/stories/${encodeURIComponent(id)}/export/docx`,
  zipUrl: (id) => `/api/stories/${encodeURIComponent(id)}/export/zip`,
  blobUrl: (sha256) => `/api/blobs/${encodeURIComponent(sha256)}`,
};
