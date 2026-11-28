"""Batched log persistence: COPY in batches, never blocks, bounded, retried,
and every row carries the request_id (F4-02, F6-02)."""

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from app.monitoring import batch, runtime
from app.monitoring.batch import BatchWriter
from app.monitoring.runtime import LOG_COLUMNS


def _row(i: int, rid: str = "r") -> tuple:
    return (datetime.now(UTC), f"{rid}{i}", "api", "test", "INFO", None, None, None, None,
            None, f"line {i}", "{}")  # fmt: skip


def _writer(**kw) -> BatchWriter:
    opts = {"max_queue": 100, "max_batch": 10, "interval_s": 0.05, **kw}
    return BatchWriter("access_logs", LOG_COLUMNS, **opts)


async def test_rows_are_written_with_copy_in_batches(db, monkeypatch):
    w = _writer()
    copies = []
    real = BatchWriter._copy

    async def spy(self, rows):
        copies.append(len(rows))
        await real(self, rows)

    monkeypatch.setattr(BatchWriter, "_copy", spy)
    for i in range(25):
        assert w.add(_row(i))
    assert await w.flush() == 25
    assert copies == [10, 10, 5]  # three round trips for 25 rows
    assert await db.fetchval("SELECT count(*) FROM access_logs") == 25


async def test_a_full_queue_drops_new_rows_and_counts_them():
    w = _writer(max_queue=5)
    results = [w.add(_row(i)) for i in range(8)]
    assert results == [True] * 5 + [False] * 3
    assert w.dropped == 3 and len(w) == 5


async def test_a_failed_write_keeps_the_rows_in_order_for_the_next_try(db, monkeypatch):
    w = _writer()
    for i in range(3):
        w.add(_row(i))

    async def down(self, rows):
        raise ConnectionError("database down")

    real = BatchWriter._copy
    monkeypatch.setattr(BatchWriter, "_copy", down)
    assert await w.flush() == 0 and len(w) == 3 and w.failures == 1
    w.add(_row(3))
    monkeypatch.setattr(BatchWriter, "_copy", real)
    assert await w.flush() == 4
    msgs = [r["message"] for r in await db.fetch("SELECT message FROM access_logs ORDER BY id")]
    assert msgs == ["line 0", "line 1", "line 2", "line 3"]


async def test_requeue_beyond_capacity_is_counted_as_dropped(monkeypatch):
    w = _writer(max_queue=4, max_batch=4)
    for i in range(4):
        w.add(_row(i))

    async def slow_fail(self, rows):
        for j in range(3):  # meanwhile the queue refills
            self.add(_row(10 + j))
        raise ConnectionError("down")

    monkeypatch.setattr(BatchWriter, "_copy", slow_fail)
    await w.flush()
    assert len(w) == 4 and w.dropped == 3  # never more than max_queue in memory


async def test_a_full_batch_is_written_without_waiting_for_the_interval(db):
    w = _writer(interval_s=10)  # the timer alone would take 10 s
    stop = asyncio.Event()
    runner = asyncio.create_task(w.run(stop))
    for i in range(10):
        w.add(_row(i))
    for _ in range(100):
        if w.written == 10:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await runner
    assert w.written == 10


# ------------------------------------------------------- logs from the app
@pytest.fixture
def installed():
    from app.core.middleware import request_hooks

    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.INFO)  # as setup_logging() does in production
    runtime.install("api")
    yield
    request_hooks.remove(runtime._request_hook)
    root.setLevel(level)
    root.handlers[:] = [h for h in root.handlers if not isinstance(h, runtime.DatabaseLogHandler)]


async def test_every_request_is_persisted_with_its_request_id(installed, client, db, make_user,
                                                              login):  # fmt: skip
    await make_user("u@x.com")
    h = await login("u@x.com")
    r = await client.get("/api/v1/auth/me", headers={**h, "X-Request-ID": "trace-me-1"})
    await client.get("/healthz")  # probes are not stored
    await runtime.logs().flush()
    rows = await db.fetch("SELECT * FROM access_logs WHERE request_id = 'trace-me-1'")
    assert len(rows) == 1
    row = rows[0]
    assert (row["method"], row["path"], row["status"]) == ("GET", "/api/v1/auth/me", 200)
    assert row["user_id"] == r.json()["id"] and row["service"] == "api"
    assert row["duration_ms"] > 0
    assert await db.fetchval("SELECT count(*) FROM access_logs WHERE path = '/healthz'") == 0


async def test_application_log_lines_carry_the_request_id(installed, db):
    from app.core.context import request_id_var

    token = request_id_var.set("trace-me-2")
    try:
        logging.getLogger("payments").warning("callback gave up")
        try:
            raise ValueError("boom")
        except ValueError:
            logging.getLogger("orders").exception("unexpected")
    finally:
        request_id_var.reset(token)
    logging.getLogger("payments").debug("below INFO: not stored")
    await runtime.logs().flush()
    rows = await db.fetch(
        "SELECT level, message, extra FROM access_logs WHERE request_id = 'trace-me-2' ORDER BY id"
    )
    assert [(r["level"], r["message"]) for r in rows] == [
        ("WARNING", "callback gave up"),
        ("ERROR", "unexpected"),
    ]
    assert "ValueError: boom" in rows[1]["extra"]


async def test_dropped_log_lines_are_visible_as_a_metric(installed, monkeypatch):
    import json
    import time

    w = runtime.logs()
    monkeypatch.setattr(w, "max_queue", 0)
    logging.getLogger("orders").warning("lost")
    m = runtime.metrics()
    m.clock = lambda: time.time() + 2
    rows = m.collect()
    assert json.loads(rows[-1]["counters"])["logs_dropped"] >= 1


def test_routine_access_lines_beyond_the_budget_are_counted_not_stored(monkeypatch):
    """Peak-load sampling (LOADTEST.md §8.14): fast successful requests over the
    per-second budget are skipped; anything worth investigating never is."""
    import json
    import time

    stored = []
    monkeypatch.setattr(runtime.logs(), "add", lambda row: stored.append(row) or True)
    handler = runtime.DatabaseLogHandler("api")
    handler.routine_per_second = 3
    now = time.time()

    def access(status=200, ms=5.0, level=logging.INFO, created=now):
        rec = logging.LogRecord("access", level, __file__, 1, "request", None, None)
        rec.created = created
        rec.extra_fields = {"method": "GET", "path": "/x", "status": status, "duration_ms": ms}
        handler.emit(rec)

    for _ in range(5):
        access()  # 3 stored, 2 sampled out
    access(status=409)  # expected refusal: still stored
    access(status=503)
    access(ms=1500.0)  # slow: stored
    access(level=logging.WARNING)
    app_line = logging.LogRecord("orders", logging.INFO, __file__, 1, "seat held", None, None)
    handler.emit(app_line)  # not an access line: always stored
    assert len(stored) == 3 + 5
    access(created=now + 1)  # a new second, a new budget
    assert len(stored) == 9
    m = runtime.metrics()
    m.clock = lambda: time.time() + 3
    assert sum(json.loads(r["counters"]).get("logs_sampled_out", 0) for r in m.collect()) == 2


def test_writer_module_has_no_blocking_calls():
    """add() must stay synchronous and O(1): it runs inside request handling."""
    import inspect

    assert not inspect.iscoroutinefunction(batch.BatchWriter.add)
