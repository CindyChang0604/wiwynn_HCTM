"""The background worker actually runs every periodic task the system relies on.

Tests call task functions directly (e.g. expire_holds()), so a task that is
implemented but never registered would pass every other test while doing
nothing in production. This guards the registry itself.
"""

import asyncio

from app.imports.worker import run_import_jobs
from app.monitoring.alerts import evaluate_alerts
from app.orders.idempotency import purge_expired
from app.orders.service import expire_holds
from app.payments.reconcile import reconcile_payments
from app.realtime.relay import relay_outbox
from app.worker import main as worker_main


def test_required_tasks_are_registered():
    tasks = {t.name: t for t in worker_main.TASKS}
    assert tasks["seat-imports"].run is run_import_jobs
    assert tasks["expire-holds"].run is expire_holds
    assert tasks["purge-idempotency-keys"].run is purge_expired
    assert tasks["outbox-relay"].run is relay_outbox
    assert tasks["outbox-relay"].interval_seconds <= 0.1  # push latency budget
    assert tasks["expire-holds"].interval_seconds <= 1.0  # seats freed within ~1 s of expiry
    assert tasks["reconcile-payments"].run is reconcile_payments
    assert tasks["evaluate-alerts"].run is evaluate_alerts


async def test_task_loop_keeps_running_after_a_failure():
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    stop = asyncio.Event()
    task = worker_main.PeriodicTask("flaky", 0.01, flaky)
    runner = asyncio.create_task(worker_main._loop(task, stop))
    await asyncio.sleep(0.1)
    stop.set()
    await runner
    assert len(calls) >= 2
