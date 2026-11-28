"""Per-second metrics: histogram math, wall-clock bucketing, no double counting,
no silent loss (F4-01 data side, F4-02, DQ-6.1, DQ-6.3)."""

import json
import logging
import random

import pytest

from app.monitoring import histogram, metrics, runtime
from app.monitoring.metrics import MetricsCollector


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ----------------------------------------------------------------- histogram
def test_quantiles_are_within_one_bucket_of_the_truth():
    rng = random.Random(1)
    samples = [rng.lognormvariate(3.5, 0.8) for _ in range(20_000)]  # ms, median ~33
    counts = [0] * histogram.N_BUCKETS
    for ms in samples:
        counts[histogram.bucket_index(ms)] += 1
    h = histogram.to_json(counts)
    exact = sorted(samples)
    for q in (0.5, 0.95, 0.99):
        true = exact[int(q * len(exact)) - 1]
        i = histogram.bucket_index(true)
        lo = histogram.BOUNDS_MS[i - 1] if i else 0
        hi = histogram.BOUNDS_MS[i]
        assert lo <= histogram.quantile(h, q) <= hi, (q, true)


def test_merged_p99_is_not_the_average_of_replica_p99s():
    """Replica A: 10 slow requests. Replica B: 10,000 fast ones."""
    a = histogram.to_json(_counts([2000] * 10))
    b = histogram.to_json(_counts([20] * 10_000))
    merged = histogram.quantile(histogram.merge([a, b]), 0.99)
    averaged = (histogram.quantile(a, 0.99) + histogram.quantile(b, 0.99)) / 2
    assert merged <= 20  # 99% of all requests were fast
    assert averaged > 900  # the naive answer is off by ~50x


def test_empty_histogram_has_no_percentile():
    assert histogram.quantile({}, 0.99) is None


def _counts(ms_values):
    c = [0] * histogram.N_BUCKETS
    for ms in ms_values:
        c[histogram.bucket_index(ms)] += 1
    return c


# ---------------------------------------------------------------- collector
def test_requests_land_in_the_wall_clock_second_they_finished():
    clock = FakeClock()
    m = MetricsCollector("api-1", clock)
    m.observe_request("GET", "/api/v1/events", 200, 0.012)
    m.observe_request("POST", "/api/v1/events/{event_id}/orders", 409, 0.030)
    clock.t += 1
    m.observe_request("GET", "/api/v1/events", 500, 0.2)
    m.observe_request("GET", "/healthz", 200, 0.001)  # probes are not traffic
    m.incr("orders_created")
    rows = m.collect()
    assert len(rows) == 1  # the current second is still filling
    assert (rows[0]["requests"], rows[0]["errors_4xx"], rows[0]["errors_5xx"]) == (2, 1, 0)
    clock.t += 1
    (row,) = m.collect()
    assert (row["requests"], row["errors_5xx"]) == (1, 1)
    assert json.loads(row["counters"]) == {"orders_created": 1}
    assert histogram.count(json.loads(row["latency_hist"])) == 1


def test_idle_seconds_still_produce_a_row():
    """So that 'replica stopped reporting' is distinguishable from 'no traffic'."""
    clock = FakeClock()
    m = MetricsCollector("api-1", clock)
    m.collect()
    clock.t += 4
    rows = m.collect()
    assert [r["requests"] for r in rows] == [0, 0, 0, 0]
    assert len({r["ts"] for r in rows}) == 4


def test_a_graceful_stop_flags_the_last_row_including_the_second_in_progress():
    clock = FakeClock(1_800_000_000.4)
    m = MetricsCollector("api-1", clock)
    m.collect()
    clock.t += 2  # mid-second 1_800_000_002
    m.observe_request("GET", "/api/v1/events", 200, 0.01)
    m.mark_stopping()
    rows = m.collect()
    # ...000 and ...001 completed, plus ...002 in progress (it has the request)
    assert [r["ts"].timestamp() for r in rows] == [1_800_000_000, 1_800_000_001, 1_800_000_002]
    assert rows[-1]["requests"] == 1
    assert [json.loads(r["counters"]).get("stopped") for r in rows] == [None, None, 1]


def test_gauges_are_sampled_into_every_row():
    clock = FakeClock()
    m = MetricsCollector("api-1", clock)
    m.register_gauge("ws_connections", lambda: 7)
    m.register_gauge("broken", lambda: 1 / 0)  # must not stop metrics
    clock.t += 1
    (row,) = m.collect()
    assert row["ws_connections"] == 7 and json.loads(row["counters"])["ws_connections"] == 7


