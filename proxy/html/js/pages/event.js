// Event page: live seat map (WebSocket, seq-ordered, self-healing) and buying.

import { api, auth, download, get, newIdempotencyKey, qs, wsUrl } from "../api.js";
import { canBuy } from "../app.js";
import { COLORS, SeatCanvas } from "../seatmap.js";
import { SeatStream } from "../stream.js";
import { badge, clear, errorBox, errorMessage, field, fmtMoney, fmtTime, h, statusText,
  toast } from "../ui.js";
import { saleState } from "./events.js";

const MAX_TICKETS = 4;
// The seat map is built for venues up to tens of thousands of seats (10,000 in
// the requirements). Beyond that the snapshot alone is megabytes of JSON, so
// such an event (e.g. the 1.25 M-seat report test event) offers zone booking only.
export const MAX_MAP_SEATS = 20_000;
export const feeOf = (subtotal) => Math.floor(subtotal * 0.05 + 0.5); // display only: server decides

export async function render(root, { id }) {
  const eventId = Number(id);
  const { data: event } = await api("GET", `/api/v1/events/${eventId}`);
  const zonePrice = new Map(event.zones.map((z) => [z.zone_code, z.price]));
  const zoneName = new Map(event.zones.map((z) => [z.zone_code, z.name]));
  const [saleKind, saleLabel] = saleState(event);
  const buying = canBuy() && saleKind === "onsale";
  const me = auth.user;
  const mayReport = me && (me.role !== "user" || me.id === event.owner_id);

  // --- my unpaid orders on this event: their seats are shown as "mine"
  const mine = new Set();
  if (canBuy()) {
    try {
      const page = await get(`/api/v1/orders${qs({ event_id: eventId, status: "pending_payment", limit: 100 })}`);
      for (const o of page.items) {
        if (o.event_id === eventId && o.status === "pending_payment") {
          for (const it of o.items) mine.add(it.seat_id);
        }
      }
    } catch { /* not essential */ }
  }

  const seatInfo = new Map(); // id -> {zone_code,row_label,seat_number}
  const selected = new Set();
  let view = null;

  // --- page skeleton
  const conn = h("span", { class: "conn" }, "連線中…");
  const seqText = h("span", { class: "muted" });
  const counts = h("div", { class: "counts" });
  const canvas = h("canvas", { class: "seatmap", role: "img", "aria-label": "座位圖" });
  const wrap = h("div", { class: "seatmap-wrap" }, canvas);
  const tip = h("div", { class: "seat-tip", hidden: true });
  const importBox = h("div");
  const buyBox = h("div", { class: "card buy" });

  clear(root,
    h("p", {}, h("a", { href: "#/events" }, "← 活動列表")),
    h("div", { class: "row between wrap" },
      h("h1", {}, event.title, " ", badge(saleLabel, saleKind)),
      mayReport ? reportButton(eventId) : null),
    h("p", { class: "muted" }, `${event.venue}・${event.category}・開賣 ${fmtTime(event.sale_start_at)}`
      + ` ～ ${fmtTime(event.sale_end_at)}`),
    event.description ? h("p", {}, event.description) : null,
    h("div", { class: "layout-2" },
      h("section", { class: "card" },
        h("div", { class: "row between wrap" }, h("h2", {}, "座位圖"),
          h("div", { class: "row" }, conn, seqText)),
        legend(), counts, wrap, tip, importBox),
      buyBox));

  // --- canvas
  const map = new SeatCanvas(canvas, {
    colorOf: (sid) => {
      if (selected.has(sid)) return "selected";
      const st = view?.status.get(sid);
      if (st === "held" && mine.has(sid)) return "mine";
      return st;
    },
    zoneLabel: (code) => `${code}${zoneName.get(code) ? " " + zoneName.get(code) : ""}`
      + `（${fmtMoney(zonePrice.get(code) ?? 0)}）`,
  });
  const onResize = () => map.resize();
  window.addEventListener("resize", onResize);

  canvas.addEventListener("mousemove", (ev) => {
    const sid = map.seatAt(ev);
    if (!sid) { tip.hidden = true; return; }
    const s = seatInfo.get(sid);
    tip.textContent = `${s.zone_code} 區 ${s.row_label} 排 ${s.seat_number} 號・`
      + `${statusText(view.status.get(sid))}・${fmtMoney(zonePrice.get(s.zone_code) ?? 0)}`;
    tip.style.left = `${ev.offsetX + 14}px`;
    tip.style.top = `${ev.offsetY + 14}px`;
    tip.hidden = false;
  });
  canvas.addEventListener("mouseleave", () => { tip.hidden = true; });
  canvas.addEventListener("click", (ev) => {
    const sid = map.seatAt(ev);
    if (!sid || !buying) return;
    if (selected.has(sid)) selected.delete(sid);
    else if (view.status.get(sid) !== "available") return toast("這個座位不可選", "warn");
    else if (selected.size >= MAX_TICKETS) return toast(`一筆訂單最多 ${MAX_TICKETS} 張`, "warn");
    else selected.add(sid);
    map.update([sid]);
    renderBuy();
  });

  function renderCounts() {
    const c = { available: 0, held: 0, sold: 0 };
    for (const st of view.status.values()) c[st] = (c[st] || 0) + 1;
    clear(counts, `可選 ${c.available}・保留中 ${c.held}・已售出 ${c.sold}`);
  }

  // --- live stream
  const stream = new SeatStream({
    eventId,
    fetchJson: get,
    makeSocket: (path) => new WebSocket(wsUrl(`${path}&token=${encodeURIComponent(auth.token)}`)),
    onChange: ({ ids, view: v, snapshot, status }) => {
      view = v;
      if (snapshot) {
        for (const s of snapshot.seats) seatInfo.set(s.id, s);
        map.setSeats(snapshot.seats, event.zones.map((z) => z.zone_code));
      } else {
        const lost = ids.filter((sid) => selected.has(sid) && status !== "available");
        for (const sid of lost) selected.delete(sid);
        if (lost.length) {
          toast(`你選的 ${lost.map(label).join("、")} 剛被別人買走了`, "warn");
          renderBuy();
        }
        if (status !== "held") for (const sid of ids) mine.delete(sid);
        map.update(ids);
      }
      seqText.textContent = `seq ${v.seq}`;
      renderCounts();
    },
    onState: (state, code) => {
      const text = { connecting: "連線中…", live: "● 即時", reconnecting: "重新連線中…",
        closed: code === 4401 ? "登入已失效" : code === 4404 ? "看不到這個活動" : "已中斷" }[state];
      conn.textContent = text;
      conn.className = `conn ${state}`;
    },
    onMessage: (msg) => {
      if (msg.type === "import_progress") showImport(msg);
    },
  });
  const tooBig = event.seat_count > MAX_MAP_SEATS;
  if (tooBig) {
    clear(wrap, h("p", { class: "muted", style: { padding: "1rem" } },
      `這個活動有 ${event.seat_count.toLocaleString()} 個座位，超過座位圖的上限 `
      + `${MAX_MAP_SEATS.toLocaleString()}，不載入座位圖；請用「依區域配位」購票。`));
    conn.textContent = "未連線（座位過多）";
  } else {
    stream.start().catch((e) => clear(importBox, errorBox(e)));
  }

  function label(sid) {
    const s = seatInfo.get(sid);
    return s ? `${s.zone_code} ${s.row_label}-${s.seat_number}` : `#${sid}`;
  }

  function showImport(msg) {
    const pct = msg.total_rows ? Math.round((msg.processed_rows / msg.total_rows) * 100) : null;
    clear(importBox, h("div", { class: "import-live" },
      `座位匯入 ${statusText(msg.status || "running")}：`,
      h("progress", { max: 100, value: pct ?? 0 }),
      pct === null ? "" : ` ${pct}%`,
      msg.inserted_rows !== undefined ? `（新增 ${msg.inserted_rows}、錯誤 ${msg.error_rows ?? 0}）` : ""));
  }

  // --- buying
  let mode = event.seat_count > MAX_MAP_SEATS ? "zone" : "seats";
  let attempt = null; // {key, body}: reused when the same attempt is retried

  function renderBuy() {
    if (!canBuy()) {
      clear(buyBox, h("h2", {}, "購票"), h("p", { class: "muted" }, "檢視者帳號只能瀏覽，不能購票。"));
      return;
    }
    if (saleKind !== "onsale") {
      clear(buyBox, h("h2", {}, "購票"), h("p", { class: "muted" }, `目前${saleLabel}。`));
      return;
    }
    const tabs = h("div", { class: "tabs" },
      h("button", { class: mode === "seats" ? "active" : null, disabled: tooBig,
        onclick: () => { mode = "seats"; attempt = null; renderBuy(); } }, "自選座位"),
      h("button", { class: mode === "zone" ? "active" : null,
        onclick: () => { mode = "zone"; attempt = null; renderBuy(); } }, "依區域配位"));
    const msg = h("div");
    let body, subtotal;
    let content;
    if (mode === "seats") {
      const ids = [...selected];
      subtotal = ids.reduce((s, sid) => s + (zonePrice.get(seatInfo.get(sid).zone_code) ?? 0), 0);
      body = { seat_ids: ids };
      content = [
        h("p", { class: "muted" }, `在座位圖上點選可選座位，最多 ${MAX_TICKETS} 張。`),
        ids.length ? h("ul", { class: "picked" }, ids.map((sid) => h("li", {}, label(sid), " ",
          h("button", { class: "link", onclick: () => { selected.delete(sid); map.update([sid]);
            renderBuy(); } }, "移除")))) : h("p", { class: "muted" }, "尚未選擇座位"),
      ];
    } else {
      const zone = h("select", {}, event.zones.map((z) => h("option", { value: z.zone_code },
        `${z.zone_code} ${z.name}（${fmtMoney(z.price)}）`)));
      const qty = h("select", {}, [1, 2, 3, 4].map((n) => h("option", { value: n }, `${n} 張`)));
      const update = () => {
        subtotal = (zonePrice.get(zone.value) ?? 0) * Number(qty.value);
        body = { zone_code: zone.value, quantity: Number(qty.value) };
        clear(totalsBox, totals(subtotal));
      };
      zone.addEventListener("change", () => { attempt = null; update(); });
      qty.addEventListener("change", () => { attempt = null; update(); });
      content = [field("區域", zone), field("張數", qty),
        h("p", { class: "muted" }, "由系統在資料庫內挑選該區第一批空位。")];
      subtotal = (zonePrice.get(event.zones[0]?.zone_code) ?? 0);
      body = { zone_code: event.zones[0]?.zone_code, quantity: 1 };
    }
    const totalsBox = h("div", {}, totals(subtotal));
    const submit = h("button", { class: "primary", disabled: mode === "seats" && !selected.size,
      onclick: () => order(body, submit, msg) }, attempt ? "重試下單（同一筆）" : "下單並保留座位");
    clear(buyBox, h("h2", {}, "購票"), tabs, content, totalsBox, msg, submit,
      h("p", { class: "muted small" }, "每人每場最多 4 張。下單後座位保留 10 分鐘，請在時限內付款。"));
  }

  function totals(subtotal) {
    const fee = feeOf(subtotal);
    return h("dl", { class: "totals" },
      h("dt", {}, "票價小計"), h("dd", {}, fmtMoney(subtotal)),
      h("dt", {}, "服務費（5%）"), h("dd", {}, fmtMoney(fee)),
      h("dt", {}, "總額"), h("dd", { class: "strong" }, fmtMoney(subtotal + fee)));
  }

  async function order(body, button, msg) {
    const same = attempt && JSON.stringify(attempt.body) === JSON.stringify(body);
    if (!same) attempt = { key: newIdempotencyKey(), body };
    button.disabled = true;
    clear(msg);
    try {
      const { data, res } = await api("POST", `/api/v1/events/${eventId}/orders`,
        { body, headers: { "Idempotency-Key": attempt.key } });
      if (res.headers.get("Idempotent-Replayed")) toast("這筆下單之前已成功，顯示原本的訂單", "info");
      attempt = null;
      selected.clear();
      location.hash = `#/orders/${data.id}`;
    } catch (e) {
      if (e.status === undefined || e.status >= 500 || e.code === "IDEMPOTENCY_IN_PROGRESS") {
        // Unknown outcome: keep the key so a retry cannot create a second order.
        clear(msg, errorBox(e), h("p", { class: "muted small" },
          `可放心重試：會沿用同一個 Idempotency-Key（${attempt.key.slice(0, 8)}…），不會重複下單。`));
        button.textContent = "重試下單（同一筆）";
      } else {
        attempt = null; // a definite answer: the next click is a new attempt
        clear(msg, errorBox(e));
        if (e.code === "SEAT_UNAVAILABLE") {
          for (const sid of [...selected]) if (view.status.get(sid) !== "available") selected.delete(sid);
          map.drawAll();
        }
      }
      button.disabled = false;
    }
  }

  renderBuy();
  return () => { stream.stop(); window.removeEventListener("resize", onResize); };
}

function legend() {
  const item = (key, text) => h("span", { class: "legend-item" },
    h("i", { style: { background: COLORS[key] } }), text);
  return h("div", { class: "legend" }, item("available", "可選"), item("selected", "已選"),
    item("mine", "我的保留"), item("held", "他人保留"), item("sold", "已售出"));
}

function reportButton(eventId) {
  const tz = h("select", { "aria-label": "報表時區" },
    ["Asia/Taipei", "UTC", "Asia/Tokyo", "America/Los_Angeles"].map((z) => h("option", { value: z }, z)));
  const btn = h("button", {
    onclick: async () => {
      btn.disabled = true;
      btn.textContent = "產生中…";
      try {
        await download(`/api/v1/events/${eventId}/reports/sales.xlsx${qs({ tz: tz.value })}`,
          `sales-event-${eventId}.xlsx`);
      } catch (e) {
        toast(errorMessage(e), "error", 6000);
      } finally {
        btn.disabled = false;
        btn.textContent = "下載銷售報表";
      }
    },
  }, "下載銷售報表");
  return h("div", { class: "row" }, tz, btn);
}
