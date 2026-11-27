// Seat map on a <canvas>: 10,000 seats would be 10,000 DOM nodes; on a canvas
// they are one element, a live change repaints only the seats it names, and
// a click is resolved by arithmetic instead of per-seat event listeners.

export const COLORS = {
  available: "#3fa66b",
  held: "#e8a33d",
  sold: "#a3a8ae",
  mine: "#7c3aed", // held by one of my own unpaid orders
  selected: "#2563eb", // picked in this page, not ordered yet
};

const natural = new Intl.Collator("zh-Hant", { numeric: true }).compare;

/**
 * Pure layout: zones stacked vertically, rows top to bottom, seats left to
 * right in seat-number order. Returns cell size, canvas height and, per zone,
 * a grid of seat ids (null where a row is shorter).
 */
export function layout(seats, zoneOrder, width, { pad = 12, label = 24, maxCell = 22,
  minCell = 5 } = {}) {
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
  const cell = Math.max(minCell, Math.min(maxCell, Math.floor((width - pad * 2) / maxCols)));
  const zones = [];
  let y = pad;
  for (const code of codes) {
    const rows = [...byZone.get(code).entries()].sort((a, b) => natural(a[0], b[0]));
    const grid = rows.map(([, list]) =>
      list.sort((a, b) => a.seat_number - b.seat_number).map((s) => s.id));
    const top = y + label;
    zones.push({ code, labelY: y + label - 7, top, rows: rows.map(([r]) => r), grid,
      cols: Math.max(...grid.map((g) => g.length)) });
    y = top + grid.length * cell + pad;
  }
  const pos = new Map();
  for (const z of zones) {
    z.grid.forEach((row, ri) => row.forEach((id, ci) => {
      pos.set(id, { x: pad + ci * cell, y: z.top + ri * cell, zone: z.code, row: z.rows[ri] });
    }));
  }
  return { cell, pad, height: Math.max(y, 60), zones, pos };
}

/** Seat id under canvas coordinates (CSS pixels), or null. */
export function hitTest(lay, x, y) {
  for (const z of lay.zones) {
    const ri = Math.floor((y - z.top) / lay.cell);
    if (ri < 0 || ri >= z.grid.length) continue;
    const ci = Math.floor((x - lay.pad) / lay.cell);
    if (ci < 0) return null;
    return z.grid[ri][ci] ?? null;
  }
  return null;
}

export class SeatCanvas {
  constructor(canvas, { colorOf, zoneLabel }) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.colorOf = colorOf; // (seatId) -> color key
    this.zoneLabel = zoneLabel || ((code) => code);
    this.lay = null;
    this.pending = new Set();
    this.frame = 0;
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
    this.drawAll();
  }

  drawAll() {
    const { ctx, lay } = this;
    ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    ctx.fillStyle = "#334155";
    ctx.font = "600 13px system-ui, sans-serif";
    for (const z of lay.zones) ctx.fillText(this.zoneLabel(z.code), lay.pad, z.labelY);
    for (const id of lay.pos.keys()) this.drawSeat(id);
  }

  drawSeat(id) {
    const p = this.lay?.pos.get(id);
    if (!p) return;
    const c = this.lay.cell;
    const gap = c >= 8 ? 1.5 : 0.5;
    this.ctx.clearRect(p.x, p.y, c, c);
    this.ctx.fillStyle = COLORS[this.colorOf(id)] || COLORS.sold;
    this.ctx.fillRect(p.x + gap / 2, p.y + gap / 2, c - gap, c - gap);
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

  seatAt(ev) {
    const r = this.canvas.getBoundingClientRect();
    return this.lay ? hitTest(this.lay, ev.clientX - r.left, ev.clientY - r.top) : null;
  }
}
