import { get, qs, serverNow } from "../api.js";
import { badge, clear, errorBox, fmtMoney, fmtTime, h, statusText } from "../ui.js";

export function saleState(e, now = serverNow()) {
  const start = Date.parse(e.sale_start_at), end = Date.parse(e.sale_end_at);
  if (e.status !== "published") return ["draft", "草稿"];
  if (now < start) return ["soon", "尚未開賣"];
  if (now >= end) return ["ended", "已截止"];
  return ["onsale", "開賣中"];
}

export async function render(root) {
  const q = h("input", { type: "search", placeholder: "搜尋標題或說明" });
  const category = h("input", { type: "text", placeholder: "類別，例如 concert", size: 14 });
  const sort = h("select", {},
    h("option", { value: "sale_start_at" }, "開賣時間（早→晚）"),
    h("option", { value: "-sale_start_at" }, "開賣時間（晚→早）"),
    h("option", { value: "-created_at" }, "最新建立"),
    h("option", { value: "title" }, "標題"));
  const list = h("div", { class: "grid" });
  const more = h("button", { onclick: () => load(false) }, "載入更多");
  const msg = h("div");
  let cursor = null;

  async function load(reset) {
    if (reset) { cursor = null; clear(list); }
    more.disabled = true;
    clear(msg);
    try {
      const page = await get(`/api/v1/events${qs({ q: q.value, category: category.value,
        sort: sort.value, limit: 12, cursor })}`);
      for (const e of page.items) list.append(card(e));
      if (!list.children.length) list.append(h("p", { class: "muted" }, "沒有符合的活動"));
      cursor = page.next_cursor;
      more.hidden = !page.has_more;
    } catch (e) {
      clear(msg, errorBox(e));
    } finally {
      more.disabled = false;
    }
  }

  const filters = h("form", { class: "filters", onsubmit: (ev) => { ev.preventDefault(); load(true); } },
    q, category, sort, h("button", { type: "submit" }, "篩選"));
  sort.addEventListener("change", () => load(true));
  clear(root, h("h1", {}, "活動"), filters, msg, list, h("div", { class: "center" }, more));
  await load(true);
}

function card(e) {
  const [kind, label] = saleState(e);
  const minPrice = e.zones.length ? Math.min(...e.zones.map((z) => z.price)) : null;
  return h("a", { class: "card event-card", href: `#/events/${e.id}` },
    h("div", { class: "row between" }, h("strong", {}, e.title), badge(label, kind)),
    h("div", { class: "muted" }, `${e.venue}・${e.category}`),
    h("div", {}, `開賣 ${fmtTime(e.sale_start_at)}`),
    h("div", { class: "muted" }, `截止 ${fmtTime(e.sale_end_at)}`),
    h("div", { class: "row between" },
      h("span", {}, minPrice === null ? "" : `${fmtMoney(minPrice)} 起`),
      h("span", { class: "muted" }, `${e.seat_count} 席${e.status === "draft" ? `・${statusText("draft")}` : ""}`)));
}
