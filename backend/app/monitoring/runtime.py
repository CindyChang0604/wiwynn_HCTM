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
SLOW_REQUEST_MS = 1000  # always store access lines at least this slow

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
        self.routine_per_second = get_settings().log_db_routine_per_second
        self._second = 0
        self._routine_this_second = 0

    def _over_budget(self, record: logging.LogRecord, f: dict) -> bool:
        """Peak-load sampling: a routine access line (fast 2xx/3xx) beyond the
        per-second budget is not stored. Everything worth investigating is:
        warnings and errors, 4xx/5xx, slow requests, every application log
        line. Under load test A, writing every access line was 4-5 % of all
        database time (LOADTEST.md §8.14)."""
        if not self.routine_per_second or record.name != "access":
            return False
        if record.levelno >= logging.WARNING or (f.get("status") or 0) >= 400:
            return False
        if (f.get("duration_ms") or 0) >= SLOW_REQUEST_MS:
            return False
        sec = int(record.created)
        if sec != self._second:
            self._second, self._routine_this_second = sec, 0
        self._routine_this_second += 1
        return self._routine_this_second > self.routine_per_second

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(_SKIP_LOGGERS):
            return
        try:
            f = getattr(record, "extra_fields", None) or {}
            if f.get("route") in EXCLUDED_ROUTES:
                return
            if self._over_budget(record, f):
                metrics().incr("logs_sampled_out")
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
        metrics().mark_stopping()  # graceful: the last row says "stopped"
        await metrics().flush()

    await asyncio.gather(metrics_loop(), logs().run(stop))
