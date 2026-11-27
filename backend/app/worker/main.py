"""Background worker process.

Runs periodic tasks (seat import jobs, hold expiry, outbox relay, batched
writes, alert evaluation) registered in ``TASKS``. Each task loops on its own
interval; one failing iteration is logged and retried, never kills the worker.
Several worker containers may run at once: every task must be safe to run
concurrently (row claims use ``FOR UPDATE SKIP LOCKED``; see DESIGN.md Q2.4).
"""

import asyncio
import logging
import signal
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.config import get_settings
from app.core.context import use_request_id
from app.core.db import dispose_engine, get_engine
from app.core.logging import setup_logging
from app.core.redis import close_redis
from app.imports.worker import run_import_jobs
from app.monitoring import runtime
from app.monitoring.alerts import evaluate_alerts
from app.orders.idempotency import purge_expired
from app.orders.service import expire_holds
from app.payments.reconcile import reconcile_payments
from app.realtime.relay import relay_outbox

log = logging.getLogger("worker")


@dataclass
class PeriodicTask:
    name: str
    interval_seconds: float
    run: Callable[[], Awaitable[None]]


async def _heartbeat() -> None:
    log.info("worker alive", extra={"extra_fields": {"instance": get_settings().instance_id}})


# Later phases append their tasks here.
TASKS: list[PeriodicTask] = [
    PeriodicTask("heartbeat", 30.0, _heartbeat),
    PeriodicTask("seat-imports", get_settings().worker_poll_interval_ms / 1000, run_import_jobs),
    # Expiry is judged by the database clock; this interval only bounds how
    # long an expired hold can linger before its seats are released.
    PeriodicTask("expire-holds", 1.0, expire_holds),
    PeriodicTask("purge-idempotency-keys", 3600.0, purge_expired),
    PeriodicTask("outbox-relay", get_settings().relay_interval_ms / 1000, relay_outbox),
    PeriodicTask(
        "reconcile-payments", get_settings().payment_reconcile_interval_seconds, reconcile_payments
    ),
    PeriodicTask("evaluate-alerts", get_settings().alert_eval_interval_seconds, evaluate_alerts),
]


async def _loop(task: PeriodicTask, stop: asyncio.Event) -> None:
    while not stop.is_set():
        # Each round gets its own id; tasks that act for a user's request
        # (imports, expiry, reconciliation) switch to that request's id.
        with use_request_id(f"{task.name}-{uuid.uuid4().hex[:8]}"):
            try:
                await task.run()
            except Exception:
                log.exception("task %s failed", task.name)
        try:
            await asyncio.wait_for(stop.wait(), timeout=task.interval_seconds)
        except TimeoutError:
            pass


async def main() -> None:
    setup_logging("worker")
    runtime.install("worker")
    get_engine()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker starting with tasks: %s", [t.name for t in TASKS])
    # Metrics and log flushing run beside the tasks and drain on shutdown.
    await asyncio.gather(*(_loop(t, stop) for t in TASKS), runtime.run(stop))
    await close_redis()
    await dispose_engine()
    log.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
