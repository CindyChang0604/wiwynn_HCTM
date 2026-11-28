// Event list as a departure board: the next sale counts down in the band on
// top, and each row hangs its sale time in large figures.

import { get, qs, serverNow } from "../api.js";
import { badge, clear, errorBox, field, flipClock, fmtClock, fmtDate, fmtDuration, fmtMoney, fmtNum,
  fmtWhen, h, CATEGORIES, categoryName, hydrateEventImage } from "../ui.js";

export function saleState(e, now = serverNow()) {
  const start = Date.parse(e.sale_start_at), end = Date.parse(e.sale_end_at);
  if (e.status !== "published") return ["draft", "草稿"];
  if (now < start) return ["soon", "尚未開賣"];
  if (now >= end) return ["ended", "已截止"];
  return ["onsale", "開賣中"];
}

const DAY = 86_400_000;

export async function render(root) {
  const q = h("input", { type: "search", placeholder: "標題或說明" });
  const category = h("select", {}, h("option", { value: "" }, "所有類別"),
    CATEGORIES.map(([c, name]) => h("option", { value: c }, name)));
  const sort = h("select", {},
    h("option", { value: "sale_start_at" }, "開賣時間（早到晚）"),
    h("option", { value: "-sale_start_at" }, "開賣時間（晚到早）"),
    h("option", { value: "-created_at" }, "最新建立"),
    h("option", { value: "title" }, "標題"));
  const rows = h("tbody");
  const more = h("button", { type: "button", onclick: () => load(false) }, "載入更多活動");
  const msg = h("div");
  const band = h("section", { class: "band", hidden: true, "aria-label": "下一場開賣" });
  let cursor = null;
  let ticking = []; // rows whose status counts down: [{event, cell}]
  let next = null; // the event in the band
  let clock = null;

  async function load(reset) {
    if (reset) { cursor = null; clear(rows); ticking = []; }
    more.disabled = true;
    clear(msg);
    try {
      const page = await get(`/api/v1/events${qs({ status: "published", q: q.value, category: category.value,
        sort: sort.value, limit: 12, cursor })}`);
      for (const e of page.items) rows.append(row(e));
      if (!rows.children.length) {
        rows.append(h("tr", {}, h("td", { colspan: 5, class: "muted" },
          "沒有符合的活動。換個關鍵字，或清空類別再篩選一次。")));
      }
      cursor = page.next_cursor;
      more.hidden = !page.has_more;
      tick();
    } catch (e) {
      clear(msg, errorBox(e));
    } finally {
      more.disabled = false;
    }
  }

  // The band shows the soonest sale that has not started, whatever the filters say.
  async function loadNext() {
    try {
      const page = await get(`/api/v1/events${qs({ status: "published", sort: "sale_start_at",
        sale_from: new Date(serverNow()).toISOString(), limit: 1 })}`);
      next = page.items[0] || null;
    } catch { next = null; }
    band.hidden = !next;
    if (!next) return;
    clock = flipClock({ label: `${fmtWhen(next.sale_start_at)} 開賣，倒數` });
    clock.el.classList.add("medium");
    clear(band, h("div", { class: "band-inner" },
      h("div", { class: "band-text" },
        h("p", { style: { fontWeight: 500 } }, "下一場開賣"),
        h("h2", { class: "band-title" }, next.title),
        h("p", {}, `${next.venue}・${next.seat_count.toLocaleString()} 席`
          + (next.zones.length ? `・${fmtMoney(minPrice(next))} 起` : "")),
        h("p", { style: { marginTop: ".75rem" } },
          h("a", { class: "button dark", href: `#/events/${next.id}` }, "看座位與票價"))),
      clock.el));
    tick();
  }

  function row(e) {
    const [kind, label] = saleState(e);
    const status = h("td", { class: "state" });
    const cover = e.cover_image_url
      ? h("img", { class: "event-thumb", alt: `${e.title} 主圖`, loading: "lazy" }) : null;
    if (cover) hydrateEventImage(cover, e.cover_image_url);
    const tr = h("tr", { class: kind === "ended" ? "ended" : null },
      h("td", { class: "when" }, h("b", {}, fmtClock(e.sale_start_at)), h("span", {}, fmtDate(e.sale_start_at))),
      h("td", { class: "ev" },
        cover,
        h("a", { class: "title", href: `#/events/${e.id}` }, e.title),
        h("div", { class: "small muted" }, `${categoryName(e.category)}・${fmtNum(e.seat_count)} 席`)),
      h("td", { class: "venue" }, e.venue),
      h("td", { class: "price" }, e.zones.length ? `${fmtMoney(minPrice(e))} 起` : "—"),
      status);
    if (kind === "soon") ticking.push({ event: e, cell: status });
    else clear(status, badge(label, kind));
    return tr;
  }

  // One timer drives the band and every row that is about to open.
  function tick() {
    const now = serverNow();
    for (const t of ticking) {
      const left = Date.parse(t.event.sale_start_at) - now;
      if (left <= 0) { clear(t.cell, badge("開賣中", "onsale")); continue; }
      clear(t.cell, badge(left < DAY ? `${fmtDuration(left / 1000)} 後開賣` : `${fmtDate(t.event.sale_start_at)} 開賣`,
        "soon"));
    }
    ticking = ticking.filter((t) => Date.parse(t.event.sale_start_at) > now);
    if (next && clock) {
      const left = (Date.parse(next.sale_start_at) - now) / 1000;
      clock.set(left);
      if (left <= 0) { next = null; loadNext(); }
    }
  }
  const timer = setInterval(tick, 1000);

  const filters = h("form", { class: "filters", onsubmit: (ev) => { ev.preventDefault(); load(true); } },
    field("搜尋活動", q), field("類別", category), field("排序", sort),
    h("button", { type: "submit" }, "篩選"));
  filters.children[0].classList.add("wide");
  sort.addEventListener("change", () => load(true));
  clear(root, band,
    h("h1", { class: "sr-only" }, "活動"),
    filters, msg,
    h("div", { class: "table-wrap" }, h("table", { class: "board" },
      h("thead", {}, h("tr", {}, ["開賣", "活動", "場館", "票價", "狀態"].map((t) => h("th", { scope: "col" }, t)))),
      rows)),
    h("div", { class: "center" }, more));
  await Promise.all([loadNext(), load(true)]);
  return () => clearInterval(timer);
}

const minPrice = (e) => Math.min(...e.zones.map((z) => z.price));
