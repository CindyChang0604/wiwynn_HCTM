// Seat map on a <canvas>: 10,000 seats would be 10,000 DOM nodes; on a canvas
// they are one element, a live change repaints only the seats it names, and
// a click is resolved by arithmetic instead of per-seat event listeners.

// Fills, kept for callers that want a seat's main colour. The legend in the
// page draws the same looks with CSS (.swatch.*).
export const COLORS = {
  available: "#FFFFFF",
  held: "#8A9099",
  sold: "#C9CCD1",
  mine: "#F4C531", // held by one of my own unpaid orders
  selected: "#2347D6", // picked in this page, not ordered yet
};
const INK = "#15171C";
const FONT = '"Noto Sans TC", "PingFang TC", system-ui, sans-serif';

const natural = new Intl.Collator("zh-Hant", { numeric: true }).compare;

/**
 * Pure layout: a stage across the top, then zones stacked vertically and
 * centred, rows top to bottom, seats left to right in seat-number order.
 * Returns cell size, canvas height and, per zone, a grid of seat ids (null
 * where a row is shorter) and the zone's left edge.
 */
export function layout(seats, zoneOrder, width, { pad = 12, label = 30, maxCell = 22,
  minCell = 5, stage = 64, rowLabel = 22 } = {}) {
  const byZone = new Map();
  for (const s of seats) {
    if (!byZone.has(s.zone_code)) byZone.set(s.zone_code, new Map());
    const rows = byZone.get(s.zone_code);
    if (!rows.has(s.row_label)) rows.set(s.row_label, []);
    rows.get(s.row_label).push(s);
  }
  const codes = [...new Set([...zoneOrder, ...byZone.keys()])].filter((z) => byZone.has(z));
  let maxCols = 1;
  for (const rows of byZone.values()) for (const r of rows.values()) maxCols = Math.max(maxCols, r.length);
  const usable = width - pad * 2 - rowLabel;
  const cell = Math.max(minCell, Math.min(maxCell, Math.floor(usable / maxCols)));
  const zones = [];
  let y = pad + stage;
  for (const code of codes) {
    const rows = [...byZone.get(code).entries()].sort((a, b) => natural(a[0], b[0]));
    const grid = rows.map(([, list]) =>
      list.sort((a, b) => a.seat_number - b.seat_number).map((s) => s.id));
    const cols = Math.max(...grid.map((g) => g.length));
    const left = pad + rowLabel + Math.max(0, Math.floor((usable - cols * cell) / 2));
    const top = y + label;
    zones.push({ code, labelY: y + label - 9, top, left, rows: rows.map(([r]) => r), grid, cols });
    y = top + grid.length * cell + pad * 2;
  }
  const pos = new Map();
  for (const z of zones) {
    z.grid.forEach((row, ri) => row.forEach((id, ci) => {
      pos.set(id, { x: z.left + ci * cell, y: z.top + ri * cell, zone: z.code, row: z.rows[ri] });
    }));
  }
  return { cell, pad, stage, width, height: Math.max(y, zones.length ? 60 : pad + stage + 40), zones, pos };
}

/** Seat id under canvas coordinates (CSS pixels), or null. */
export function hitTest(lay, x, y) {
  for (const z of lay.zones) {
    const ri = Math.floor((y - z.top) / lay.cell);
    if (ri < 0 || ri >= z.grid.length) continue;
    const ci = Math.floor((x - z.left) / lay.cell);
    if (ci < 0) return null;
    return z.grid[ri][ci] ?? null;
  }
  return null;
}

const reducedMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

