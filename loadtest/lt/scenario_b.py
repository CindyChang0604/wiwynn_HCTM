"""Scenario B (LT-02, DQ-4.4): 2,000 live connections watch one event while
a group of buyers keeps changing its seats.

    python -m lt.scenario_b --fixture work/fixture_b.json --watchers 2000 --writers 20

Timeline:
1. Ramp: the watchers connect over ``--ramp`` seconds (default 10).
2. Measure: for ``--duration`` seconds (default 60) the writers place orders
   and then cancel (80 %) or pay (20 %), so seats keep changing state.
3. Drain: writers stop; watchers keep listening ``--drain`` seconds (longer
   than a heartbeat) so the last changes and a heartbeat reach everyone.

Each watcher behaves like the seat-map page (app/realtime/watch.py):
* ``seats``: applied in seq order; a lower or equal seq is a duplicate and is
  dropped; a jump means a gap, filled over HTTP from ``/seat-changes``.
* ``heartbeat`` with a seq above ours also reveals a gap.
* ``resync_required``: reload the seat map (``GET /seats``) and continue
  from its seq.
* An unexpected disconnect: reconnect with ``since_seq`` (the server replays
  what was missed).

Measured:
* connection success rate and time to ``hello``;
* push latency = arrival time - ``changed_at_ms`` (when the change was
  written, a few ms before its commit; database clock; the database and the
  load generator share one machine clock under Docker);
* gaps (seqs skipped in the live stream, later filled over HTTP), resyncs,
  reconnects; and the final check: every watcher ends at the event's last
  seq, i.e. no change is lost for good ("missed").
"""

import argparse
import asyncio
import json
import multiprocessing as mp
import random
import sys
import time
import uuid
from collections import Counter

import aiohttp

from lt.common import Hist, Recorder, base_url, latency_table, load_fixture, pct, write_json
from lt.scenario_a import Session

HELLO_TIMEOUT = 15


