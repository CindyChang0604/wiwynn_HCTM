"""Scenario A (LT-01): 3,000 virtual buyers keep trying to buy for 60 seconds.

    python -m lt.scenario_a --fixture work/fixture_a.json --duration 60 --procs 4

Each virtual user (VU) is one buyer with its own access token and runs a
closed loop until the time is up:

1. Wait a short "think time" (default 0.2-1.0 s, like a user clicking again).
2. Place an order (``Idempotency-Key`` per attempt), half the time by picking
   1-2 adjacent seats at random, half the time by zone + quantity.
   A timed-out request is retried once with the SAME key (that is what the key
   is for; the order must not be created twice).
3. When the seats are held, choose a fate:
   * 70 % pay, and the mock provider succeeds
   * 15 % pay, the provider declines; half of those retry and succeed, the
     other half give up (the hold then expires)
   * 15 % walk away without paying (the hold expires)
   After starting a payment the VU waits for the result with a long poll
   (``GET /orders/{id}?wait=10``), like the checkout page does.
4. A buyer who owns the per-user maximum (4 tickets) stops.

Expected refusals (409 seat taken / sold out / limit reached / hold expired)
are counted apart from real errors (5xx, timeouts, connection failures,
unexpected status codes): see ``Recorder``.

The VUs are spread over ``--procs`` processes (one asyncio loop each) so the
load generator itself does not become the bottleneck on one core.
"""

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import random
import sys
import time
import uuid

import aiohttp

from lt.common import Recorder, base_url, latency_table, load_fixture, pct, write_json

EXPECTED_409 = {"SEAT_UNAVAILABLE", "INSUFFICIENT_SEATS", "PURCHASE_LIMIT_EXCEEDED",
                "INVALID_STATE", "IDEMPOTENCY_IN_PROGRESS"}  # fmt: skip
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
LABELS = ["order", "pay", "poll", "_all"]


class Session:
    def __init__(self, http: aiohttp.ClientSession, rec: Recorder, base: str):
        self.http, self.rec, self.base = http, rec, base

    async def call(self, label: str, method: str, path: str, token: str, body=None,
                   headers=None) -> tuple[int | None, dict | None]:  # fmt: skip
        h = {"Authorization": f"Bearer {token}", **(headers or {})}
        t0 = time.perf_counter()
        try:
            async with self.http.request(method, self.base + path, json=body, headers=h,
                                         timeout=REQUEST_TIMEOUT) as r:  # fmt: skip
                raw = await r.read()
                ms = (time.perf_counter() - t0) * 1000
                try:
                    data = json.loads(raw) if raw else None
                except ValueError:
                    data = None
                code = (data or {}).get("code", "") if r.status >= 400 else ""
                if r.status < 300:
                    outcome = "ok"
                elif r.status == 409 and code in EXPECTED_409:
                    outcome = "rejected"
                else:
                    outcome = "error"
                self.rec.record(label, r.status, code, outcome, ms)
                return r.status, data
        except TimeoutError:
            self.rec.record(label, "timeout", "", "error", (time.perf_counter() - t0) * 1000)
        except aiohttp.ClientError as exc:
            self.rec.record(label, "conn", type(exc).__name__, "error",
                            (time.perf_counter() - t0) * 1000)  # fmt: skip
        return None, None


def _order_body(fx: dict, rnd: random.Random, quantity: int) -> dict:
    if rnd.random() < 0.5:
        seat_ids = fx["seat_ids"]
        i = rnd.randrange(0, len(seat_ids) - quantity + 1)
        return {"seat_ids": seat_ids[i : i + quantity]}  # adjacent ids = same row mostly
    return {"zone_code": rnd.choice(list(fx["zones"])), "quantity": quantity}


async def _wait_for_callback(s: Session, token: str, order_id: int, payment_id: str) -> str:
    """Wait for the payment's result like the checkout page: a long poll that
    the server answers as soon as the callback is applied (or after 10 s).
    Returns the order or payment status."""
    deadline = time.time() + 20
    while time.time() < deadline:
        status, data = await s.call("poll", "GET", f"/api/v1/orders/{order_id}?wait=10", token)
        if status != 200 or data is None:
            await asyncio.sleep(0.5)  # error: back off a little, then ask again
            continue
        pay = next((p for p in data["payments"] if p["payment_id"] == payment_id), None)
        if data["status"] != "pending_payment" or (pay and pay["status"] != "pending"):
            return data["status"] if data["status"] != "pending_payment" else pay["status"]
    return "unknown"


