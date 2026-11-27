// My orders, and the checkout page of one order (pay / wait for the callback / cancel).

import { api, get, post, qs, serverNow } from "../api.js";
import { badge, clear, errorBox, fmtMoney, fmtTime, h, statusText, toast } from "../ui.js";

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
      h("td", {}, h("a", { href: `#/events/${o.event_id}` }, `活動 ${o.event_id}`)),
      h("td", {}, o.items.map((i) => `${i.zone_code} ${i.row_label}-${i.seat_number}`).join("、")),
      h("td", { class: "num" }, fmtMoney(o.total)),
      h("td", {}, badge(statusText(o.status), o.status)),
      h("td", {}, fmtTime(o.created_at)),
      h("td", {}, cancel));
  }

  status.addEventListener("change", () => load(true));
  clear(root, h("h1", {}, title), h("div", { class: "filters" }, status), msg,
    h("table", { class: "table" }, h("thead", {}, h("tr", {},
      ["訂單", "活動", "座位", "總額", "狀態", "下單時間", ""].map((t) => h("th", {}, t)))), table),
    h("div", { class: "center" }, more));
  return load(true);
}

async function detail(root, orderId) {
  let order;
  let timer = 0;
  let polling = 0;
  const msg = h("div");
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
    const countdown = h("strong", { class: "countdown" });
    const tick = () => {
      const s = remaining();
      countdown.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
      if (s === 0 && pending) { clearInterval(timer); setTimeout(refresh, 1500); }
    };
    clearInterval(timer);
    if (pending) { tick(); timer = setInterval(tick, 1000); }

    const pay = (outcome) => async (ev) => {
      ev.target.disabled = true;
      clear(msg);
      try {
        const p = await post(`/api/v1/orders/${orderId}/payments`, { outcome });
        toast(`已送出付款（${outcome === "success" ? "模擬成功" : "模擬失敗"}），等待金流通知…`);
        if (p.pay_url) order.pay_url = p.pay_url;
        await refresh();
        poll();
      } catch (e) { clear(msg, errorBox(e)); ev.target.disabled = false; }
    };

    clear(box,
      h("div", { class: "row between wrap" },
        h("h1", {}, `訂單 #${order.id} `, badge(statusText(order.status), order.status)),
        h("a", { href: `#/events/${order.event_id}` }, "回到活動座位圖")),
      h("div", { class: "layout-2" },
        h("section", { class: "card" },
          h("h2", {}, "座位"),
          h("table", { class: "table" }, h("tbody", {}, order.items.map((i) => h("tr", {},
            h("td", {}, `${i.zone_code} 區 ${i.row_label} 排 ${i.seat_number} 號`),
            h("td", { class: "num" }, fmtMoney(i.unit_price)))))),
          h("dl", { class: "totals" },
            h("dt", {}, "票價小計"), h("dd", {}, fmtMoney(order.subtotal)),
            h("dt", {}, "服務費（5%，四捨五入）"), h("dd", {}, fmtMoney(order.service_fee)),
            h("dt", {}, "總額"), h("dd", { class: "strong" }, fmtMoney(order.total))),
          h("p", { class: "muted small" }, `下單 ${fmtTime(order.created_at)}`
            + (order.paid_at ? `・付款 ${fmtTime(order.paid_at)}` : ""))),
        h("section", { class: "card" },
          h("h2", {}, "付款"),
          pending ? h("p", {}, "保留剩餘 ", countdown,
            h("span", { class: "muted small" }, "（依伺服器時間計算，到期自動釋放座位）")) : null,
          order.status === "paid" ? h("p", { class: "success" }, "付款完成，座位已售出給你。") : null,
          order.status === "expired" ? h("p", { class: "warn" }, "保留時間已過，座位已釋放。") : null,
          order.status === "cancelled" ? h("p", { class: "muted" }, "訂單已取消。") : null,
          waiting ? h("p", { class: "waiting" }, "⏳ 已送出付款，正在等待金流通知結果…") : null,
          lastPay?.status === "failed" && pending ? h("p", { class: "warn" }, "上一次付款失敗，可在保留時間內再試一次。") : null,
          pending && !waiting ? h("div", { class: "row" },
            h("button", { class: "primary", onclick: pay("success") }, "模擬付款成功"),
            h("button", { onclick: pay("failure") }, "模擬付款失敗")) : null,
          order.pay_url ? h("p", { class: "small" }, h("a", { href: order.pay_url, target: "_blank",
            rel: "noopener" }, "開啟模擬金流頁面")) : null,
          pending ? h("button", { class: "link danger", onclick: async () => {
            if (!confirm("取消這筆訂單？座位會立即釋放。")) return;
            try { await post(`/api/v1/orders/${orderId}/cancel`); await refresh(); }
            catch (e) { clear(msg, errorBox(e)); }
          } }, "取消訂單") : null,
          msg,
          order.payments.length ? h("details", {}, h("summary", {}, `付款紀錄（${order.payments.length}）`),
            h("ul", { class: "small" }, order.payments.map((p) => h("li", {},
              `${fmtTime(p.created_at)} ${p.payment_id.slice(0, 12)}… ${statusText(p.status)}`
              + (p.needs_refund ? "（需退款）" : ""))))) : null)));
    if (waiting && !polling) poll();
  }

  // The result arrives by the provider's callback; poll until it is in.
  function poll() {
    if (polling) return;
    let left = 60;
    polling = setInterval(async () => {
      left -= 1;
      try {
        const before = order.payments[order.payments.length - 1]?.status;
        await refresh();
        const now = order.payments[order.payments.length - 1]?.status;
        if (order.status !== "pending_payment" || now !== "pending" || left <= 0) {
          clearInterval(polling);
          polling = 0;
          if (order.status === "paid") toast("付款成功！", "success");
          else if (now === "failed" && before === "pending") toast("付款失敗，可再試一次", "warn");
          draw();
        }
      } catch { /* keep trying */ }
    }, 1000);
  }

  clear(root, h("p", {}, h("a", { href: "#/orders" }, "← 我的訂單")), box);
  await refresh();
  return () => { clearInterval(timer); clearInterval(polling); };
}
