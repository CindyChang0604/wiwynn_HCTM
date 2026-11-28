// Admin: users (role, active), logs by request_id (timeline across services), all orders.

import { api, auth, get, qs } from "../api.js";
import { roleName } from "../app.js";
import { badge, clear, errorBox, errorMessage, fmtTime, h, toast } from "../ui.js";
import { list as orderList } from "./orders.js";

export function render(root, _params, view) {
  if (view === "users") return users(root);
  if (view === "logs") return logs(root);
  return orderList(root, "all", "所有訂單");
}

async function users(root) {
  const q = h("input", { type: "search", placeholder: "Email 或名稱" });
  const role = h("select", {}, h("option", { value: "" }, "所有角色"),
    ["admin", "user", "viewer"].map((r) => h("option", { value: r }, roleName(r))));
  const active = h("select", {}, h("option", { value: "" }, "啟用與停用"),
    h("option", { value: "true" }, "啟用中"), h("option", { value: "false" }, "已停用"));
  const table = h("tbody");
  const more = h("button", { onclick: () => load(false) }, "載入更多");
  const msg = h("div");
  let cursor = null;

  async function load(reset) {
    if (reset) { cursor = null; clear(table); }
    clear(msg);
    try {
      const page = await get(`/api/v1/admin/users${qs({ q: q.value, role: role.value,
        is_active: active.value, limit: 25, cursor })}`);
      for (const u of page.items) table.append(row(u));
      cursor = page.next_cursor;
      more.hidden = !page.has_more;
    } catch (e) { clear(msg, errorBox(e)); }
  }

  function row(u) {
    const self = u.id === auth.user?.id;
    const sel = h("select", { class: "small", "aria-label": `${u.email} 的角色` },
      ["admin", "user", "viewer"].map((r) => h("option", { value: r, selected: r === u.role }, roleName(r))));
    const tr = h("tr", {},
      h("td", {}, u.email, self ? h("span", { class: "muted" }, "（你）") : null),
      h("td", {}, u.display_name),
      h("td", {}, sel),
      h("td", {}, u.is_active ? badge("啟用", "paid") : badge("停用", "expired")),
      h("td", {}, fmtTime(u.created_at)),
      h("td", {}, h("button", { class: "small", onclick: () => patch(u, { is_active: !u.is_active }) },
        u.is_active ? "停用" : "啟用")));
    sel.addEventListener("change", () => patch(u, { role: sel.value }, sel));
    return tr;
  }

  async function patch(u, body, sel) {
    const what = body.role ? `角色改為「${roleName(body.role)}」` : body.is_active ? "啟用" : "停用";
    if (!confirm(`${u.email}：${what}？\n此人目前所有的登入會立即失效，需要重新登入。`)) {
      if (sel) sel.value = u.role;
      return;
    }
    try {
      const { data } = await api("PATCH", `/api/v1/admin/users/${u.id}`, { body });
      toast(`${data.email} 已更新，舊的登入已全部失效`, "success");
      if (u.id === auth.user?.id) { auth.clear(); location.hash = "#/login"; return; }
      load(true);
    } catch (e) {
      if (sel) sel.value = u.role;
      toast(errorMessage(e), "error", 6000);
    }
  }

  const filters = h("form", { class: "filters", onsubmit: (ev) => { ev.preventDefault(); load(true); } },
    q, role, active, h("button", { type: "submit" }, "篩選"));
  clear(root, h("h1", {}, "使用者管理"), filters, msg,
    h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {},
      ["Email", "名稱", "角色", "狀態", "建立時間", ""].map((t) => h("th", {}, t)))), table)),
    h("div", { class: "center" }, more),
    h("p", { class: "muted small" }, "系統至少保留一位啟用中的管理者；修改角色或停用後，該使用者的 token 立即失效。"));
  await load(true);
}

const SERVICE_CLASS = { api: "svc-api", worker: "svc-worker", "payment-mock": "svc-pay" };

async function logs(root) {
  const initial = new URLSearchParams(location.hash.split("?")[1] || "").get("request_id") || "";
  const rid = h("input", { type: "search", placeholder: "request_id（回應標頭 X-Request-ID）", value: initial, size: 34 });
  const service = h("select", {}, h("option", { value: "" }, "所有服務"),
    ["api", "worker", "payment-mock"].map((s) => h("option", { value: s }, s)));
  const level = h("select", {}, h("option", { value: "" }, "所有等級"),
    ["INFO", "WARNING", "ERROR"].map((l) => h("option", { value: l }, `${l} 以上`)));
  const out = h("div");

  async function search(ev) {
    ev?.preventDefault();
    clear(out, h("p", { class: "muted" }, "查詢中…"));
    try {
      const lines = await get(`/api/v1/admin/logs${qs({ request_id: rid.value.trim(),
        service: service.value, level: level.value, limit: rid.value.trim() ? 1000 : 200 })}`);
      clear(out, rid.value.trim() ? timeline(lines) : table(lines));
    } catch (e) { clear(out, errorBox(e)); }
  }

  function timeline(lines) {
    // Access lines are written when a request finishes, so a caller's line comes
    // after the lines of the services it called.
    if (!lines.length) return h("p", { class: "muted" }, "查無此 request_id 的日誌（日誌每 0.5 秒批次寫入，剛發生的請求請稍候再查）。");
    const t0 = Date.parse(lines[0].ts);
    const services = [...new Set(lines.map((l) => l.service))];
    return h("div", {},
      h("p", { class: "muted" }, `${lines.length} 行、${services.length} 個服務（${services.join("、")}），`
        + `歷時 ${((Date.parse(lines[lines.length - 1].ts) - t0) / 1000).toFixed(2)} 秒`),
      h("ol", { class: "timeline" }, lines.map((l) => h("li", { class: `lvl-${l.level}` },
        h("span", { class: "t mono" }, `+${((Date.parse(l.ts) - t0) / 1000).toFixed(3)}s`),
        h("span", { class: `svc ${SERVICE_CLASS[l.service] || ""}` }, l.service),
        h("span", { class: "lvl" }, l.level),
        h("span", { class: "msg" }, l.method ? `${l.method} ${l.path} → ${l.status}（${(l.duration_ms ?? 0).toFixed(1)} ms）` : l.message),
        l.extra?.exc ? h("details", {}, h("summary", {}, "例外內容"), h("pre", {}, l.extra.exc)) : null))));
  }

  function table(lines) {
    return h("div", { class: "table-wrap" }, h("table", { class: "table compact" },
      h("thead", {}, h("tr", {}, ["時間", "服務", "等級", "request_id", "內容"].map((t) => h("th", {}, t)))),
      h("tbody", {}, lines.map((l) => h("tr", {},
        h("td", { class: "mono small" }, fmtTime(l.ts)),
        h("td", {}, h("span", { class: `svc ${SERVICE_CLASS[l.service] || ""}` }, l.service)),
        h("td", {}, l.level),
        h("td", { class: "mono small" }, l.request_id ? h("a", { href: "#", onclick: (ev) => {
          ev.preventDefault(); rid.value = l.request_id; search(); } }, l.request_id) : "—"),
        h("td", {}, l.method ? `${l.method} ${l.path} → ${l.status}` : l.message))))));
  }

  clear(root, h("h1", {}, "日誌查詢"),
    h("p", { class: "muted" }, "輸入 request_id，依時間列出這個請求在 API、背景 worker、模擬金流留下的所有日誌；留空則顯示最新日誌。"),
    h("form", { class: "filters", onsubmit: search }, rid, service, level, h("button", { type: "submit", class: "primary" }, "查詢")),
    out);
  await search();
}
