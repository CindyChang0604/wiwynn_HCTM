// Hash router, role-aware navigation and session handling.
// Hiding buttons by role is only a convenience: the API enforces every rule.

import { auth, onUnauthorized, post } from "./api.js";
import { clear, h, toast } from "./ui.js";
import { start as startDropdowns } from "./dropdown.js";

const routes = [
  ["/login", () => import("./pages/auth.js"), "login"],
  ["/register", () => import("./pages/auth.js"), "register"],
  ["/events", () => import("./pages/events.js"), "list"],
  ["/events/:id", () => import("./pages/event.js"), "detail"],
  ["/orders", () => import("./pages/orders.js"), "list"],
  ["/orders/:id", () => import("./pages/orders.js"), "detail"],
  ["/manage", () => import("./pages/manage.js"), "list"],
  ["/manage/new", () => import("./pages/manage.js"), "form"],
  ["/manage/:id", () => import("./pages/manage.js"), "edit"],
  ["/admin/monitor", () => import("./pages/admin_monitor.js"), "monitor"],
  ["/admin/users", () => import("./pages/admin.js"), "users"],
  ["/admin/logs", () => import("./pages/admin.js"), "logs"],
  ["/admin/orders", () => import("./pages/admin.js"), "orders"],
];
const PUBLIC = new Set(["/login", "/register"]);

function match(path) {
  for (const [pattern, load, view] of routes) {
    const names = [];
    const re = new RegExp("^" + pattern.replace(/:(\w+)/g, (_, n) => (names.push(n), "([^/]+)")) + "$");
    const m = re.exec(path);
    if (m) return { pattern, load, view, params: Object.fromEntries(names.map((n, i) => [n, m[i + 1]])) };
  }
  return null;
}

export const role = () => auth.user?.role || null;
export const canBuy = () => ["admin", "user"].includes(role());
export const isAdmin = () => role() === "admin";

function renderNav() {
  const r = role();
  const link = (href, text) => {
    const active = location.hash.startsWith(href) ? "active" : null;
    return h("a", { href, class: active }, text);
  };
  // Front office (buying) and back office (organising, monitoring) share one
  // login, because a User both buys tickets and runs events; the menu and a
  // strip on back-office pages keep the two apart.
  const items = [];
  if (r) items.push(link("#/events", "活動"));
  if (r === "user" || r === "admin") items.push(link("#/orders", "我的訂單"));
  const back = [];
  if (r === "user") back.push(link("#/manage", "我的活動"));
  if (r === "admin") back.push(link("#/manage", "活動管理"), link("#/admin/monitor", "監控"),
    link("#/admin/users", "使用者"), link("#/admin/orders", "訂單"), link("#/admin/logs", "日誌"));
  if (back.length) items.push(h("span", { class: "nav-zone", "aria-hidden": "true" }, "後台"), ...back);
  clear(document.getElementById("nav"), items);
  const path = location.hash.slice(1).split("?")[0];
  document.body.classList.toggle("backoffice", /^\/(manage|admin)(\/|$)/.test(path));
  const who = document.getElementById("whoami");
  if (auth.user) {
    const icon = h("span", { class: "logout-icon", "aria-hidden": "true" });
    icon.innerHTML = LOGOUT_ICON;
    clear(who,
      h("span", { class: "account", title: `${auth.user.email}（${roleName(r)}）` },
        h("span", { class: "avatar", "aria-hidden": "true" }, (auth.user.email[0] || "?").toUpperCase()),
        h("span", { class: "account-text" },
          h("span", { class: "account-email" }, auth.user.email),
          h("span", { class: "account-role" }, roleName(r)))),
      h("button", { type: "button", class: "small logout", onclick: logout, "aria-label": "登出" },
        icon, h("span", { class: "logout-label" }, "登出")));
  } else {
    clear(who, h("a", { href: "#/login" }, "登入"), " ", h("a", { href: "#/register" }, "註冊"));
  }
}

export const roleName = (r) => ({ admin: "管理者", user: "使用者", viewer: "檢視者" })[r] || r;

const LOGOUT_ICON = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/></svg>';

async function logout() {
  try { await post("/api/v1/auth/logout"); } catch { /* already invalid */ }
  auth.clear();
  location.hash = "#/login";
}

let cleanup = null;
let seq = 0;

async function route() {
  // "#/admin/logs?request_id=…": the query part is the page's, not the route's.
  const path = (location.hash || "#/events").slice(1).split("?")[0] || "/events";
  renderNav();
  const found = match(path);
  const root = document.getElementById("app");
  if (cleanup) { try { cleanup(); } catch {} cleanup = null; }
  if (!found) { clear(root, h("h2", {}, "找不到頁面"), h("a", { href: "#/events" }, "回活動列表")); return; }
  if (!auth.token && !PUBLIC.has(found.pattern)) { location.hash = "#/login"; return; }
  const mine = ++seq;
  clear(root, h("p", { class: "muted" }, "載入中…"));
  try {
    const mod = await found.load();
    if (mine !== seq) return; // the user navigated again meanwhile
    cleanup = (await mod.render(root, found.params, found.view)) || null;
  } catch (e) {
    if (mine !== seq) return;
    clear(root, h("div", { class: "error-box" }, `頁面載入失敗：${e.message || e}`));
  }
}

onUnauthorized(() => {
  auth.clear();
  toast("登入已失效，請重新登入（可能已登出、被停用或角色已變更）", "warn", 6000);
  location.hash = "#/login";
});

startDropdowns();
window.addEventListener("hashchange", route);
window.addEventListener("DOMContentLoaded", route);
export { route, renderNav };
