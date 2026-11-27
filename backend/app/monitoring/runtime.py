"""Process-wide monitoring wiring: one metrics collector and one log writer per
process, the logging handler that persists log lines, and the background
loops that flush them.

Every log record of INFO or above (access lines from the request middleware
included) becomes a row of ``access_logs`` carrying the request_id from the
context, so ``GET /admin/logs?request_id=`` can show one request across
services (F6-02).
"""

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime

from app.core.config import get_settings
from app.core.context import get_request_id
from app.core.middleware import request_hooks
from app.monitoring.batch import BatchWriter
from app.monitoring.metrics import EXCLUDED_ROUTES, MetricsCollector

LOG_COLUMNS = (
    "ts", "request_id", "service", "instance_id", "level", "method", "path", "status",
    "duration_ms", "user_id", "message", "extra",
)  # fmt: skip
# Loggers whose records are not worth a database row.
_SKIP_LOGGERS = ("batch", "metrics", "sqlalchemy", "asyncio")

_metrics: MetricsCollector | None = None
_logs: BatchWriter | None = None
_service = "api"


def metrics() -> MetricsCollector:
    global _metrics
    if _metrics is None:
        _metrics = MetricsCollector(get_settings().instance_id, service=_service)
        _metrics.register_gauge("logs_dropped", lambda: logs().dropped)
        _metrics.register_gauge("log_queue", lambda: len(logs()))
        _metrics.register_gauge("metrics_rows_dropped", lambda: _metrics.rows_dropped)
    return _metrics


def logs() -> BatchWriter:
    global _logs
    if _logs is None:
        s = get_settings()
        _logs = BatchWriter("access_logs", LOG_COLUMNS, max_queue=s.batch_queue_max,
                            max_batch=s.batch_max_size,
                            interval_s=s.batch_flush_interval_ms / 1000)  # fmt: skip
    return _logs


def incr(name: str, n: int = 1) -> None:
    """Shortcut for business counters: ``runtime.incr("orders_created")``."""
    metrics().incr(name, n)


def reset() -> None:
    """Forget the singletons (tests: each test has its own event loop)."""
    global _metrics, _logs
    _metrics = None
    _logs = None


class DatabaseLogHandler(logging.Handler):
    """Turns log records into ``access_logs`` rows (queued, never blocking)."""

    def __init__(self, service: str) -> None:
        super().__init__(level=logging.INFO)
        self.service = service
        self.instance = get_settings().instance_id

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(_SKIP_LOGGERS):
            return
        try:
            f = getattr(record, "extra_fields", None) or {}
            if f.get("route") in EXCLUDED_ROUTES:
                return
            rest = {k: v for k, v in f.items()
                    if k not in ("method", "path", "status", "duration_ms", "user_id")}  # fmt: skip
            rest["logger"] = record.name
            if record.exc_info:
                rest["exc"] = logging.Formatter().formatException(record.exc_info)
            logs().add((
                datetime.fromtimestamp(record.created, tz=UTC),
                getattr(record, "request_id", None) or get_request_id(),
                self.service, self.instance, record.levelname,
                f.get("method"), f.get("path"), f.get("status"), f.get("duration_ms"),
                f.get("user_id"), record.getMessage(),
                json.dumps(rest, ensure_ascii=False, default=str),
            ))  # fmt: skip
        except Exception:  # logging must never break the caller
            self.handleError(record)


def _request_hook(method: str, route: str, status: int, seconds: float) -> None:
    metrics().observe_request(method, route, status, seconds)


def install(service: str) -> None:
    """Attach the request hook and the database log handler (idempotent)."""
    global _service
    _service = service
    if _request_hook not in request_hooks:
        request_hooks.append(_request_hook)
    root = logging.getLogger()
    if not any(isinstance(h, DatabaseLogHandler) for h in root.handlers):
        root.addHandler(DatabaseLogHandler(service))


async def run(stop: asyncio.Event) -> None:
    """Flush metrics every second and logs continuously until ``stop``."""

    async def metrics_loop() -> None:
        while not stop.is_set():
            await metrics().flush()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1.0)
        await metrics().flush()

    await asyncio.gather(metrics_loop(), logs().run(stop))
