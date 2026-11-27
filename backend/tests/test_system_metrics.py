"""System-wide metrics: replicas combined correctly, honest about incomplete
seconds and skewed clocks, pushed live to admins (F4-01, DQ-6.1, DQ-6.3)."""

import asyncio
import json
import math
import time

import pytest
from websockets.asyncio.client import connect

from app.monitoring.metrics import MetricsCollector
from tests.wsutil import close_code, recv, recv_type, tok


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _replica(name: str, t: float, service: str = "api") -> tuple[MetricsCollector, Clock]:
    clock = Clock(t)
    return MetricsCollector(name, clock, service=service), clock


@pytest.fixture
async def admin(make_user, login):
    await make_user("admin@x.com", role="admin")
    return await login("admin@x.com")


async def _get(client, admin, seconds=60):
    r = await client.get("/api/v1/admin/metrics", params={"seconds": seconds}, headers=admin)
    assert r.status_code == 200, r.text
    return r.json()


def _second(snapshot: dict, epoch: int) -> dict:
    from datetime import UTC, datetime

    iso = datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")
    for p in snapshot["points"]:
        if p["ts"].replace("+00:00", "Z") == iso:
            return p
    raise AssertionError(f"no point for {iso}")


async def test_replicas_are_summed_and_p99_comes_from_the_merged_histogram(client, admin):
    sec = math.floor(time.time()) - 3
    a, ca = _replica("api-a", sec + 0.5)
    b, cb = _replica("api-b", sec + 0.5)
    for _ in range(10):
        a.observe_request("GET", "/x", 200, 2.0)  # 10 slow requests on A
    for i in range(990):
        b.observe_request("GET", "/x", 500 if i < 10 else 200, 0.02)  # 990 fast on B
    ca.t = cb.t = sec + 3.5  # both replicas have delivered through sec + 2
    await a.flush()
    await b.flush()

    p = _second(await _get(client, admin), sec)
    assert (p["requests"], p["errors_5xx"], p["instances"]) == (1000, 10, 2)
    assert p["error_5xx_rate"] == 0.01  # 10 / 1000, not the average of 0% and 1%
    assert p["p99_ms"] <= 20  # 99% of all requests were fast
    assert p["partial"] is False


async def test_newest_seconds_are_marked_partial_until_every_live_replica_reports(client, admin):
    sec = math.floor(time.time()) - 3
    a, ca = _replica("api-a", sec + 0.5)
    b, cb = _replica("api-b", sec + 0.5)
    ca.t = sec + 3.5  # A delivered sec .. sec+2
    cb.t = sec + 1.5  # B delivered only sec
    await a.flush()
    await b.flush()
    snap = await _get(client, admin)
    assert _second(snap, sec)["partial"] is False
    assert _second(snap, sec + 1)["partial"] is True  # B's row for sec+1 is not in yet
    assert snap["summary"]["seconds"] >= 1  # the summary ignores partial seconds


async def test_a_replica_20_seconds_slow_backfills_the_past(client, admin, db):
    """DQ-6.3: the slow replica files 'now' traffic 20 s in the past; its newest
    row is 20 s old, so the last 20 s are partial; its skew is reported."""
    now = time.time()
    fast, cf = _replica("api-fast", now)
    slow, cs = _replica("api-slow", now - 20)
    for _ in range(50):
        fast.observe_request("GET", "/x", 200, 0.01)
        slow.observe_request("GET", "/x", 200, 0.01)
    # Real time moves past the end of that second, then both flush promptly.
    wait = math.floor(now) + 1.05 - time.time()
    await asyncio.sleep(max(0.0, wait))
    cf.t += time.time() - now
    cs.t += time.time() - now
    await fast.flush()
    await slow.flush()

    snap = await _get(client, admin)
    by_name = {i["instance_id"]: i for i in snap["instances"]}
    assert 19 <= by_name["api-slow"]["clock_skew_seconds"] <= 21
    assert -1 <= by_name["api-fast"]["clock_skew_seconds"] <= 1
    # Traffic that happened now shows up 20 s in the past...
    assert _second(snap, math.floor(now) - 20)["requests"] == 50
    # ...the second it really happened in has only half of the traffic...
    assert _second(snap, math.floor(now))["requests"] == 50
    # ...and is flagged instead of silently shown as a dip.
    assert _second(snap, math.floor(now))["partial"] is True


