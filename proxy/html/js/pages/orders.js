// My orders, and the checkout page of one order (pay / wait for the callback / cancel).

import { api, get, post, qs, serverNow } from "../api.js";
import { badge, clear, errorBox, field, flipClock, fmtClock, fmtMoney, fmtTime, h, statusText, toast } from "../ui.js";

export function render(root, params, view) {
  return view === "detail" ? detail(root, Number(params.id)) : list(root, "mine");
}

export async function list(root, scope, title = "我的訂單") {
  const status = h("select", {}, h("option", { value: "" }, "全部狀態"),
    ["pending_payment", "paid", "cancelled", "expired"].map((s) => h("option", { value: s }, statusText(s))));
  const table = h("tbody");
  const more = h("button", { onclick: () => load(false) }, "載入更多");
  const msg = h("div");
  let cursor = null;

  async function load(reset) {
    if (reset) { cursor = null; clear(table); }
    clear(msg);
    try {
      const page = await get(`/api/v1/orders${qs({ scope, status: status.value, limit: 20, cursor })}`);
      for (const o of page.items) table.append(row(o));
      if (!table.children.length) table.append(h("tr", {}, h("td", { colspan: 7, class: "muted" }, "沒有訂單")));
      cursor = page.next_cursor;
      more.hidden = !page.has_more;
    } catch (e) { clear(msg, errorBox(e)); }
  }

  function row(o) {
    const cancel = o.status === "pending_payment" ? h("button", { class: "small", onclick: async () => {
      if (!confirm(`取消訂單 #${o.id}？座位會立即釋放。`)) return;
      try { await post(`/api/v1/orders/${o.id}/cancel`); toast(`訂單 #${o.id} 已取消`); load(true); }
      catch (e) { toast(e.message, "error"); }
    } }, "取消") : null;
    return h("tr", {},
      h("td", {}, h("a", { href: `#/orders/${o.id}` }, `#${o.id}`)),
      h("td", {}, h("a", { href: `#/events/${o.event_id}` }, o.event_title || `活動 ${o.event_id}`)),
      h("td", {}, o.items.map((i) => `${i.zone_code} ${i.row_label}-${i.seat_number}`).join("、")),
      h("td", { class: "num" }, fmtMoney(o.total)),
      h("td", {}, badge(statusText(o.status), o.status)),
      h("td", {}, fmtTime(o.created_at)),
      h("td", {}, cancel));
  }

  status.addEventListener("change", () => load(true));
  clear(root, h("h1", {}, title), h("div", { class: "filters" }, field("狀態", status)), msg,
    h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {},
      ["訂單", "活動", "座位", "總額", "狀態", "下單時間", ""].map((t) => h("th", { scope: "col" }, t)))), table)),
    h("div", { class: "center" }, more));
  return load(true);
}

