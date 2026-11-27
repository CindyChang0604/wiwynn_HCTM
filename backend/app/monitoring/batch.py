"""Batched, bounded, non-blocking writes to PostgreSQL (F4-02).

Request handlers never wait for the database to store a log line: ``add``
appends to an in-memory queue and returns immediately. A background task
writes the queue with ``COPY`` (one round trip for up to ``BATCH_MAX_SIZE``
rows) every ``BATCH_FLUSH_INTERVAL_MS``, or as soon as a full batch is waiting.

Queue full (``BATCH_QUEUE_MAX``): the NEW record is dropped and counted in
``dropped``; it is exported as a metric, so lost log lines are visible
rather than silent. Dropping log lines is preferred over blocking requests
or growing memory without limit: logs are diagnostics, not business data.

Database error: the batch is put back at the head of the queue (order kept)
and retried on the next tick; if the queue filled up meanwhile, the overflow
is dropped and counted.
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Sequence

from app.core.db import get_engine

log = logging.getLogger("batch")


class BatchWriter:
    def __init__(
        self,
        table: str,
        columns: Sequence[str],
        *,
        max_queue: int,
        max_batch: int,
        interval_s: float,
    ) -> None:
        self.table = table
        self.columns = list(columns)
        self.max_queue = max_queue
        self.max_batch = max_batch
        self.interval_s = interval_s
        self._queue: deque[tuple] = deque()
        self._full_batch = asyncio.Event()
        self.dropped = 0
        self.written = 0
        self.failures = 0

    def __len__(self) -> int:
        return len(self._queue)

    def add(self, record: tuple) -> bool:
        """Queue one row (values in ``columns`` order). Never blocks."""
        if len(self._queue) >= self.max_queue:
            self.dropped += 1
            return False
        self._queue.append(record)
        if len(self._queue) >= self.max_batch:
            self._full_batch.set()
        return True

    async def flush(self) -> int:
        """Write everything queued right now, in batches. Returns rows written."""
        total = 0
        while self._queue:
            n = min(self.max_batch, len(self._queue))
            batch = [self._queue.popleft() for _ in range(n)]
            try:
                await self._copy(batch)
            except Exception:
                self.failures += 1
                self._requeue(batch)
                log.warning("batch write to %s failed; %s rows kept for retry", self.table,
                            len(batch), exc_info=True)  # fmt: skip
                break
            total += n
            self.written += n
        if len(self._queue) < self.max_batch:
            self._full_batch.clear()
        return total

    def _requeue(self, batch: list[tuple]) -> None:
        room = self.max_queue - len(self._queue)
        keep = batch[:room] if room > 0 else []
        self.dropped += len(batch) - len(keep)
        self._queue.extendleft(reversed(keep))

    async def _copy(self, batch: list[tuple]) -> None:
        async with get_engine().connect() as conn:
            raw = await conn.get_raw_connection()
            await raw.driver_connection.copy_records_to_table(
                self.table, records=batch, columns=self.columns
            )

    async def run(self, stop: asyncio.Event) -> None:
        """Background loop: flush every interval, or early when a batch is full."""
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._full_batch.wait(), timeout=self.interval_s)
            await self.flush()
        await self.flush()  # drain on shutdown
