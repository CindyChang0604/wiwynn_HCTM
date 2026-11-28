// Live monitoring for admins: one WebSocket (/ws/admin/monitor) carries the
// per-second system metrics (all replicas combined) and every alert event.

import { auth, post, wsUrl } from "../api.js";
import { LineChart, mergePoints } from "../charts.js";
import { badge, clear, errorMessage, fmtNum, fmtTime, h, toast } from "../ui.js";

const pct = (v) => `${(v * 100).toFixed(1)}%`;
const ms = (v) => `${Math.round(v)} ms`;

export function render(root) {
  let points = [];
  const alerts = new Map();
  const tiles = h("div", { class: "tiles" });
  const state = h("span", { class: "conn" }, "連線中…");
  const alertList = h("div", { class: "alerts" });
  const instances = h("tbody");

  const mk = (title, opts) => {
    const canvas = h("canvas");
    const chart = new LineChart(canvas, opts);
    return { el: h("section", { class: "card chart" }, h("h3", {}, title), h("div", {}, canvas)), chart };
  };
  const charts = {
    rps: mk("每秒請求數（RPS）", { series: [{ key: "rps", label: "RPS", color: "#2563eb" }] }),
    lat: mk("延遲（合併所有副本的直方圖）", { format: ms, series: [
      { key: "p50_ms", label: "p50", color: "#16a34a" },
      { key: "p95_ms", label: "p95", color: "#d97706" },
      { key: "p99_ms", label: "p99", color: "#dc2626" }] }),
    // 503 SERVICE_BUSY = load shed on purpose (too many users), drawn apart
    // from real 5xx faults so "overloaded" never looks like "broken".
    err: mk("錯誤率", { format: pct, series: [
      { key: "error_rate", label: "4xx+5xx", color: "#d97706" },
      { key: "fault_rate", label: "5xx 故障", color: "#dc2626" },
      { key: "busy_rate", label: "503 過載拒絕", color: "#7c3aed" }] }),
    conn: mk("即時連線數（WebSocket）", { series: [{ key: "ws_connections", label: "連線", color: "#7c3aed" }] }),
    biz: mk("業務：每秒下單與付款", { series: [
      { key: "orders", label: "下單成功", color: "#2563eb" },
      { key: "paid", label: "付款成功", color: "#16a34a" },
      { key: "payfail", label: "付款失敗", color: "#dc2626" },
      { key: "conflicts", label: "座位衝突", color: "#a3a8ae" }] }),
  };

  const busyOf = (c) => c["error:SERVICE_BUSY"] || 0;
  const rates = (requests, e5, c) => requests
    ? { fault: Math.max(e5 - busyOf(c), 0) / requests, busy: busyOf(c) / requests }
    : { fault: 0, busy: 0 };

  function derive(p) {
    const c = p.counters || {};
    const r = rates(p.requests, p.errors_5xx, c);
    return { ...p, fault_rate: r.fault, busy_rate: r.busy,
      orders: c.orders_created || 0,
      paid: (c.payment_paid || 0) + (c.reconcile_paid || 0),
      payfail: (c.payment_failed || 0) + (c.reconcile_failed || 0),
      conflicts: c["error:SEAT_UNAVAILABLE"] || 0 };
  }

  function onMetrics(m) {
    points = mergePoints(points, m.points.map(derive), 60);
    for (const { chart } of Object.values(charts)) chart.setData(points);
    const s = m.summary;
    const c = s.counters || {};
    const paid = (c.payment_paid || 0) + (c.reconcile_paid || 0);
    const failed = (c.payment_failed || 0) + (c.reconcile_failed || 0);
    clear(tiles,
      tile("RPS（10 秒平均）", fmtNum(s.rps)),
      tile("p99", s.p99_ms == null ? "—" : ms(s.p99_ms), `p50 ${s.p50_ms == null ? "—" : ms(s.p50_ms)}・p95 ${s.p95_ms == null ? "—" : ms(s.p95_ms)}`),
      tile("錯誤率", pct(s.error_rate), (() => {
        const busy = s.requests ? busyOf(c) / s.requests : 0;
        return `5xx 故障 ${pct(Math.max(s.error_5xx_rate - busy, 0))}・503 過載 ${pct(busy)}`;
      })()),
      tile("即時連線", fmtNum(s.ws_connections)),
      tile("下單成功（10 秒）", fmtNum(c.orders_created || 0)),
      tile("付款完成率（10 秒）", paid + failed ? pct(paid / (paid + failed)) : "—", `成功 ${paid}・失敗 ${failed}`),
      tile("待退款", fmtNum(m.pending_refunds ?? 0), "付款成功但保留已過期，需人工退款",
        m.pending_refunds ? "warn" : null));
    clear(instances, m.instances.map((i) => h("tr", {},
      h("td", { class: "mono" }, i.instance_id), h("td", {}, i.service),
      h("td", {}, i.reporting ? badge("回報中", "paid")
        : i.stopped ? badge("已正常停止", "ended")
          : badge(`${Math.round(i.silent_for_seconds)} 秒未回報`, "expired")),
      h("td", { class: Math.abs(i.clock_skew_seconds) > 5 ? "warn num" : "num" }, `${i.clock_skew_seconds} 秒`))));
  }

  function tile(label, value, sub, tone) {
    return h("div", { class: tone ? `tile ${tone}` : "tile" }, h("div", { class: "muted small" }, label),
      h("div", { class: "tile-value" }, value), sub ? h("div", { class: "muted small" }, sub) : null);
  }

  function drawAlerts() {
    const open = [...alerts.values()].filter((a) => !a.resolved_at)
      .sort((a, b) => (a.fired_at < b.fired_at ? 1 : -1));
    clear(alertList, open.length ? open.map((a) => h("div", { class: `alert ${a.severity}` },
      h("div", { class: "row between" }, h("strong", {}, a.rule), h("span", { class: "muted small" }, fmtTime(a.fired_at))),
      h("div", {}, a.message),
      h("div", { class: "row between small" },
        h("span", { class: "muted" }, `持續 ${a.occurrences} 次評估`),
        a.acked_at ? h("span", { class: "muted" }, `已確認 ${fmtTime(a.acked_at)}`)
          : h("button", { class: "small", onclick: () => ack(a.id) }, "確認處理中")))) :
      h("p", { class: "muted" }, "目前沒有進行中的告警 ✓"));
  }

  async function ack(id) {
    try { alerts.set(id, await post(`/api/v1/admin/alerts/${id}/ack`)); drawAlerts(); }
    catch (e) { toast(errorMessage(e), "error"); }
  }

  let ws = null;
  let stopped = false;
  let backoff = 500;
  function connect() {
    ws = new WebSocket(wsUrl(`/ws/admin/monitor?token=${encodeURIComponent(auth.token)}`));
    ws.onopen = () => { state.textContent = "即時"; state.className = "conn live"; backoff = 500; };
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === "metrics") onMetrics(msg);
      else if (msg.type === "alerts") { for (const a of msg.open) alerts.set(a.id, a); drawAlerts(); }
      else if (msg.type === "alert") {
        alerts.set(msg.alert.id, msg.alert);
        drawAlerts();
        if (msg.event === "fired") toast(`🔔 ${msg.alert.severity === "critical" ? "嚴重" : "警告"}：${msg.alert.message}`,
          msg.alert.severity === "critical" ? "error" : "warn", 10_000);
        else toast(`✓ 已解除：${msg.alert.rule}`, "success");
      }
    };
    ws.onclose = (ev) => {
      if (stopped) return;
      if (ev.code === 4401 || ev.code === 4403) {
        state.textContent = ev.code === 4403 ? "需要管理者權限" : "登入已失效";
        state.className = "conn closed";
        return;
      }
      state.textContent = "重新連線中…";
      state.className = "conn reconnecting";
      setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, 5000);
    };
  }

  const onResize = () => { for (const { chart } of Object.values(charts)) chart.draw(); };
  window.addEventListener("resize", onResize);

  clear(root,
    h("div", { class: "row between wrap" }, h("h1", {}, "即時監控"),
      h("div", { class: "row" }, state, h("span", { class: "muted small" }, "虛線＝尚未收齊所有副本的秒"))),
    tiles,
    h("div", { class: "layout-monitor" },
      h("div", { class: "charts" }, Object.values(charts).map((c) => c.el)),
      h("aside", {},
        h("section", { class: "card" }, h("h2", {}, "告警"), alertList),
        h("section", { class: "card" }, h("h2", {}, "程序"),
          h("div", { class: "table-wrap" }, h("table", { class: "table compact" }, h("thead", {}, h("tr", {},
            ["程序", "類型", "狀態", "時鐘偏差"].map((t) => h("th", {}, t)))), instances))))));
  drawAlerts();
  connect();
  return () => { stopped = true; ws?.close(1000); window.removeEventListener("resize", onResize); };
}
