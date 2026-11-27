// Minimal live line chart on <canvas>. Points flagged `partial` (a replica has
// not reported that second yet, DESIGN.md Q6.3) are drawn dashed and faded,
// so an incomplete second never looks like a real drop.

export function niceMax(v) {
  if (!(v > 0)) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 2.5, 5, 10]) if (v <= m * p) return m * p;
  return 10 * p;
}

export class LineChart {
  /**
   * @param {HTMLCanvasElement} canvas
   * @param {{series:{key:string,label:string,color:string}[], format?:(v:number)=>string,
   *          fixedMax?:number}} opts
   */
  constructor(canvas, opts) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.opts = { format: (v) => String(Math.round(v)), ...opts };
    this.points = [];
  }

  setData(points) {
    this.points = points;
    this.draw();
  }

  draw() {
    const { canvas, ctx } = this;
    const w = canvas.parentElement.clientWidth || 400;
    const hgt = 170;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(w * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(hgt * dpr);
      canvas.style.width = `${w}px`;
      canvas.style.height = `${hgt}px`;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, hgt);
    const L = 46, R = 8, T = 22, B = 18;
    const pw = w - L - R, ph = hgt - T - B;
    const pts = this.points;
    const { series, format, fixedMax } = this.opts;
    let max = 0;
    for (const p of pts) for (const s of series) max = Math.max(max, p[s.key] ?? 0);
    max = fixedMax ?? niceMax(max);
    // grid
    ctx.strokeStyle = "#e5e7eb";
    ctx.fillStyle = "#64748b";
    ctx.font = "11px system-ui, sans-serif";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = T + ph - (ph * i) / 4;
      ctx.beginPath(); ctx.moveTo(L, y); ctx.lineTo(L + pw, y); ctx.stroke();
      ctx.fillText(format((max * i) / 4), 2, y + 4);
    }
    if (pts.length > 1) {
      ctx.fillText(new Date(pts[0].ts).toLocaleTimeString("zh-TW", { hour12: false }), L, hgt - 4);
      const last = new Date(pts[pts.length - 1].ts).toLocaleTimeString("zh-TW", { hour12: false });
      ctx.fillText(last, L + pw - ctx.measureText(last).width, hgt - 4);
    }
    const x = (i) => L + (pts.length < 2 ? pw : (pw * i) / (pts.length - 1));
    const y = (v) => T + ph - (ph * Math.min(v ?? 0, max)) / max;
    // legend with the newest complete value
    let lx = L;
    const done = [...pts].reverse().find((p) => !p.partial);
    for (const s of series) {
      const label = `${s.label} ${done && done[s.key] != null ? format(done[s.key]) : "—"}`;
      ctx.fillStyle = s.color;
      ctx.fillRect(lx, 6, 10, 10);
      ctx.fillStyle = "#334155";
      ctx.fillText(label, lx + 14, 15);
      lx += ctx.measureText(label).width + 26;
    }
    for (const s of series) {
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 2;
      for (let i = 1; i < pts.length; i++) {
        const a = pts[i - 1], b = pts[i];
        if (a[s.key] == null || b[s.key] == null) continue;
        const partial = a.partial || b.partial;
        ctx.globalAlpha = partial ? 0.35 : 1;
        ctx.setLineDash(partial ? [4, 4] : []);
        ctx.beginPath(); ctx.moveTo(x(i - 1), y(a[s.key])); ctx.lineTo(x(i), y(b[s.key])); ctx.stroke();
      }
      ctx.globalAlpha = 1;
      ctx.setLineDash([]);
    }
  }
}

/** Merge pushed points into a window, replacing seconds that were partial. */
export function mergePoints(current, incoming, windowSeconds = 60) {
  const byTs = new Map(current.map((p) => [p.ts, p]));
  for (const p of incoming) byTs.set(p.ts, p);
  return [...byTs.values()].sort((a, b) => (a.ts < b.ts ? -1 : 1)).slice(-windowSeconds);
}
