// API client: bearer token, Problem Details errors, request ids, server clock.

const TOKEN_KEY = "hctm.token";
const USER_KEY = "hctm.user";

export class ApiError extends Error {
  constructor(status, problem, requestId) {
    super(problem?.detail || problem?.title || `HTTP ${status}`);
    this.status = status;
    this.problem = problem;
    this.code = problem?.code;
    this.requestId = requestId;
  }
}

let serverOffsetMs = 0; // server clock minus this browser's clock (from the Date header)
export const serverNow = () => Date.now() + serverOffsetMs;

function store() {
  try { return window.localStorage; } catch { return null; }
}

export const auth = {
  get token() { return store()?.getItem(TOKEN_KEY) || null; },
  get user() {
    try { return JSON.parse(store()?.getItem(USER_KEY) || "null"); } catch { return null; }
  },
  set(token, user) {
    store()?.setItem(TOKEN_KEY, token);
    store()?.setItem(USER_KEY, JSON.stringify(user));
  },
  clear() {
    store()?.removeItem(TOKEN_KEY);
    store()?.removeItem(USER_KEY);
  },
};

const listeners = new Set();
export const onUnauthorized = (fn) => listeners.add(fn);

export async function api(method, path, { body, form, headers = {}, raw = false } = {}) {
  const h = { ...headers };
  if (auth.token) h.Authorization = `Bearer ${auth.token}`;
  let payload;
  if (form) payload = form;
  else if (body !== undefined) {
    h["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const res = await fetch(path, { method, headers: h, body: payload });
  const date = res.headers.get("Date");
  if (date) serverOffsetMs = new Date(date).getTime() - Date.now();
  if (raw && res.ok) return res;
  const text = await res.text();
  const data = text ? safeJson(text) : null;
  if (!res.ok) {
    const err = new ApiError(res.status, data, res.headers.get("X-Request-ID"));
    if (res.status === 401 && auth.token) listeners.forEach((fn) => fn(err));
    throw err;
  }
  return { data, res, etag: res.headers.get("ETag"), requestId: res.headers.get("X-Request-ID") };
}

function safeJson(t) {
  try { return JSON.parse(t); } catch { return { detail: t }; }
}

export const get = (p) => api("GET", p).then((r) => r.data);
export const post = (p, body, opts = {}) => api("POST", p, { body, ...opts }).then((r) => r.data);

const privateImageUrls = new Map();
export async function authenticatedImageUrl(path) {
  const cacheKey = `${auth.token || "guest"}:${path}`;
  if (privateImageUrls.has(cacheKey)) return privateImageUrls.get(cacheKey);
  const headers = auth.token ? { Authorization: `Bearer ${auth.token}` } : {};
  const res = await fetch(path, { headers });
  if (!res.ok) throw new Error(`Image request failed (${res.status})`);
  const url = URL.createObjectURL(await res.blob());
  privateImageUrls.set(cacheKey, url);
  return url;
}

export function qs(params) {
  const s = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") s.set(k, v);
  const out = s.toString();
  return out ? `?${out}` : "";
}

// Authenticated download (reports, error CSVs): fetch, then save the blob.
export async function download(path, fallbackName) {
  const res = await api("GET", path, { raw: true });
  const cd = res.headers.get("Content-Disposition") || "";
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  const name = m ? decodeURIComponent(m[1]) : fallbackName;
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = Object.assign(document.createElement("a"), { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

// One Idempotency-Key per purchase attempt: a retry of the same attempt
// (network error, timeout) reuses it, so the server never creates two orders.
export function newIdempotencyKey() {
  return crypto.randomUUID ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function wsUrl(path) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}${path}`;
}