async function detail(root, orderId) {
  let order;
  let timer = 0;
  let polling = false;
  let closed = false;
  let event = null; // for its title, venue and zone names
  const msg = h("div");
  const zoneName = (code) => event?.zones.find((z) => z.zone_code === code)?.name || `${code} 區`;
  const box = h("div");

  async function refresh() {
    order = await get(`/api/v1/orders/${orderId}`);
    draw();
  }

  function remaining() {
    return Math.max(0, Math.floor((Date.parse(order.hold_expires_at) - serverNow()) / 1000));
  }

  function draw() {
    const pending = order.status === "pending_payment";
    const lastPay = order.payments[order.payments.length - 1];
    const waiting = pending && lastPay?.status === "pending";
    const clock = flipClock({ hours: false });
    const tick = () => {
      const s = remaining();
      clock.set(s);
      if (s === 0 && pending) { clearInterval(timer); setTimeout(refresh, 1500); }
    };
    clearInterval(timer);
    if (pending) { tick(); timer = setInterval(tick, 1000); }

    const pay = (outcome) => async (ev) => {
      const button = ev.currentTarget;
      button.disabled = true;
      clear(msg);
      try {
        const p = await post(`/api/v1/orders/${orderId}/payments`, { outcome });
        toast(`已送出付款（${outcome === "success" ? "模擬成功" : "模擬失敗"}），等待付款結果`);
        if (p.pay_url) order.pay_url = p.pay_url;
        await refresh();
        poll();
      } catch (e) { clear(msg, errorBox(e)); button.disabled = false; }
    };

    const head = {
      pending_payment: ["band", "座位已為你保留",
        `保留到 ${fmtClock(order.hold_expires_at)}，逾時座位會自動釋出給其他人（依伺服器時間計算）。`],
      paid: ["band ink", "付款完成，座位是你的了", `付款時間 ${fmtTime(order.paid_at)}`],
      expired: ["band plain", "保留時間已過", "座位已釋出。回到活動頁可以重新選位。"],
      cancelled: ["band plain", "訂單已取消", "座位已釋出。"],
    }[order.status] || ["band plain", statusText(order.status), ""];
    const step = pending ? 2 : order.status === "paid" ? 4 : 1;
    const steps = h("ol", { class: "steps", "aria-label": "購票步驟", style: { maxWidth: "520px" } },
      ["選位", "保留 10 分鐘", "付款"].map((t, i) => h("li", {
        class: i + 1 < step ? "done" : i + 1 === step ? "now" : null,
        "aria-current": i + 1 === step ? "step" : null }, `${i + 1} ${t}`)));

    clear(box,
      h("section", { class: head[0] }, h("div", { class: "band-inner", style: { alignItems: "center" } },
        h("div", { class: "band-text" },
          h("p", { class: "small" }, `訂單 #${order.id}・`, statusText(order.status)),
          h("h1", {}, head[1]),
          h("p", {}, head[2])),
        pending ? clock.el : null)),
      h("div", { class: "layout-2" },
        h("section", { "aria-label": "座位" },
          steps,
          h("h2", { style: { margin: "1.5rem 0 .2rem" } },
            h("a", { href: `#/events/${order.event_id}`, style: { textDecoration: "none" } },
              event ? event.title : `活動 ${order.event_id}`)),
          event ? h("p", { class: "muted", style: { margin: "0 0 1rem" } }, event.venue) : null,
          order.items.map((i) => h("div", { class: "ticket" },
            h("div", {}, h("span", { class: "small muted" }, zoneName(i.zone_code)),
              h("b", {}, `${i.zone_code} 區 ${i.row_label} 排 ${i.seat_number} 號`)),
            h("div", { class: "stub" }, h("b", {}, fmtMoney(i.unit_price)), h("span", { class: "small muted" }, "票價")))),
          h("p", { class: "muted small" }, `下單 ${fmtTime(order.created_at)}`
            + (order.paid_at ? `・付款 ${fmtTime(order.paid_at)}` : ""))),
        h("aside", { class: "buy", "aria-label": "付款" },
          h("h2", {}, "付款"),
          h("dl", { class: "totals" },
            h("dt", {}, `票價小計（${order.items.length} 張）`), h("dd", {}, fmtMoney(order.subtotal)),
            h("dt", {}, "服務費（5%，四捨五入）"), h("dd", {}, fmtMoney(order.service_fee)),
            h("dt", {}, "總額"), h("dd", {}, fmtMoney(order.total))),
          waiting ? h("p", { class: "pay-status", role: "status" },
            "付款已送出，正在等待付款結果。完成後這裡會自動更新，不用重新整理。") : null,
          lastPay?.status === "failed" && pending
            ? h("p", { class: "warn", role: "status" }, "上一次付款失敗，保留時間內可以再付一次。") : null,
          pending && !waiting ? [
            h("button", { class: "primary big", onclick: pay("success") }, `付款 ${fmtMoney(order.total)}（模擬成功）`),
            h("button", { onclick: pay("failure") }, "模擬付款失敗"),
          ] : null,
          order.pay_url ? h("p", { class: "small" }, h("a", { href: order.pay_url, target: "_blank",
            rel: "noopener" }, "開啟模擬金流頁面")) : null,
          pending ? h("button", { class: "danger", onclick: async () => {
            if (!confirm("取消這筆訂單？座位會立即釋出。")) return;
            try { await post(`/api/v1/orders/${orderId}/cancel`); await refresh(); toast(`訂單 #${orderId} 已取消`); }
            catch (e) { clear(msg, errorBox(e)); }
          } }, "取消訂單並釋出座位") : null,
          msg,
          pending ? h("p", { class: "muted small" }, "重複按付款不會重複扣款，系統會以同一筆訂單處理。") : null,
          order.payments.length ? h("details", {}, h("summary", { class: "small" }, `付款紀錄（${order.payments.length}）`),
            h("ul", { class: "small" }, order.payments.map((p) => h("li", {},
              `${fmtTime(p.created_at)} ${p.payment_id.slice(0, 12)}… ${statusText(p.status)}`
              + (p.needs_refund ? "（需退款）" : ""))))) : null)));
    if (waiting && !polling) poll();
  }

  // The result arrives by the provider's callback. Long poll: the server
  // answers as soon as it is applied (or after 10 s), so one request usually
  // replaces several polls (LOADTEST.md §8.14).
  async function poll() {
    if (polling) return;
    polling = true;
    const before = order.payments[order.payments.length - 1]?.status;
    const giveUpAt = Date.now() + 60_000;
    try {
      while (!closed && Date.now() < giveUpAt) {
        try {
          order = await get(`/api/v1/orders/${orderId}?wait=10`);
        } catch {
          await new Promise((r) => setTimeout(r, 1000)); // network hiccup: try again
          continue;
        }
        const now = order.payments[order.payments.length - 1]?.status;
        if (order.status !== "pending_payment" || now !== "pending") {
          if (order.status === "paid") toast("付款成功！", "success");
          else if (now === "failed" && before === "pending") toast("付款失敗，可再試一次", "warn");
          break;
        }
      }
    } finally {
      if (!closed) draw(); // still "polling" here, so draw() does not start another
      polling = false;
    }
  }

  clear(root, box, h("p", {}, h("a", { class: "back", href: "#/orders" }, "回我的訂單")));
  order = await get(`/api/v1/orders/${orderId}`);
  try { event = await get(`/api/v1/events/${order.event_id}`); } catch { event = null; }
  draw();
  return () => { clearInterval(timer); closed = true; };
}