export class SeatCanvas {
  constructor(canvas, { colorOf, zoneLabel }) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.colorOf = colorOf; // (seatId) -> state key
    this.zoneLabel = zoneLabel || ((code) => code);
    this.lay = null;
    this.pending = new Set();
    this.flashing = new Set();
    this.frame = 0;
    this.hatch = null;
  }

  setSeats(seats, zoneOrder) {
    this.seats = seats;
    this.zoneOrder = zoneOrder;
    this.resize();
  }

  resize() {
    if (!this.seats) return;
    const width = this.canvas.parentElement.clientWidth || 800;
    this.lay = layout(this.seats, this.zoneOrder, width);
    const dpr = window.devicePixelRatio || 1;
    this.canvas.style.width = `${width}px`;
    this.canvas.style.height = `${this.lay.height}px`;
    this.canvas.width = Math.round(width * dpr);
    this.canvas.height = Math.round(this.lay.height * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.hatch = this.makeHatch(dpr);
    this.drawAll();
  }

  // Diagonal stripes for "held by someone else", so it reads without colour.
  makeHatch(dpr) {
    const tile = document.createElement("canvas");
    const n = Math.max(4, Math.round(4 * dpr));
    tile.width = tile.height = n;
    const t = tile.getContext("2d");
    t.fillStyle = "#FFFFFF";
    t.fillRect(0, 0, n, n);
    t.strokeStyle = COLORS.held;
    t.lineWidth = Math.max(1, dpr);
    t.beginPath();
    t.moveTo(0, n); t.lineTo(n, 0);
    t.moveTo(-n / 2, n / 2); t.lineTo(n / 2, -n / 2);
    t.moveTo(n / 2, n * 1.5); t.lineTo(n * 1.5, n / 2);
    t.stroke();
    const p = this.ctx.createPattern(tile, "repeat");
    p?.setTransform?.(new DOMMatrix([1 / dpr, 0, 0, 1 / dpr, 0, 0]));
    return p;
  }

  drawAll() {
    const { ctx, lay } = this;
    ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    this.drawStage();
    ctx.fillStyle = INK;
    ctx.textBaseline = "alphabetic";
    for (const z of lay.zones) {
      ctx.font = `500 14px ${FONT}`;
      ctx.textAlign = "center";
      ctx.fillText(this.zoneLabel(z.code), lay.width / 2, z.labelY);
      if (lay.cell >= 12) {
        ctx.font = `500 11px ${FONT}`;
        ctx.textAlign = "right";
        ctx.fillStyle = "#5A5F69";
        z.rows.forEach((r, ri) => ctx.fillText(r, z.left - 6, z.top + ri * lay.cell + lay.cell * 0.72));
        ctx.fillStyle = INK;
      }
    }
    if (!lay.zones.length) {
      ctx.font = `400 14px ${FONT}`;
      ctx.textAlign = "center";
      ctx.fillStyle = "#5A5F69";
      ctx.fillText("這個活動還沒有座位", lay.width / 2, lay.pad + lay.stage + 16);
    }
    ctx.textAlign = "start";
    for (const id of lay.pos.keys()) this.drawSeat(id);
  }

  drawStage() {
    const { ctx, lay } = this;
    const w = Math.min(lay.width * 0.62, 640), h = 36, x = (lay.width - w) / 2, y = lay.pad;
    ctx.fillStyle = INK;
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(x + w, y);
    ctx.lineTo(x + w, y + h * 0.35);
    ctx.quadraticCurveTo(x + w / 2, y + h * 1.65, x, y + h * 0.35);
    ctx.closePath();
    ctx.fill();
    ctx.fillStyle = "#FFFFFF";
    ctx.font = `700 14px ${FONT}`;
    ctx.textAlign = "center";
    ctx.fillText("舞　台", lay.width / 2, y + 22);
    ctx.textAlign = "start";
  }

  drawSeat(id) {
    const p = this.lay?.pos.get(id);
    if (!p) return;
    const { ctx } = this;
    const c = this.lay.cell;
    const state = this.colorOf(id) || "sold";
    ctx.clearRect(p.x, p.y, c, c);
    const cx = p.x + c / 2, cy = p.y + c / 2;
    const r = Math.max(1.5, c / 2 - (c >= 10 ? c * 0.12 : 0.5));
    const big = c >= 6; // room for a ring that matches the legend
    const line = big ? Math.max(c >= 9 ? 1.5 : 1, c / 11) : 0;
    ctx.beginPath();
    ctx.arc(cx, cy, r - line / 2, 0, Math.PI * 2);
    if (state === "available") {
      // a hollow ring when there is room for one, a solid dot when there is not
      if (big) { ctx.fillStyle = "#FFFFFF"; ctx.fill(); ctx.lineWidth = line; ctx.strokeStyle = INK; ctx.stroke(); }
      else { ctx.fillStyle = INK; ctx.fill(); }
    } else if (state === "held") {
      ctx.fillStyle = big && this.hatch ? this.hatch : COLORS.held;
      ctx.fill();
      if (big) { ctx.lineWidth = line; ctx.strokeStyle = COLORS.held; ctx.stroke(); }
    } else if (state === "mine") {
      ctx.fillStyle = COLORS.mine; ctx.fill();
      if (big) { ctx.lineWidth = line; ctx.strokeStyle = INK; ctx.stroke(); }
    } else if (state === "selected") {
      ctx.fillStyle = COLORS.selected; ctx.fill();
    } else {
      ctx.fillStyle = COLORS.sold; ctx.fill();
    }
    if (this.flashing.has(id)) {
      ctx.beginPath();
      ctx.arc(cx, cy, c / 2 - 0.75, 0, Math.PI * 2);
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = "#B42318";
      ctx.stroke();
    }
  }

  /** Repaint some seats on the next animation frame (bursts are coalesced). */
  update(ids) {
    for (const id of ids) this.pending.add(id);
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      for (const id of this.pending) this.drawSeat(id);
      this.pending.clear();
    });
  }

  /** Ring seats that were just taken from this viewer's selection, briefly. */
  flash(ids) {
    if (!ids.length || reducedMotion()) return this.update(ids);
    for (const id of ids) this.flashing.add(id);
    this.update(ids);
    setTimeout(() => {
      for (const id of ids) this.flashing.delete(id);
      this.update(ids);
    }, 1200);
  }

  seatAt(ev) {
    const r = this.canvas.getBoundingClientRect();
    return this.lay ? hitTest(this.lay, ev.clientX - r.left, ev.clientY - r.top) : null;
  }
}