# ---------------------------------------------------------------- flushing
async def test_flush_writes_one_row_per_second_per_instance(db):
    clock = FakeClock()
    a, b = MetricsCollector("api-1", clock), MetricsCollector("api-2", clock)
    a.observe_request("GET", "/x", 200, 0.01)
    b.observe_request("GET", "/x", 200, 0.01)
    b.observe_request("GET", "/x", 200, 0.01)
    clock.t += 1
    assert await a.flush() == 1 and await b.flush() == 1
    rows = await db.fetch("SELECT instance_id, requests FROM metrics_per_second ORDER BY 1")
    assert [(r["instance_id"], r["requests"]) for r in rows] == [("api-1", 1), ("api-2", 2)]


async def test_retrying_a_flush_never_counts_twice(db):
    """The commit succeeded but the reply was lost: the same rows are sent again."""
    clock = FakeClock()
    m = MetricsCollector("api-1", clock)
    for _ in range(5):
        m.observe_request("GET", "/x", 200, 0.01)
    clock.t += 1
    rows = m.collect()
    m._pending = list(rows)
    await m.flush()
    m._pending = list(rows)  # the retry
    await m.flush()
    assert await db.fetchval("SELECT sum(requests) FROM metrics_per_second") == 5


async def test_a_failed_flush_is_retried_not_lost(db, monkeypatch):
    clock = FakeClock()
    m = MetricsCollector("api-1", clock)
    m.observe_request("GET", "/x", 200, 0.01)
    clock.t += 1

    def down():
        raise ConnectionError("database down")

    real = metrics.get_sessionmaker
    monkeypatch.setattr(metrics, "get_sessionmaker", down)
    assert await m.flush() == 0
    clock.t += 1
    m.observe_request("GET", "/x", 200, 0.01)
    clock.t += 1
    monkeypatch.setattr(metrics, "get_sessionmaker", real)  # database back
    assert await m.flush() == 3  # two seconds of traffic + one idle second
    assert await db.fetchval("SELECT sum(requests) FROM metrics_per_second") == 2


async def test_a_long_outage_drops_the_oldest_seconds_and_counts_them(monkeypatch):
    monkeypatch.setattr(metrics, "MAX_PENDING_SECONDS", 3)
    clock = FakeClock()
    m = MetricsCollector("api-1", clock)

    def down():
        raise ConnectionError("database down")

    monkeypatch.setattr(metrics, "get_sessionmaker", down)
    for _ in range(5):
        clock.t += 1
        await m.flush()
    assert len(m._pending) == 3 and m.rows_dropped >= 2


# --------------------------------------------------------- wired into the app
@pytest.fixture
def installed():
    from app.core.middleware import request_hooks

    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.INFO)  # as setup_logging() does in production
    runtime.install("api")
    yield runtime.metrics()
    request_hooks.remove(runtime._request_hook)
    root.setLevel(level)
    root.handlers[:] = [h for h in root.handlers if not isinstance(h, runtime.DatabaseLogHandler)]


async def test_real_requests_and_business_counters_are_measured(
    installed, client, db, make_user, login
):
    import time

    from tests.ordering import on_sale_event, order

    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    h = await login("buyer@x.com")  # 1 request
    await client.get("/healthz")  # excluded
    await client.get("/api/v1/events")  # 401
    await order(client, h, event_id, {"seat_ids": seats["A"][:2]})  # 201
    await order(client, h, event_id, {"seat_ids": seats["A"][:1]})  # 409 seat conflict

    installed.clock = lambda: time.time() + 5  # every second so far is complete
    rows = installed.collect()
    counters: dict = {}
    for r in rows:
        for k, v in json.loads(r["counters"]).items():
            counters[k] = counters.get(k, 0) + v
    assert sum(r["requests"] for r in rows) == 4
    assert sum(r["errors_4xx"] for r in rows) == 2
    assert counters["orders_created"] == 1 and counters["tickets_held"] == 2
    assert counters["error:SEAT_UNAVAILABLE"] == 1


async def test_a_running_replica_flushes_metrics_and_logs_on_its_own(servers, db):
    """Real uvicorn process with its lifespan: the background loops write
    without anyone calling flush() (guards against loops that are never started)."""
    import asyncio

    import httpx

    from app.core.config import get_settings

    (ws_base,) = await servers()
    base = ws_base.replace("ws://", "http://")
    async with httpx.AsyncClient(base_url=base) as c:
        for i in range(5):
            await c.get("/api/v1/events", headers={"X-Request-ID": f"bg-{i}"})
    me = get_settings().instance_id
    for _ in range(40):  # up to ~4 s: metrics flush every second, logs every 0.5 s
        reqs = await db.fetchval(
            "SELECT coalesce(sum(requests), 0) FROM metrics_per_second WHERE instance_id = $1", me
        )
        logged = await db.fetchval("SELECT count(*) FROM access_logs WHERE request_id LIKE 'bg-%'")
        if reqs >= 5 and logged >= 5:
            break
        await asyncio.sleep(0.1)
    assert reqs == 5 and logged == 5
