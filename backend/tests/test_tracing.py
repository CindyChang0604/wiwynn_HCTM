"""One request_id follows a request into the work it causes later and
elsewhere, and admins can pull it all back in order (F6-02)."""

import asyncio
import json
import logging

import pytest

from app.core.context import get_request_id
from app.monitoring import runtime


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


@pytest.fixture
async def admin(make_user, login):
    await make_user("admin@x.com", role="admin")
    return await login("admin@x.com")


async def _trace(client, admin, rid):
    await runtime.logs().flush()
    r = await client.get("/api/v1/admin/logs", params={"request_id": rid}, headers=admin)
    assert r.status_code == 200, r.text
    return r.json()


async def test_an_import_job_logs_under_the_uploaders_request_id(installed, client, admin):
    from app.imports.worker import run_import_jobs
    from tests.test_events import payload

    eid = (await client.post("/api/v1/events", json=payload(), headers=admin)).json()["id"]
    up = await client.post(
        f"/api/v1/events/{eid}/seat-imports",
        files={"file": ("s.csv", b"zone_code,row_label,seat_number\nA,1,1\n")},
        headers={**admin, "X-Request-ID": "trace-import-1"},
    )
    assert up.status_code == 202
    await run_import_jobs()  # later, "in the worker"
    lines = await _trace(client, admin, "trace-import-1")
    assert [ln["path"] for ln in lines if ln["path"]] == [f"/api/v1/events/{eid}/seat-imports"]
    assert any(ln["extra"]["logger"] == "imports" for ln in lines), lines  # the worker's line


async def test_expiry_logs_under_the_request_that_placed_the_order(
    installed, client, admin, db, make_user, login
):
    from app.orders.service import expire_holds
    from tests.ordering import on_sale_event, order

    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    h = await login("buyer@x.com")
    o = await order(client, {**h, "X-Request-ID": "trace-order-1"}, event_id,
                    {"seat_ids": seats["A"][:1]})  # fmt: skip
    await db.execute("UPDATE orders SET hold_expires_at = now() - interval '1 s'")
    await expire_holds()
    lines = await _trace(client, admin, "trace-order-1")
    assert any(f"order {o.json()['id']} expired" in (ln["message"] or "") for ln in lines)


async def test_reconciliation_runs_under_the_payment_requests_id(
    installed, client, admin, db, make_user, login, monkeypatch
):
    from app.payments import provider, reconcile
    from tests.ordering import on_sale_event, order

    seen = []

    async def accepted(*a):
        return "http://pay/x"

    async def query(pid):
        seen.append(get_request_id())  # what the provider receives as X-Request-ID
        return {"payment_id": pid, "status": "pending", "amount": 0}

    monkeypatch.setattr(provider, "create_payment", accepted)
    monkeypatch.setattr(provider, "get_payment", query)
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    h = await login("buyer@x.com")
    o = (await order(client, h, event_id, {"seat_ids": seats["A"][:1]})).json()
    await client.post(f"/api/v1/orders/{o['id']}/payments", json={},
                      headers={**h, "X-Request-ID": "trace-pay-1"})  # fmt: skip
    await db.execute("UPDATE payments SET created_at = now() - interval '1 minute'")
    await reconcile.reconcile_payments()
    assert seen == ["trace-pay-1"]


async def test_each_worker_round_gets_its_own_request_id():
    from app.worker import main as worker_main

    ids = []

    async def task():
        ids.append(get_request_id())

    stop = asyncio.Event()
    runner = asyncio.create_task(worker_main._loop(worker_main.PeriodicTask("demo", 0.01, task),
                                                   stop))  # fmt: skip
    await asyncio.sleep(0.05)
    stop.set()
    await runner
    assert len(ids) >= 2 and len(set(ids)) == len(ids)
    assert all(i.startswith("demo-") for i in ids)


# ------------------------------------------------------------------ lookup
async def _line(db, ts_offset, service, rid, level="INFO", msg="x"):
    await db.execute(
        """INSERT INTO access_logs (ts, request_id, service, instance_id, level, message, extra)
           VALUES (now() + make_interval(secs => $1), $2, $3, 'i', $4, $5, '{}')""",
        ts_offset, rid, service, level, msg,
    )  # fmt: skip


async def test_one_request_across_services_in_time_order(client, admin, db):
    # Inserted out of order on purpose: the answer is ordered by time.
    await _line(db, 0.4, "api", "r1", msg="POST /payments/callback 200")
    await _line(db, 0.0, "api", "r1", msg="POST /orders/9/payments 200")
    await _line(db, 0.3, "payment-mock", "r1", msg="callback delivered (200)")
    await _line(db, 0.1, "payment-mock", "r1", msg="POST /payments 202")
    await _line(db, 0.2, "api", "other", msg="unrelated")
    lines = await _trace(client, admin, "r1")
    assert [(ln["service"], ln["message"]) for ln in lines] == [
        ("api", "POST /orders/9/payments 200"),
        ("payment-mock", "POST /payments 202"),
        ("payment-mock", "callback delivered (200)"),
        ("api", "POST /payments/callback 200"),
    ]


async def test_newest_lines_filtered_by_service_and_level(client, admin, db):
    await _line(db, 0, "worker", "a", "INFO", "routine")
    await _line(db, 0, "worker", "b", "ERROR", "broken")
    await _line(db, 0, "api", "c", "WARNING", "api warning")
    r = await client.get("/api/v1/admin/logs", params={"service": "worker", "level": "WARNING"},
                         headers=admin)  # fmt: skip
    assert [ln["message"] for ln in r.json()] == ["broken"]
    r = await client.get("/api/v1/admin/logs", params={"limit": 2}, headers=admin)
    assert [ln["message"] for ln in r.json()][:1] == ["api warning"]  # newest first
    assert json.dumps(r.json())  # serialisable as-is
