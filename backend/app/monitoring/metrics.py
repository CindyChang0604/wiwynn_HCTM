"""Per-second metrics of one process (API replica or worker) -> ``metrics_per_second``.

Bucketing: each observation goes into the bucket of the WALL-CLOCK second in
which it finished (``floor(time.time())``), so rows from different replicas
for the same second line up and are summed at query time (Phase 6 seg. 2).

Flushing (every second): only COMPLETED seconds are written; the current
second is still filling. A process also writes a row for seconds with no
traffic, so "this replica stopped reporting" is detectable.

No double counting, no silent loss (DESIGN.md Q6.3):
* Primary key ``(ts, instance_id)`` + ``ON CONFLICT DO NOTHING``: if a flush
  committed but the reply was lost and the same rows are retried, the retry
  is a no-op instead of adding the numbers twice. A second's numbers are
  final when written (nothing can land in a completed second), so DO NOTHING
  never discards real data.
* A failed flush keeps its rows and retries them next second, up to
  ``MAX_PENDING_SECONDS``; beyond that the oldest are dropped and counted
  (``metrics_rows_dropped``), so a long database outage cannot exhaust memory.
"""

import json
import logging
import math
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import text

from app.core.db import get_sessionmaker
from app.monitoring import histogram

log = logging.getLogger("metrics")

MAX_PENDING_SECONDS = 600
MAX_IDLE_BACKFILL = 10  # zero rows written for at most this many idle seconds
# Probes and the monitoring endpoints themselves are not user traffic.
EXCLUDED_ROUTES = frozenset({"/healthz", "/readyz", "/api/v1/admin/metrics"})


class _Bucket:
    __slots__ = ("requests", "errors_4xx", "errors_5xx", "hist", "counters")

    def __init__(self) -> None:
        self.requests = 0
        self.errors_4xx = 0
        self.errors_5xx = 0
        self.hist = [0] * histogram.N_BUCKETS
        self.counters: Counter = Counter()


class MetricsCollector:
    def __init__(
        self, instance_id: str, clock: Callable[[], float] = time.time, service: str = "api"
    ) -> None:
        self.instance_id = instance_id
        self.service = service
        self.clock = clock
        self._buckets: dict[int, _Bucket] = {}
        self._pending: list[dict] = []
        self._last_emitted: int | None = None
        self._gauges: dict[str, Callable[[], int]] = {}
        self.rows_dropped = 0
        self._stopping = False

    def mark_stopping(self) -> None:
        """Graceful shutdown: the next collect() also emits the current second
        and flags the last row ``"stopped": 1``, so monitoring can tell a
        replaced or scaled-down process from a crashed one (a crash, e.g.
        ``kill -9``, never writes this row and still raises instance_silent)."""
        self._stopping = True

    # ------------------------------------------------------------ recording
    def _bucket(self) -> _Bucket:
        sec = math.floor(self.clock())
        b = self._buckets.get(sec)
        if b is None:
            b = self._buckets[sec] = _Bucket()
        return b

    def observe_request(self, method: str, route: str, status: int, seconds: float) -> None:
        """Request hook (app/core/middleware.py): one finished HTTP request."""
        if route in EXCLUDED_ROUTES:
            return
        b = self._bucket()
        b.requests += 1
        if 400 <= status < 500:
            b.errors_4xx += 1
        elif status >= 500:
            b.errors_5xx += 1
        b.hist[histogram.bucket_index(seconds * 1000)] += 1

    def incr(self, name: str, n: int = 1) -> None:
        """Business counter, e.g. ``orders_created`` or ``error:SEAT_UNAVAILABLE``."""
        if n:
            self._bucket().counters[name] += n

    def register_gauge(self, name: str, read: Callable[[], int]) -> None:
        """Instantaneous value sampled at flush time (e.g. WebSocket connections)."""
        self._gauges[name] = read

    # ------------------------------------------------------------- flushing
    def collect(self) -> list[dict]:
        """Rows for every completed second not yet emitted (zero rows for idle ones)."""
        current = math.floor(self.clock())
        if self._stopping:
            current += 1  # include the second in progress: nothing comes after it
        done = sorted(s for s in self._buckets if s < current)
        start = current - 1 if self._last_emitted is None else self._last_emitted + 1
        start = max(start, current - MAX_IDLE_BACKFILL)
        seconds = sorted(set(range(start, current)) | set(done))
        gauges = self._sample_gauges()
        rows = []
        for sec in seconds:
            b = self._buckets.pop(sec, None) or _Bucket()
            rows.append({
                "ts": datetime.fromtimestamp(sec, tz=UTC),
                "instance_id": self.instance_id,
                "service": self.service,
                "requests": b.requests,
                "errors_4xx": b.errors_4xx,
                "errors_5xx": b.errors_5xx,
                "latency_hist": json.dumps(histogram.to_json(b.hist)),
                "ws_connections": gauges.get("ws_connections", 0),
                "counters": json.dumps({**b.counters, **gauges}),
            })  # fmt: skip
        if seconds:
            self._last_emitted = max(seconds[-1], self._last_emitted or seconds[-1])
        if self._stopping and rows:
            # The second in progress is never emitted before, so a stopping
            # collect always has at least that row; flag the last one.
            last = json.loads(rows[-1]["counters"])
            rows[-1]["counters"] = json.dumps({**last, "stopped": 1})
        return rows

    def _sample_gauges(self) -> dict[str, int]:
        out = {}
        for name, read in self._gauges.items():
            try:
                out[name] = int(read())
            except Exception:  # a broken gauge must not stop metrics
                log.debug("gauge %s failed", name, exc_info=True)
        return out

    async def flush(self) -> int:
        """Write completed seconds; keep them for a retry if the database fails."""
        self._pending.extend(self.collect())
        overflow = len(self._pending) - MAX_PENDING_SECONDS
        if overflow > 0:
            del self._pending[:overflow]
            self.rows_dropped += overflow
            log.error("metrics: dropped %s unwritten seconds (database unavailable)", overflow)
        if not self._pending:
            return 0
        rows = self._pending
        try:
            async with get_sessionmaker()() as session:
                await session.execute(
                    text("""INSERT INTO metrics_per_second
                              (ts, instance_id, service, requests, errors_4xx, errors_5xx,
                               latency_hist, ws_connections, counters)
                            VALUES (:ts, :instance_id, :service, :requests, :errors_4xx,
                                    :errors_5xx,
                                    CAST(:latency_hist AS jsonb), :ws_connections,
                                    CAST(:counters AS jsonb))
                            ON CONFLICT (ts, instance_id) DO NOTHING"""),
                    rows,
                )
                await session.commit()
        except Exception:
            log.warning("metrics flush failed; %s seconds kept for retry", len(rows), exc_info=True)
            return 0
        self._pending = []
        return len(rows)