async def _pay(s: Session, token: str, order_id: int, outcome: str) -> str:
    status, data = await s.call("pay", "POST", f"/api/v1/orders/{order_id}/payments", token,
                                body={"outcome": outcome})  # fmt: skip
    if status != 200 or data is None:
        return "not_started"
    return await _wait_for_callback(s, token, order_id, data["payment_id"])


async def vu(s: Session, fx: dict, token: str, deadline: float, rnd: random.Random,
             think: tuple[float, float]) -> None:  # fmt: skip
    b = s.rec.business
    owned = 0  # tickets held or paid by this buyer
    limit = fx["max_tickets_per_user"]
    event_id = fx["event_id"]
    await asyncio.sleep(rnd.uniform(0, 1.0))  # everyone arrives within the first second
    while time.time() < deadline and owned < limit:
        await asyncio.sleep(rnd.uniform(*think))
        qty = min(rnd.choices([1, 2, 3, 4], weights=[40, 40, 10, 10])[0], limit - owned)
        body = _order_body(fx, rnd, qty)
        key = str(uuid.uuid4())
        b["order_attempts"] += 1
        status, data = await s.call("order", "POST", f"/api/v1/events/{event_id}/orders", token,
                                    body=body, headers={"Idempotency-Key": key})  # fmt: skip
        if status is None:  # timeout / connection error: retry once with the same key
            b["order_retries_same_key"] += 1
            status, data = await s.call("order", "POST", f"/api/v1/events/{event_id}/orders",
                                        token, body=body,
                                        headers={"Idempotency-Key": key})  # fmt: skip
        if status != 201 or data is None:
            continue
        order_id = data["id"]
        owned += data["quantity"]
        b["orders_held"] += 1
        b["tickets_held"] += data["quantity"]
        fate = rnd.random()
        if fate < 0.70:
            result = await _pay(s, token, order_id, "success")
        elif fate < 0.85:
            result = await _pay(s, token, order_id, "failure")
            b["payments_declined"] += result == "failed"
            if result == "failed" and rnd.random() < 0.5:
                b["payments_retried"] += 1
                result = await _pay(s, token, order_id, "success")
            else:
                b["abandoned_after_decline"] += 1
        else:
            b["abandoned"] += 1
            continue
        if result == "paid":
            b["orders_paid"] += 1
            b["tickets_paid"] += data["quantity"]
        elif result == "not_started":
            b["payment_not_started"] += 1  # e.g. hold already expired (409)
        elif result == "unknown":
            b["payment_result_unknown"] += 1


