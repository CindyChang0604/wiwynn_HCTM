// node --test proxy/tests   (no browser, no dependencies)
import assert from "node:assert/strict";
import { test } from "node:test";
import { SeatStream, SeatView } from "../html/js/stream.js";

const snap = (seq, statuses) => ({ seq, zones: [], seats: statuses.map((s, i) => ({ id: i + 1, status: s,
  zone_code: "A", row_label: "1", seat_number: i + 1 })) });
const seats = (seq, ids, status) => ({ type: "seats", seq, seat_ids: ids, status, reason: "t" });

test("SeatView drops duplicates, detects gaps, applies in order", () => {
  const v = new SeatView(snap(5, ["available", "available"]));
  assert.equal(v.apply(seats(5, [1], "held")), "duplicate");
  assert.equal(v.apply(seats(7, [1], "held")), "gap");
  assert.equal(v.status.get(1), "available"); // nothing applied on a gap
  assert.equal(v.apply(seats(6, [1], "held")), "applied");
  assert.equal(v.status.get(1), "held");
  assert.equal(v.apply({ type: "heartbeat", seq: 6 }), "ignored");
  assert.equal(v.apply({ type: "heartbeat", seq: 9 }), "gap");
  assert.equal(v.apply({ type: "resync_required" }), "resync");
});

class FakeSocket {
  static all = [];
  constructor(url) { this.url = url; FakeSocket.all.push(this); queueMicrotask(() => this.onopen?.()); }
  send() {}
  emit(msg) { this.onmessage({ data: JSON.stringify(msg) }); }
  close(code = 1006) { this.onclose?.({ code }); }
}

function server() {
  const history = [seats(1, [1], "held"), seats(2, [2], "held"), seats(3, [1], "sold")];
  const calls = [];
  return {
    calls,
    async fetchJson(path) {
      calls.push(path);
      if (path.endsWith("/seats")) return snap(0, ["available", "available"]);
      const since = Number(new URL(path, "http://x").searchParams.get("since_seq"));
      if (since > 3) { const e = new Error("ahead"); e.status = 422; throw e; }
      return { changes: history.filter((c) => c.seq > since), has_more: false, last_seq: 3 };
    },
  };
}

const flush = () => new Promise((r) => setTimeout(r, 5));

test("a gap is filled over HTTP, then the message that revealed it is applied", async () => {
  FakeSocket.all = [];
  const srv = server();
  const s = new SeatStream({ eventId: 9, fetchJson: srv.fetchJson, makeSocket: (p) => new FakeSocket(p),
    sleep: () => new Promise(() => {}) });
  s.start();
  await flush();
  const ws = FakeSocket.all[0];
  assert.match(ws.url, /\/ws\/events\/9\?since_seq=0$/);
  ws.emit(seats(3, [1], "sold")); // 1 and 2 were missed
  await flush();
  assert.equal(s.view.seq, 3);
  assert.deepEqual([...s.view.status.values()], ["sold", "held"]);
  assert.ok(srv.calls.some((c) => c.includes("seat-changes?since_seq=0")));
  ws.emit(seats(3, [1], "sold")); // at-least-once duplicate
  await flush();
  assert.equal(s.stats.duplicate >= 1, true);
  s.stop();
});

test("resync_required reloads the snapshot; reconnect resumes from the current seq", async () => {
  FakeSocket.all = [];
  const srv = server();
  const s = new SeatStream({ eventId: 9, fetchJson: srv.fetchJson, makeSocket: (p) => new FakeSocket(p),
    sleep: () => Promise.resolve() });
  s.start();
  await flush();
  FakeSocket.all[0].emit(seats(1, [1], "held"));
  await flush();
  FakeSocket.all[0].close(1006); // network drop
  await flush();
  assert.match(FakeSocket.all[1].url, /since_seq=1$/);
  const before = s.stats.snapshots;
  FakeSocket.all[1].emit({ type: "resync_required", reason: "slow_consumer" });
  await flush();
  assert.equal(s.stats.snapshots, before + 1);
  s.stop();
});

test("4401 and 4404 stop the stream instead of reconnecting forever", async () => {
  FakeSocket.all = [];
  const states = [];
  const srv = server();
  const s = new SeatStream({ eventId: 9, fetchJson: srv.fetchJson, makeSocket: (p) => new FakeSocket(p),
    sleep: () => Promise.resolve(), onState: (st, code) => states.push([st, code]) });
  const done = s.start();
  await flush();
  FakeSocket.all[0].close(4401);
  assert.equal(await done, 4401);
  assert.equal(FakeSocket.all.length, 1);
  assert.deepEqual(states.at(-1), ["closed", 4401]);
});

test("import progress and other messages reach onMessage untouched", async () => {
  FakeSocket.all = [];
  const got = [];
  const srv = server();
  const s = new SeatStream({ eventId: 9, fetchJson: srv.fetchJson, makeSocket: (p) => new FakeSocket(p),
    sleep: () => new Promise(() => {}), onMessage: (m) => got.push(m.type) });
  s.start();
  await flush();
  FakeSocket.all[0].emit({ type: "hello", seq: 0 });
  FakeSocket.all[0].emit({ type: "import_progress", processed_rows: 5 });
  await flush();
  assert.deepEqual(got, ["hello", "import_progress"]);
  s.stop();
});
