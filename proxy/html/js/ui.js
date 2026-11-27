// Tiny DOM helpers. Every piece of server data goes in through textContent or
// attributes, never innerHTML, so user-supplied text cannot inject markup.

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

export function clear(el, ...children) {
  el.replaceChildren();
  append(el, children);
  return el;
}

const money = new Intl.NumberFormat("zh-TW");
export const fmtMoney = (n) => `NT$ ${money.format(n)}`;
export const fmtNum = (n) => money.format(n);

export function fmtTime(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("zh-TW", { hour12: false });
}

export function toast(message, kind = "info", ms = 4000) {
  let box = document.getElementById("toasts");
  if (!box) {
    box = h("div", { id: "toasts" });
    document.body.append(box);
  }
  const t = h("div", { class: `toast ${kind}`, role: "status" }, message);
  box.append(t);
  setTimeout(() => t.remove(), ms);
  return t;
}

export function badge(text, kind) {
  return h("span", { class: `badge ${kind || text}` }, text);
}

export const STATUS_TEXT = {
  pending_payment: "待付款", paid: "已付款", cancelled: "已取消", expired: "已逾時",
  draft: "草稿", published: "已發布",
  queued: "排隊中", running: "處理中", succeeded: "完成", failed: "失敗", cancelled_job: "已取消",
  available: "可選", held: "保留中", sold: "已售出",
};
export const statusText = (s) => STATUS_TEXT[s] || s;

export function field(label, input, hint) {
  return h("label", { class: "field" }, h("span", {}, label), input, hint ? h("small", {}, hint) : null);
}

export function errorBox(err) {
  return h("div", { class: "error-box", role: "alert" }, errorMessage(err));
}

export function errorMessage(err) {
  if (!err) return "";
  const p = err.problem;
  if (p) {
    const extra = (p.errors || []).map((e) => `${e.field ? e.field + "：" : ""}${e.reason}`).join("；");
    return `${p.detail || p.title}${extra ? `（${extra}）` : ""}${p.request_id ? ` [request_id ${p.request_id}]` : ""}`;
  }
  return err.message || String(err);
}

// "2026-12-01T20:00" (datetime-local, the viewer's zone) <-> ISO with offset.
export function localInputToIso(v) {
  return v ? new Date(v).toISOString() : null;
}
export function isoToLocalInput(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