async def test_workers_report_liveness_but_not_traffic(client, admin):
    sec = math.floor(time.time()) - 2
    api, ca = _replica("api-a", sec + 0.5)
    worker, cw = _replica("worker-1", sec + 0.5, service="worker")
    api.observe_request("GET", "/x", 200, 0.01)
    worker.incr("holds_expired", 3)
    ca.t = cw.t = sec + 2.5
    await api.flush()
    await worker.flush()
    snap = await _get(client, admin)
    assert {(i["instance_id"], i["service"]) for i in snap["instances"]} == {
        ("api-a", "api"), ("worker-1", "worker")}  # fmt: skip
    assert _second(snap, sec)["requests"] == 1


async def test_a_silent_replica_stops_counting_as_reporting(client, admin, db):
    sec = math.floor(time.time()) - 2
    a, ca = _replica("api-a", sec + 0.5)
    ca.t = sec + 2.5
    await a.flush()
    await db.execute("UPDATE metrics_per_second SET db_received_at = now() - interval '20 s'")
    (inst,) = (await _get(client, admin))["instances"]
    assert inst["reporting"] is False and inst["silent_for_seconds"] >= 19


async def test_metrics_are_admin_only(client, make_user, login):
    await make_user("v@x.com", role="viewer")
    r = await client.get("/api/v1/admin/metrics", headers=await login("v@x.com"))
    assert r.status_code == 403


# ---------------------------------------------------------------- live push
async def test_admins_get_a_snapshot_then_one_push_per_second(servers, admin):
    (base,) = await servers()
    async with connect(f"{base}/ws/admin/monitor?token={tok(admin)}") as ws:
        first = await recv(ws)
        assert first["type"] == "metrics" and len(first["points"]) == 60
        assert (await recv(ws))["type"] == "alerts"  # open alerts follow the snapshot
        t0 = asyncio.get_running_loop().time()
        push = await recv_type(ws, "metrics", 3)
        assert len(push["points"]) == 5
        assert set(push) >= {"summary", "instances", "complete_until"}
        await recv_type(ws, "metrics", 3)
        assert asyncio.get_running_loop().time() - t0 < 3.5


async def test_monitor_stream_refuses_non_admins(servers, make_user, login):
    await make_user("u@x.com")
    (base,) = await servers()
    async with connect(f"{base}/ws/admin/monitor?token={tok(await login('u@x.com'))}") as ws:
        assert await close_code(ws) == 4403
    async with connect(f"{base}/ws/admin/monitor") as ws:
        assert await close_code(ws) == 4401


async def test_one_query_per_second_however_many_admins_watch(servers, admin, monkeypatch):
    from app.api.routers import monitoring

    calls = []
    real = monitoring.system_metrics

    async def counting(session, seconds=60, summary_seconds=10):
        calls.append(seconds)
        return await real(session, seconds, summary_seconds)

    monkeypatch.setattr(monitoring, "system_metrics", counting)
    (base,) = await servers()
    url = f"{base}/ws/admin/monitor?token={tok(admin)}"
    async with connect(url) as w1, connect(url) as w2, connect(url) as w3:
        for w in (w1, w2, w3):
            await recv(w)  # initial snapshots: one query each
            await recv(w)  # open alerts
        calls.clear()
        for w in (w1, w2, w3):
            await recv_type(w, "metrics", 3)
            await recv_type(w, "metrics", 3)
    assert calls.count(5) <= 3  # ~2 s of pushes to 3 viewers: one query per second
    _ = json  # keep import for debugging dumps
