// Tiny DOM helpers. Every piece of server data goes in through textContent or
// attributes, never innerHTML, so user-supplied text cannot inject markup.
import { authenticatedImageUrl } from "./api.js";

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

// Render the backend-sanitized event description through a small client allowlist too.
export function appendRichText(target, html, eventId) {
  const parsed = new DOMParser().parseFromString(String(html || ""), "text/html");
  const allowed = new Set(["P", "DIV", "BR", "STRONG", "B", "EM", "I", "U", "UL", "OL", "LI", "H2", "H3", "BLOCKQUOTE", "IMG"]);
  const copy = (source, parent) => {
    if (source.nodeType === Node.TEXT_NODE) { parent.append(document.createTextNode(source.nodeValue)); return; }
    if (source.nodeType !== Node.ELEMENT_NODE) return;
    const tag = source.tagName;
    if (!allowed.has(tag)) { for (const child of source.childNodes) copy(child, parent); return; }
    if (tag === "IMG") {
      const src = source.getAttribute("src") || "";
      if (new RegExp(`^/api/v1/events/${eventId}/images/[1-9][0-9]*$`).test(src)) {
        parent.append(h("img", { src, alt: source.getAttribute("alt") || "", loading: "lazy",
          dataset: { apiSrc: src } }));
      }
      return;
    }
    const el = document.createElement(tag.toLowerCase());
    for (const child of source.childNodes) copy(child, el);
    parent.append(el);
  };
  for (const child of parsed.body.childNodes) copy(child, target);
}

export async function hydrateRichImages(target) {
  const images = [...target.querySelectorAll("img[src^='/api/v1/events/']")];
  await Promise.all(images.map(async (img) => {
    const path = img.dataset.apiSrc || img.getAttribute("src");
    img.dataset.apiSrc = path;
    try { img.src = await authenticatedImageUrl(path); }
    catch { img.remove(); }
  }));
}

export function richTextHtml(target) {
  const copy = target.cloneNode(true);
  for (const img of copy.querySelectorAll("img[data-api-src]")) {
    img.setAttribute("src", img.dataset.apiSrc);
    delete img.dataset.apiSrc;
  }
  return copy.innerHTML;
}

export async function hydrateEventImage(img, path) {
  if (!img || !path) return;
  try { img.src = await authenticatedImageUrl(path); }
  catch { img.removeAttribute("src"); }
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

// Event categories: the code is stored, the name is shown. Keep in step with
// CATEGORIES in backend/app/schemas/events.py, which rejects any other code.
export const CATEGORIES = [
  ["concert", "演唱會"], ["classical", "音樂會"], ["theatre", "戲劇"],
  ["sports", "體育"], ["exhibition", "展覽"], ["other", "其他"],
];
export const categoryName = (code) => CATEGORIES.find(([c]) => c === code)?.[1] ?? code;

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

// "12/20（六）" and "19:30": the board shows a sale time as a big clock over a small date.
const WEEKDAY = "日一二三四五六";
const pad2 = (n) => String(n).padStart(2, "0");
export function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())}（${WEEKDAY[d.getDay()]}）`;
}
export function fmtClock(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}
export const fmtWhen = (iso) => `${fmtDate(iso)} ${fmtClock(iso)}`;

/** "02:14:33" for a number of seconds (hours grow past 24 rather than wrap). */
export function fmtDuration(sec) {
  const s = Math.max(0, Math.floor(sec));
  return `${pad2(Math.floor(s / 3600))}:${pad2(Math.floor((s % 3600) / 60))}:${pad2(s % 60)}`;
}

/**
 * Split-flap countdown. set(seconds) repaints it; over a day it shows
 * days / hours / minutes / seconds, otherwise hours / minutes / seconds (or only
 * minutes / seconds with { hours: false }).
 */
export function flipClock({ hours = true, small = false, label = null } = {}) {
  const digits = h("div", { class: "flip-digits", "aria-hidden": "true" });
  const el = h("div", { class: small ? "flip small" : "flip", role: "timer" },
    label ? h("p", { style: { margin: 0, fontWeight: 500 } }, label) : null, digits);
  let shape = "";
  let tiles = [];
  function build(names) {
    tiles = [];
    clear(digits);
    names.forEach((name, i) => {
      if (i) digits.append(h("span", { class: "flip-sep" }, ":"));
      const t = flipTile();
      tiles.push(t);
      digits.append(h("span", { class: "flip-unit" }, t.el, name));
    });
  }
  function set(sec) {
    const s = Math.max(0, Math.floor(sec));
    let names, values;
    if (!hours) {
      names = ["分", "秒"];
      values = [Math.floor(s / 60), s % 60];
    } else if (s >= 86400) {
      names = ["天", "時", "分", "秒"];
      values = [Math.floor(s / 86400), Math.floor((s % 86400) / 3600), Math.floor((s % 3600) / 60), s % 60];
    } else {
      names = ["時", "分", "秒"];
      values = [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60];
    }
    const fresh = names.join() !== shape;
    if (fresh) { shape = names.join(); build(names); }
    values.forEach((v, i) => tiles[i].show(pad2(v), !fresh));
    el.setAttribute("aria-label", values.map((v, i) => `${v} ${names[i]}`).join(" "));
  }
  return { el, set };
}

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

/**
 * One split-flap tile. show(text, animate) folds the top half down to reveal
 * the new value: the static top shows the new value at once, the upper flap
 * (old value) falls to 90°, then the lower flap (new value) falls onto the
 * static bottom, which takes the new value when the fold ends.
 */
function flipTile() {
  const half = (cls) => { const inner = h("span", {}); return [h("span", { class: `ft-half ${cls}` }, inner), inner]; };
  const size = h("span", { class: "ft-size" }, "00");
  const [top, topT] = half("ft-top");
  const [bot, botT] = half("ft-bot");
  const [flapTop, flapTopT] = half("ft-flap ft-flap-top");
  const [flapBot, flapBotT] = half("ft-flap ft-flap-bot");
  const el = h("span", { class: "flip-tile" }, size, top, bot, flapTop, flapBot);
  let value = "";
  flapBot.addEventListener("animationend", () => {
    botT.textContent = value;
    el.classList.remove("flipping");
  });
  function show(text, animate) {
    if (text === value) return;
    const old = value;
    value = text;
    size.textContent = text;
    topT.textContent = text;
    if (!animate || !old || reducedMotion.matches) {
      botT.textContent = flapTopT.textContent = flapBotT.textContent = text;
      el.classList.remove("flipping");
      return;
    }
    botT.textContent = flapTopT.textContent = old;
    flapBotT.textContent = text;
    el.classList.remove("flipping");
    void el.offsetWidth; // restart the animation
    el.classList.add("flipping");
  }
  return { el, show };
}