async def _proc_main(fx: dict, tokens: list[str], start_at: float, duration: float,
                     think: tuple[float, float], seed: int) -> Recorder:  # fmt: skip
    rec = Recorder(start=start_at)
    connector = aiohttp.TCPConnector(limit=0, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as http:
        s = Session(http, rec, base_url())
        await asyncio.sleep(max(0.0, start_at - time.time()))
        deadline = start_at + duration
        rnd = random.Random(seed)
        await asyncio.gather(*(vu(s, fx, t, deadline, random.Random(rnd.random()), think)
                               for t in tokens))  # fmt: skip
    rec.business["vus"] = len(tokens)
    return rec


def _run_proc(args) -> Recorder:
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    return asyncio.run(_proc_main(*args))


def report(rec: Recorder, duration: float, wall: float, fx: dict) -> tuple[list[str], dict]:
    total = rec.hist["_all"].n if "_all" in rec.hist else 0
    tl = rec.timeline_rows()
    ok = sum(r["ok"] for r in tl)
    rejected = sum(r["rejected"] for r in tl)
    errors = sum(r["error"] for r in tl)
    five_xx = sum(c for (lbl, st, _), c in rec.statuses.items() if st.startswith("5"))
    busy = [r for r in tl if 0 <= r["second"] < duration]
    peak = max((r["requests"] for r in busy), default=0)
    b = rec.business
    lines = [
        f"## 情境 A 結果（{b['vus']:,} 個虛擬使用者、{duration:.0f} 秒、{fx['seats']:,} 個座位）",
        "",
        "| 指標 | 數值 |",
        "| --- | ---: |",
        f"| 總請求數 | {total:,} |",
        f"| 平均 RPS（總請求 ÷ {wall:.1f} 秒） | {total / wall:,.0f} |",
        f"| 尖峰 RPS（單一秒） | {peak:,} |",
        f"| 成功（2xx） | {ok:,}（{pct(ok, total)}） |",
        f"| 預期內拒絕（409：座位被搶、售完、達上限、保留已過期） | {rejected:,}（{pct(rejected, total)}） |",
        f"| **錯誤**（5xx、逾時、連線失敗、非預期狀態碼） | **{errors:,}（{pct(errors, total)}）** |",
        f"| 其中 5xx | {five_xx:,} |",
        "",
        "延遲（從送出請求到讀完回應，壓測端量測）：",
        "",
        *latency_table(rec.hist, LABELS),
        "",
        "業務結果（壓測端統計；以資料庫為準的數字見一致性檢查）：",
        "",
        "| 項目 | 數值 |",
        "| --- | ---: |",
        f"| 下單嘗試 | {b['order_attempts']:,} |",
        f"| 逾時後以同一 Idempotency-Key 重送 | {b['order_retries_same_key']:,} |",
        f"| 成功保留座位的訂單 | {b['orders_held']:,}（{b['tickets_held']:,} 張） |",
        f"| 付款成功的訂單 | {b['orders_paid']:,}（{b['tickets_paid']:,} 張） |",
        f"| 付款被拒 | {b['payments_declined']:,}（其中 {b['payments_retried']:,} 筆重試） |",
        f"| 被拒後放棄（等保留過期） | {b['abandoned_after_decline']:,} |",
        f"| 保留後直接放棄（等保留過期） | {b['abandoned']:,} |",
        f"| 付款無法開始（多為保留已過期） | {b['payment_not_started']:,} |",
        f"| 等不到付款結果 | {b['payment_result_unknown']:,} |",
        "",
        "狀態碼明細：",
        "",
        "| 請求 | 狀態 | 代碼 | 次數 |",
        "| --- | --- | --- | ---: |",
    ]
    for (label, status, code), c in sorted(rec.statuses.items()):
        lines.append(f"| {label} | {status} | {code or '-'} | {c:,} |")
    summary = {
        "scenario": "A", "vus": b["vus"], "duration_s": duration, "wall_s": round(wall, 2),
        "seats": fx["seats"], "event_id": fx["event_id"], "requests": total,
        "rps_mean": round(total / wall, 1), "rps_peak": peak, "ok": ok, "rejected": rejected,
        "errors": errors, "error_rate": round(errors / total, 5) if total else None,
        "http_5xx": five_xx, "latency": {k: h.summary() for k, h in rec.hist.items()},
        "business": dict(b), "error_detail": dict(rec.errors),
        "statuses": {f"{a} {s} {c}".strip(): n for (a, s, c), n in rec.statuses.items()},
        "timeline": tl,
    }  # fmt: skip
    return lines, summary


def main() -> None:
    p = argparse.ArgumentParser(description="Load-test scenario A (LT-01).")
    p.add_argument("--fixture", required=True)
    p.add_argument("--duration", type=float, default=60)
    p.add_argument("--vus", type=int, default=0, help="default: one per token in the fixture")
    p.add_argument("--procs", type=int, default=max(1, min(4, os.cpu_count() or 1)))
    p.add_argument("--think-min", type=float, default=0.2)
    p.add_argument("--think-max", type=float, default=1.0)
    p.add_argument("--seed", type=int, default=20261128)
    p.add_argument("--out", default="")
    args = p.parse_args()

    fx = load_fixture(args.fixture)
    tokens = fx["tokens"][: args.vus or None]
    procs = min(args.procs, len(tokens))
    slices = [tokens[i::procs] for i in range(procs)]
    start_at = time.time() + 3
    print(f"scenario A: {len(tokens):,} VUs in {procs} processes, {args.duration:.0f}s, "
          f"event {fx['event_id']} ({fx['seats']:,} seats) -> {base_url()}",
          file=sys.stderr, flush=True)  # fmt: skip
    ctx = mp.get_context("spawn")
    with ctx.Pool(procs) as pool:
        parts = pool.map(_run_proc, [
            (fx, sl, start_at, args.duration, (args.think_min, args.think_max), args.seed + i)
            for i, sl in enumerate(slices)
        ])  # fmt: skip
    wall = time.time() - start_at
    rec = parts[0]
    for part in parts[1:]:
        rec.merge(part)
    lines, summary = report(rec, args.duration, wall, fx)
    print("\n".join(lines))
    if args.out:
        write_json(args.out, summary)


if __name__ == "__main__":
    main()
