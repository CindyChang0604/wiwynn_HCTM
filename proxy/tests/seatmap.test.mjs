import assert from "node:assert/strict";
import { test } from "node:test";
import { hitTest, layout } from "../html/js/seatmap.js";
import { mergePoints, niceMax } from "../html/js/charts.js";

function seatsFor(zones, rows, perRow) {
  const out = [];
  let id = 1;
  for (const z of zones) for (let r = 1; r <= rows; r++) for (let n = perRow; n >= 1; n--) {
    out.push({ id: id++, zone_code: z, row_label: String(r), seat_number: n, status: "available" });
  }
  return out;
}

test("10,000 seats lay out in zone, natural row and seat-number order", () => {
  const seats = seatsFor(["A", "B"], 50, 100);
  const lay = layout(seats, ["B", "A"], 1000);
  assert.equal(lay.pos.size, 10_000);
  assert.deepEqual(lay.zones.map((z) => z.code), ["B", "A"]); // the event's zone order
  const a = lay.zones[1];
  assert.equal(a.rows[1], "2"); // "10" does not sort before "2"
  assert.equal(a.rows[9], "10");
  const first = seats.find((s) => s.zone_code === "A" && s.row_label === "1" && s.seat_number === 1);
  assert.equal(a.grid[0][0], first.id); // seat 1 is leftmost although listed last
  assert.ok(lay.cell >= 5 && lay.cell * 100 <= 1000);
});

test("hit testing finds the seat under the pointer and nothing in the gaps", () => {
  const seats = seatsFor(["A"], 3, 4);
  const lay = layout(seats, ["A"], 400);
  for (const [id, p] of lay.pos) {
    assert.equal(hitTest(lay, p.x + lay.cell / 2, p.y + lay.cell / 2), id);
  }
  assert.equal(hitTest(lay, 1, 1), null); // the zone label area
  assert.equal(hitTest(lay, 399, lay.zones[0].top + 1), null); // right of a short row
});

test("zones are centred under the stage, and the stage is not a seat", () => {
  const seats = [...seatsFor(["A"], 2, 4), ...seatsFor(["B"], 2, 10)].map((s, i) => ({ ...s, id: i + 1 }));
  const lay = layout(seats, ["A", "B"], 600);
  const [a, b] = lay.zones;
  const mid = (z) => z.left + (z.cols * lay.cell) / 2;
  assert.ok(Math.abs(mid(a) - mid(b)) <= 1); // narrow and wide zones share a centre line
  assert.ok(a.left > b.left);
  assert.ok(a.top > lay.stage); // seats start below the stage
  assert.equal(hitTest(lay, 300, lay.pad + 10), null); // a click on the stage picks nothing
  assert.equal(hitTest(lay, a.left - 1, a.top + 1), null); // left of a centred zone
});

test("chart scales and live merging", () => {
  assert.equal(niceMax(0), 1);
  assert.equal(niceMax(37), 50);
  assert.equal(niceMax(1200), 2000);
  const cur = [{ ts: "t1", rps: 1 }, { ts: "t2", rps: 2, partial: true }];
  const merged = mergePoints(cur, [{ ts: "t2", rps: 5 }, { ts: "t3", rps: 3, partial: true }], 60);
  assert.deepEqual(merged.map((p) => [p.ts, p.rps, !!p.partial]),
    [["t1", 1, false], ["t2", 5, false], ["t3", 3, true]]); // the partial second was replaced
  const capped = mergePoints([], Array.from({ length: 70 }, (_, i) => ({ ts: `t${String(i).padStart(3, "0")}` })), 60);
  assert.equal(capped.length, 60);
});
