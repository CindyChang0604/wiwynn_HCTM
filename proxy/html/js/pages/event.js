// Event page: live seat map (WebSocket, seq-ordered, self-healing) and buying.

import { api, auth, download, get, newIdempotencyKey, qs, serverNow, wsUrl } from "../api.js";
import { canBuy, isAdmin, route } from "../app.js";
import { SeatCanvas } from "../seatmap.js";
import { SeatStream } from "../stream.js";
import { badge, clear, errorBox, errorMessage, field, flipClock, fmtMoney, fmtWhen, h, statusText,
  toast, categoryName } from "../ui.js";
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
  const seqText = h("span", { class: "muted small", hidden: !isAdmin() }); // stream position: for operators
  const counts = h("p", { class: "counts", style: { margin: 0 } });
  const notice = h("div", { class: "notice-slot", role: "status" });
  const canvas = h("canvas", { class: "seatmap", role: "img", "aria-label": "座位圖" });
  const wrap = h("div", { class: "seatmap-wrap" }, canvas);
  const tip = h("div", { class: "seat-tip", hidden: true });
  const importBox = h("div");
  const buyBox = h("aside", { class: "buy", "aria-label": "購票" });
  const bar = h("div", { class: "mobile-bar", hidden: true });

  clear(root,
    h("div", { class: "event-head" },
      h("div", {},
        h("a", { class: "back", href: "#/events" }, "回活動列表"),
        h("h1", {}, event.title, badge(saleLabel, saleKind)),
        h("p", { class: "muted" }, `${event.venue}・${categoryName(event.category)}・販售 ${fmtWhen(event.sale_start_at)}`
          + ` 到 ${fmtWhen(event.sale_end_at)}`),
        event.description ? h("p", { class: "event-description", style: { marginTop: ".5rem", maxWidth: "70ch" } }, event.description) : null),
      h("div", { class: "row wrap" }, conn, seqText, mayReport ? reportButton(eventId) : null)),
    h("div", { class: "layout-2" },
      h("section", { class: "seatmap-panel", "aria-label": "座位圖" },
        h("div", { class: "row between wrap" }, legend(), counts),
        notice, wrap, tip, importBox),
      buyBox),
    bar);

  // --- canvas
  const map = new SeatCanvas(canvas, {
    colorOf: (sid) => {
      if (selected.has(sid)) return "selected";
      const st = view?.status.get(sid);
      if (st === "held" && mine.has(sid)) return "mine";
      return st;
    },
    zoneLabel: (code) => `${code}${zoneName.get(code) ? " " + zoneName.get(code) : ""}`
      + `・${fmtMoney(zonePrice.get(code) ?? 0)}`,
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
    else if (view.status.get(sid) !== "available") return say("這個座位已被保留或售出，請選其他空位。");
    else if (selected.size >= MAX_TICKETS) return say(`一筆訂單最多 ${MAX_TICKETS} 張，先移除一張再選。`);
    else selected.add(sid);
    map.update([sid]);
    renderBuy();
  });

  function renderCounts() {
    const c = { available: 0, held: 0, sold: 0 };
    for (const st of view.status.values()) c[st] = (c[st] || 0) + 1;
    clear(counts, `可選 ${c.available.toLocaleString()}・保留中 ${c.held.toLocaleString()}・`
      + `已售出 ${c.sold.toLocaleString()}`);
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
        // The API lists zones by code; draw the dearest nearest the stage, as venues are sold.
        map.setSeats(snapshot.seats, [...event.zones]
          .sort((a, b) => b.price - a.price || a.zone_code.localeCompare(b.zone_code))
          .map((z) => z.zone_code));
      } else {
        const lost = ids.filter((sid) => selected.has(sid) && status !== "available");
        for (const sid of lost) selected.delete(sid);
        if (status !== "held") for (const sid of ids) mine.delete(sid);
        if (lost.length) {
          say(`${lost.map(seatName).join("、")} 剛被別人買走了，已從你的選擇移除。`);
          renderBuy();
          map.flash(lost);
        }
        map.update(ids);
      }
      seqText.textContent = `seq ${v.seq}`;
      renderCounts();
    },
    onState: (state, code) => {
      const text = { connecting: "連線中…", live: "座位狀態即時更新中", reconnecting: "重新連線中…",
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

  // One line above the map for what just happened to this viewer's seats.
  function say(text) {
    clear(notice, h("div", { class: "notice" }, h("span", {}, text),
      h("button", { type: "button", onclick: () => clear(notice) }, "知道了")));
  }

  function seatName(sid) {
    const s = seatInfo.get(sid);
    return s ? `${s.zone_code} 區 ${s.row_label} 排 ${s.seat_number} 號` : `#${sid}`;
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

  let saleTimer = 0;

  function renderBuy() {
    bar.hidden = true;
    if (!canBuy()) {
      clear(buyBox, h("h2", {}, "購票"), h("p", { class: "muted" }, "檢視者帳號只能瀏覽，不能購票。"));
      return;
    }
    if (saleKind === "soon") {
      // Count down to the sale here; at zero the page reloads into buying mode.
      const clock = flipClock({ small: true, label: `${fmtWhen(event.sale_start_at)} 開賣` });
      const tick = () => {
        const left = (Date.parse(event.sale_start_at) - serverNow()) / 1000;
        clock.set(left);
        if (left <= 0) { clearInterval(saleTimer); route(); }
      };
      tick();
      clearInterval(saleTimer);
      saleTimer = setInterval(tick, 1000);
      clear(buyBox, h("h2", {}, "距離開賣"), clock.el,
        h("p", { class: "muted small" }, "開賣時這頁會自動切換成購票模式，不用重新整理。"));
      return;
    }
    if (saleKind !== "onsale") {
      clear(buyBox, h("h2", {}, "購票"), h("p", { class: "muted" },
        saleKind === "draft" ? "這個活動還是草稿，尚未開放購票。" : "這個活動已截止售票。"));
      return;
    }
    const steps = h("ol", { class: "steps", "aria-label": "購票步驟" },
      h("li", { class: "now", "aria-current": "step" }, "1 選位"), h("li", {}, "2 保留 10 分鐘"), h("li", {}, "3 付款"));
    const tab = (key, text, disabled) => h("button", { type: "button", role: "tab",
      class: mode === key ? "active" : null, "aria-selected": String(mode === key), disabled,
      onclick: () => { mode = key; attempt = null; renderBuy(); } }, text);
    const tabs = h("div", { class: "tabs", role: "tablist", "aria-label": "購票方式" },
      tab("seats", "自選座位", tooBig), tab("zone", "依區域配位"));
    const msg = h("div");
    let body, subtotal;
    let content;
    if (mode === "seats") {
      const ids = [...selected];
      subtotal = ids.reduce((s, sid) => s + (zonePrice.get(seatInfo.get(sid).zone_code) ?? 0), 0);
      body = { seat_ids: ids };
      content = [
        h("p", { class: "strong" }, "已選 ", h("span", { class: "figure", style: { fontSize: "1.4rem" } },
          String(ids.length)), ` / ${MAX_TICKETS} 張`),
        ids.length ? h("ul", { class: "picked" }, ids.map((sid) => h("li", {}, h("span", {}, seatName(sid)),
          h("span", {}, fmtMoney(zonePrice.get(seatInfo.get(sid)?.zone_code) ?? 0),
            h("button", { type: "button", class: "link", "aria-label": `移除 ${seatName(sid)}`,
              onclick: () => { selected.delete(sid); map.update([sid]); renderBuy(); } }, "移除")))))
          : h("p", { class: "empty-pick" }, `在座位圖上點空位來選，最多 ${MAX_TICKETS} 張。`),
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
        h("p", { class: "muted small" }, "系統會在你選的區域裡挑出最前面的空位。")];
      subtotal = (zonePrice.get(event.zones[0]?.zone_code) ?? 0);
      body = { zone_code: event.zones[0]?.zone_code, quantity: 1 };
    }
    const totalsBox = h("div", {}, totals(subtotal));
    if (mode === "seats" && selected.size) {
      const smooth = !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
      clear(bar, h("p", {}, `已選 ${selected.size} / ${MAX_TICKETS} 張`,
        h("span", { class: "figure" }, fmtMoney(subtotal + feeOf(subtotal)))),
      h("button", { type: "button", class: "primary",
        onclick: () => buyBox.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" }) }, "確認並下單"));
      bar.hidden = false;
    }
    const submit = h("button", { class: "primary big", disabled: mode === "seats" && !selected.size,
      onclick: () => order(body, submit, msg) }, attempt ? "重試下單（同一筆）" : "下單並保留座位");
    clear(buyBox, h("h2", { class: "sr-only" }, "購票"), steps, tabs, content, totalsBox, msg, submit,
      h("p", { class: "muted small" }, "每人每場最多 4 張。下單後座位保留 10 分鐘，請在時限內付款。"));
  }

  function totals(subtotal) {
    const fee = feeOf(subtotal);
    return h("dl", { class: "totals" },
      h("dt", {}, "票價小計"), h("dd", {}, fmtMoney(subtotal)),
      h("dt", {}, "服務費（5%）"), h("dd", {}, fmtMoney(fee)),
      h("dt", {}, "總額"), h("dd", {}, fmtMoney(subtotal + fee)));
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
  return () => { stream.stop(); clearInterval(saleTimer); window.removeEventListener("resize", onResize); };
}

function legend() {
  const item = (key, text) => h("li", {}, h("span", { class: `swatch ${key}`, "aria-hidden": "true" }), text);
  return h("ul", { class: "legend", "aria-label": "座位圖例" }, item("available", "可選"), item("selected", "已選"),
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
