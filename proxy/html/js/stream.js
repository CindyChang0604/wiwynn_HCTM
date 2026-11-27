// Live seat state for one event, kept exactly in step with the server's seq
// (DESIGN.md Q4.2). Same protocol as backend/app/realtime/watch.py:
//
// 1. GET /events/{id}/seats            -> snapshot + its seq
// 2. WS  /ws/events/{id}?since_seq=seq -> the server replays what we missed, then goes live
// 3. seats message: seq <= mine -> duplicate, drop; seq == mine+1 -> apply;
//    seq > mine+1 -> gap: GET /seat-changes?since_seq=mine, then apply
// 4. heartbeat with a seq above mine -> gap, same as 3
// 5. resync_required -> reload the snapshot
// 6. closed (not 4401/4404) -> reconnect with since_seq=mine, with back-off
//
// Dependencies are injected (fetchJson, makeSocket) so the logic runs in
// node --test without a browser.

export class SeatView {
  constructor(snapshot) {
    this.reset(snapshot);
  }

  reset(snapshot) {
    this.seq = snapshot.seq;
    this.status = new Map(snapshot.seats.map((s) => [s.id, s.status]));
  }

  /** Returns "applied" | "duplicate" | "gap" | "resync" | "ignored". */
  apply(msg) {
    if (msg.type === "seats") {
      if (msg.seq <= this.seq) return "duplicate";
      if (msg.seq > this.seq + 1) return "gap";
      for (const id of msg.seat_ids) this.status.set(id, msg.status);
      this.seq = msg.seq;
      return "applied";
    }
    if (msg.type === "heartbeat") return msg.seq > this.seq ? "gap" : "ignored";
    if (msg.type === "resync_required") return "resync";
    return "ignored";
  }
}

export const FATAL_CLOSE = new Set([4401, 4404]);

export class SeatStream {
  /**
   * @param {object} o
   * @param {number} o.eventId
   * @param {(path:string)=>Promise<any>} o.fetchJson  authenticated GET returning JSON
   * @param {(path:string)=>WebSocket} o.makeSocket    opens /ws/... (adds host and token)
   * @param {(info:object)=>void} [o.onChange]          seats changed: {ids, view, reason}
   * @param {(state:string, detail?:any)=>void} [o.onState] connecting|live|reconnecting|closed|error
   * @param {(msg:object)=>void} [o.onMessage]          every other message (import_progress, ...)
   * @param {(ms:number)=>Promise<void>} [o.sleep]
   */
  constructor(o) {
    Object.assign(this, { onChange() {}, onState() {}, onMessage() {},
      sleep: (ms) => new Promise((r) => setTimeout(r, ms)) }, o);
    this.view = null;
    this.stats = { applied: 0, duplicate: 0, gap_fills: 0, snapshots: 0, connects: 0 };
    this.stopped = false;
    this.ws = null;
    this.queue = Promise.resolve(); // messages are handled strictly one at a time
  }

  async loadSnapshot() {
    const snap = await this.fetchJson(`/api/v1/events/${this.eventId}/seats`);
    if (this.view) this.view.reset(snap); else this.view = new SeatView(snap);
    this.stats.snapshots += 1;
    this.snapshot = snap;
    this.onChange({ ids: null, view: this.view, reason: "snapshot", snapshot: snap });
    return snap;
  }

  async fillGap() {
    for (;;) {
      let page;
      try {
        page = await this.fetchJson(
          `/api/v1/events/${this.eventId}/seat-changes?since_seq=${this.view.seq}`);
      } catch (e) {
        if (e.status === 422) { await this.loadSnapshot(); return; } // our seq is unknown
        throw e;
      }
      for (const c of page.changes) this.applyOne(c);
      this.stats.gap_fills += 1;
      if (!page.has_more) return;
    }
  }

  applyOne(msg) {
    const outcome = this.view.apply(msg);
    if (outcome === "applied") {
      this.stats.applied += 1;
      this.onChange({ ids: msg.seat_ids, view: this.view, reason: msg.reason, status: msg.status });
    } else if (outcome === "duplicate") this.stats.duplicate += 1;
    return outcome;
  }

  async handle(msg) {
    if (!["seats", "heartbeat", "resync_required"].includes(msg.type)) {
      this.onMessage(msg);
      return "ignored";
    }
    let outcome = this.applyOne(msg);
    if (outcome === "gap") {
      await this.fillGap();
      if (msg.type === "seats") outcome = this.applyOne(msg);
    } else if (outcome === "resync") {
      await this.loadSnapshot();
    }
    return outcome;
  }

  async start() {
    this.stopped = false;
    if (!this.view) await this.loadSnapshot();
    let backoff = 500;
    while (!this.stopped) {
      this.onState(this.stats.connects ? "reconnecting" : "connecting");
      const before = this.stats.connects;
      const code = await this.connectOnce();
      if (this.stopped) break;
      if (FATAL_CLOSE.has(code)) { this.onState("closed", code); return code; }
      // A connection that went live resets the back-off; repeated failures double it.
      backoff = this.stats.connects > before ? 500 : Math.min(backoff * 2, 5000);
      await this.sleep(backoff);
    }
    this.onState("closed");
    return null;
  }

  connectOnce() {
    return new Promise((resolve) => {
      let ws;
      try {
        ws = this.makeSocket(`/ws/events/${this.eventId}?since_seq=${this.view.seq}`);
      } catch {
        resolve(null);
        return;
      }
      this.ws = ws;
      ws.onopen = () => { this.stats.connects += 1; this.onState("live"); };
      ws.onmessage = (ev) => {
        let msg;
        try { msg = JSON.parse(ev.data); } catch { return; }
        this.queue = this.queue.then(() => this.handle(msg)).catch(() => {});
      };
      ws.onerror = () => {};
      ws.onclose = (ev) => { this.ws = null; resolve(ev.code); };
    });
  }

  stop() {
    this.stopped = true;
    if (this.ws) try { this.ws.close(1000); } catch {}
  }
}