class Watcher:
    def __init__(self, http, base, event_id, token, stats, lat, connect_lat):
        self.http, self.base, self.event_id, self.token = http, base, event_id, token
        self.stats, self.lat, self.connect_lat = stats, lat, connect_lat
        self.last: int | None = None
        self.replay_upto = -1  # seqs <= this arrived as replay after a reconnect
        self.connected = False

    @property
    def _auth(self):
        return {"Authorization": f"Bearer {self.token}"}

    def apply(self, seq: int) -> None:
        self.last = seq
        self.stats["applied"] += 1

    async def fill(self, upto: int) -> None:
        """Fetch the missed changes after self.last (HTTP gap fill)."""
        while self.last is not None and self.last < upto:
            try:
                async with self.http.get(
                    f"{self.base}/api/v1/events/{self.event_id}/seat-changes",
                    params={"since_seq": self.last}, headers=self._auth,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:  # fmt: skip
                    if r.status == 422:  # too far behind
                        await self.resync()
                        return
                    r.raise_for_status()
                    page = await r.json()
            except (aiohttp.ClientError, TimeoutError):
                self.stats["gap_fill_errors"] += 1
                return
            for ch in page["changes"]:
                if ch["seq"] > self.last and ch["seq"] <= upto:
                    self.apply(ch["seq"])
                    self.stats["filled"] += 1
            if not page["has_more"]:
                return

    async def resync(self) -> None:
        self.stats["resyncs"] += 1
        try:
            async with self.http.get(
                f"{self.base}/api/v1/events/{self.event_id}/seats", headers=self._auth,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as r:  # fmt: skip
                snap = await r.json()
            self.last = snap["seq"]
        except (aiohttp.ClientError, TimeoutError, KeyError, ValueError):
            self.stats["resync_errors"] += 1

    async def on_message(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "seats":
            seq = msg["seq"]
            self.stats["seat_msgs"] += 1
            if self.last is not None and seq <= self.last:
                self.stats["duplicates"] += 1
                return
            if seq > self.replay_upto and "changed_at_ms" in msg:
                self.lat.add(time.time() * 1000 - msg["changed_at_ms"])
            if self.last is not None and seq > self.last + 1:
                self.stats["gaps"] += 1
                self.stats["gap_seqs"] += seq - self.last - 1
                await self.fill(seq - 1)
            self.apply(seq)
        elif kind == "heartbeat":
            self.stats["heartbeats"] += 1
            if self.last is not None and msg["seq"] > self.last:
                self.stats["gaps_by_heartbeat"] += 1
                self.stats["gap_seqs"] += msg["seq"] - self.last
                await self.fill(msg["seq"])
        elif kind == "resync_required":
            await self.resync()
        elif kind == "hello":
            pass

    async def run(self, stop: asyncio.Event) -> None:
        ws_base = self.base.replace("http://", "ws://").replace("https://", "wss://")
        first = True
        while not stop.is_set():
            params = {"token": self.token}
            if self.last is not None:
                params["since_seq"] = str(self.last)
            t0 = time.perf_counter()
            try:
                async with self.http.ws_connect(
                    f"{ws_base}/ws/events/{self.event_id}", params=params,
                    timeout=aiohttp.ClientWSTimeout(ws_close=5), max_msg_size=0,
                ) as ws:  # fmt: skip
                    hello = await asyncio.wait_for(ws.receive_json(), HELLO_TIMEOUT)
                    if hello.get("type") != "hello":
                        raise ConnectionError(f"expected hello, got {hello.get('type')}")
                    self.connect_lat.add((time.perf_counter() - t0) * 1000)
                    if first:
                        self.stats["connected"] += 1
                        self.connected = True
                        first = False
                    if self.last is None:
                        self.last = hello["seq"]
                    self.replay_upto = hello["seq"]
                    stopper = asyncio.ensure_future(stop.wait())
                    while True:
                        recv = asyncio.ensure_future(ws.receive())
                        done, _ = await asyncio.wait(
                            {recv, stopper}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if stopper in done:
                            recv.cancel()
                            return
                        m = recv.result()
                        if m.type == aiohttp.WSMsgType.TEXT:
                            await self.on_message(json.loads(m.data))
                        elif m.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                        aiohttp.WSMsgType.ERROR):  # fmt: skip
                            self.stats[f"closed_{ws.close_code}"] += 1
                            if ws.close_code in (4401, 4404):
                                return
                            break
            except (aiohttp.ClientError, TimeoutError, ConnectionError, ValueError) as exc:
                self.stats[f"connect_error_{type(exc).__name__}"] += 1
                if first:
                    self.stats["connect_failed"] += 1
                    return
            if stop.is_set():
                return
            self.stats["reconnects"] += 1
            await asyncio.sleep(random.uniform(0.5, 2.0))


async def _watchers_main(fx, tokens, t_start, ramp, stop_at) -> dict:
    stats, lat, connect_lat = Counter(), Hist(), Hist()
    stop = asyncio.Event()
    connector = aiohttp.TCPConnector(limit=0)
    async with aiohttp.ClientSession(connector=connector) as http:
        base = base_url()
        watchers = [Watcher(http, base, fx["event_id"], t, stats, lat, connect_lat)
                    for t in tokens]  # fmt: skip

        async def start(w, delay):
            await asyncio.sleep(max(0.0, t_start + delay - time.time()))
            await w.run(stop)

        tasks = [asyncio.create_task(start(w, ramp * i / max(1, len(watchers))))
                 for i, w in enumerate(watchers)]  # fmt: skip
        await asyncio.sleep(max(0.0, stop_at - time.time()))
        open_at_end = sum(1 for w in watchers if w.connected)
        # Final seq of the event, then how far each watcher is from it.
        final = None
        try:
            async with http.get(
                f"{base}/api/v1/events/{fx['event_id']}/seat-changes",
                params={"since_seq": 0, "limit": 1},
                headers={"Authorization": f"Bearer {tokens[0]}"},
            ) as r:  # fmt: skip
                final = (await r.json())["last_seq"]
        except (aiohttp.ClientError, KeyError, ValueError):
            pass
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    behind = [final - w.last for w in watchers if w.connected and w.last is not None] \
        if final is not None else []  # fmt: skip
    return {"stats": stats, "lat": lat, "connect_lat": connect_lat, "final_seq": final,
            "behind": behind, "attempted": len(tokens), "open_at_end": open_at_end}  # fmt: skip


async def _writers_main(fx, tokens, t_begin, duration, think) -> Recorder:
    rec = Recorder(start=t_begin)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as http:
        s = Session(http, rec, base_url())
        await asyncio.sleep(max(0.0, t_begin - time.time()))
        deadline = t_begin + duration
        zones = list(fx["zones"])

        async def writer(token, rnd):
            owned = 0
            ev = fx["event_id"]
            await asyncio.sleep(rnd.uniform(0, think))
            while time.time() < deadline:
                qty = rnd.choice([1, 2])
                status, data = await s.call(
                    "order", "POST", f"/api/v1/events/{ev}/orders", token,
                    body={"zone_code": rnd.choice(zones), "quantity": qty},
                    headers={"Idempotency-Key": str(uuid.uuid4())},
                )  # fmt: skip
                await asyncio.sleep(rnd.uniform(0.5, 1.5) * think)
                if status == 201 and data:
                    if owned + data["quantity"] <= 2 and rnd.random() < 0.2:
                        st, _ = await s.call("pay", "POST", f"/api/v1/orders/{data['id']}/payments",
                                             token, body={"outcome": "success"})  # fmt: skip
                        owned += data["quantity"] if st == 200 else 0
                        rec.business["paid"] += st == 200
                    else:
                        await s.call("cancel", "POST", f"/api/v1/orders/{data['id']}/cancel", token)
                        rec.business["cancelled"] += 1
                await asyncio.sleep(rnd.uniform(0.5, 1.5) * think)

        rnd = random.Random(7)
        await asyncio.gather(*(writer(t, random.Random(rnd.random())) for t in tokens))
    return rec


def _run(fn, args):
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    return asyncio.run(fn(*args))


def _run_watchers(args):
    return _run(_watchers_main, args)


def _run_writers(args):
    return _run(_writers_main, args)


def report(parts: list[dict], wrec: Recorder, args, fx, t_measure: float) -> tuple[list[str], dict]:
    stats, lat, clat = Counter(), Hist(), Hist()
    behind, attempted, open_end, final = [], 0, 0, None
    for p in parts:
        stats.update(p["stats"])
        lat.merge(p["lat"])
        clat.merge(p["connect_lat"])
        behind += p["behind"]
        attempted += p["attempted"]
        open_end += p["open_at_end"]
        final = p["final_seq"] if p["final_seq"] is not None else final
    connected = stats["connected"]
    missed_watchers = sum(1 for b in behind if b > 0)
    missed_total = sum(b for b in behind if b > 0)
    events = (final or 0) - fx.get("start_seq", 0)
    ls, cs = lat.summary(), clat.summary()
    w_total = wrec.hist["_all"].n if "_all" in wrec.hist else 0
    w_err = sum(c for (_, st, code), c in wrec.statuses.items()
                if not st.startswith("2") and not (st == "409"))  # fmt: skip
    lines = [
        f"## 情境 B 結果（{attempted:,} 條連線、寫入 {args.duration:.0f} 秒、{args.writers} 個寫入者）",
        "",
        "| 指標 | 數值 |",
        "| --- | ---: |",
        f"| 連線成功率 | **{connected:,} / {attempted:,}（{pct(connected, attempted)}）** |",
        f"| 建立連線到收到 hello：p50 / p95 / p99 | {cs['p50_ms']} / {cs['p95_ms']} / {cs['p99_ms']} ms |",
        f"| 期間產生的座位事件 | {events:,}（平均每秒 {events / args.duration:,.1f} 個） |",
        f"| 伺服器推出的座位訊息（事件 × 連線） | {stats['seat_msgs']:,} |",
        f"| **推播延遲 p50 / p95 / p99**（寫入 → 收到） | **{ls['p50_ms']} / {ls['p95_ms']} / {ls['p99_ms']} ms**（最大 {ls['max_ms']} ms，{ls['count']:,} 筆） |",
        f"| 即時串流中的缺號（之後以 HTTP 補回） | {stats['gaps'] + stats['gaps_by_heartbeat']:,} 次、{stats['gap_seqs']:,} 個 seq；補回 {stats['filled']:,} 個 |",
        f"| 重同步（resync_required → 重新載入座位圖） | {stats['resyncs']:,} 次 |",
        f"| 非預期斷線後重連 | {stats['reconnects']:,} 次 |",
        f"| 重複訊息（已丟棄） | {stats['duplicates']:,} |",
        f"| **結束時仍漏事件的連線**（最後 seq 未達 {final}） | **{missed_watchers:,} 條，共 {missed_total:,} 個 seq** |",
        f"| 寫入請求（下單／付款／取消） | {w_total:,}，非 2xx／409 的錯誤 {w_err:,} |",
        "",
        "寫入端延遲：",
        "",
        *latency_table(wrec.hist, ["order", "pay", "cancel", "_all"]),
        "",
        "連線端原始計數：" + ", ".join(f"{k}={v:,}" for k, v in sorted(stats.items())),
    ]
    summary = {
        "scenario": "B", "watchers": attempted, "connected": connected,
        "connect_success_rate": round(connected / attempted, 5) if attempted else None,
        "open_at_end": open_end, "writers": args.writers, "duration_s": args.duration,
        "event_id": fx["event_id"], "final_seq": final, "events": events,
        "push_latency": ls, "connect_latency": cs, "missed_watchers": missed_watchers,
        "missed_seqs": missed_total, "stats": dict(stats),
        "writer_latency": {k: h.summary() for k, h in wrec.hist.items()},
        "writer_statuses": {f"{a} {s} {c}".strip(): n for (a, s, c), n in wrec.statuses.items()},
        "writer_timeline": wrec.timeline_rows(),
    }  # fmt: skip
    return lines, summary


def main() -> None:
    p = argparse.ArgumentParser(description="Load-test scenario B (LT-02).")
    p.add_argument("--fixture", required=True)
    p.add_argument("--watchers", type=int, default=2000)
    p.add_argument("--writers", type=int, default=20)
    p.add_argument("--writer-think", type=float, default=0.5, help="mean pause between steps, s")
    p.add_argument("--duration", type=float, default=60)
    p.add_argument("--ramp", type=float, default=10)
    p.add_argument("--drain", type=float, default=8)
    p.add_argument("--procs", type=int, default=4, help="watcher processes")
    p.add_argument("--out", default="")
    args = p.parse_args()

    fx = load_fixture(args.fixture)
    if len(fx["tokens"]) < args.watchers + args.writers:
        sys.exit(f"fixture has {len(fx['tokens'])} tokens; need {args.watchers + args.writers}")
    watch_tokens = fx["tokens"][: args.watchers]
    write_tokens = fx["tokens"][args.watchers : args.watchers + args.writers]
    t_start = time.time() + 3
    t_measure = t_start + args.ramp + 2
    stop_at = t_measure + args.duration + args.drain
    print(f"scenario B: {args.watchers:,} watchers in {args.procs} processes "
          f"(ramp {args.ramp:.0f}s), {args.writers} writers for {args.duration:.0f}s, "
          f"event {fx['event_id']} -> {base_url()}", file=sys.stderr, flush=True)  # fmt: skip
    procs = max(1, min(args.procs, args.watchers))
    ctx = mp.get_context("spawn")
    with ctx.Pool(procs + 1) as pool:
        w_async = pool.apply_async(_run_writers, ((fx, write_tokens, t_measure, args.duration,
                                                   args.writer_think),))  # fmt: skip
        parts = pool.map(_run_watchers, [
            (fx, watch_tokens[i::procs], t_start, args.ramp, stop_at) for i in range(procs)
        ])  # fmt: skip
        wrec = w_async.get()
    lines, summary = report(parts, wrec, args, fx, t_measure)
    print("\n".join(lines))
    if args.out:
        write_json(args.out, summary)


if __name__ == "__main__":
    main()
