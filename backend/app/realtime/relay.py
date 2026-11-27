"""Outbox relay: number committed seat changes and publish them to Redis
(DESIGN.md Q4.1).

Business transactions write ``outbox`` rows without a sequence number
(app/realtime/changes.py); this worker task, ONE at a time (a
transaction-scoped advisory lock; other workers skip the round), does two
steps, each its own transaction:

1. **Number**: take committed, unnumbered rows in ``id`` order, give each
   event's rows the next consecutive seqs (``events.last_seq``), write the
   seq into the message and its history rows, COMMIT. Only the relay touches
   ``events.last_seq``, so purchases never wait for each other on it.
2. **Publish**: send numbered, unpublished rows to Redis channel
   ``hctm:event:{event_id}`` in seq order, then mark them published.

Numbering is committed BEFORE publishing: a published seq always exists in
the database, so gap fill (``seat_events``) and reconnects agree with what
clients saw. A crash between the steps leaves numbered rows that the next
round publishes. Delivery is at-least-once: a crash between publishing and
marking republishes the same seqs; clients drop any seq they already have.
"""

import json
import logging

from sqlalchemy import text

from app.core.db import get_sessionmaker
from app.core.redis import get_redis
from app.monitoring import runtime

log = logging.getLogger("relay")

BATCH = 500
RELAY_LOCK = "hashtext('outbox-relay')"


def channel(event_id: int) -> str:
    return f"hctm:event:{event_id}"


_NUMBER = text("""
    WITH pending AS (
        SELECT id, event_id FROM outbox WHERE seq IS NULL ORDER BY id LIMIT :n FOR UPDATE
    ),
    numbered AS (
        SELECT id, event_id,
               row_number() OVER (PARTITION BY event_id ORDER BY id) AS rn,
               count(*) OVER (PARTITION BY event_id) AS cnt
        FROM pending
    ),
    bump AS (
        UPDATE events e SET last_seq = e.last_seq + c.cnt
        FROM (SELECT DISTINCT event_id, cnt FROM numbered) c
        WHERE e.id = c.event_id
        RETURNING e.id AS event_id, e.last_seq - c.cnt AS base
    ),
    assigned AS (
        UPDATE outbox o
        SET seq = b.base + n.rn,
            payload = o.payload || jsonb_build_object('seq', b.base + n.rn)
        FROM numbered n JOIN bump b ON b.event_id = n.event_id
        WHERE o.id = n.id
        RETURNING o.id, o.seq
    ),
    hist AS (
        UPDATE seat_events s SET seq = a.seq FROM assigned a
        WHERE s.outbox_id = a.id AND s.seq IS NULL
    ),
    -- The event was deleted before its change was numbered: nobody can
    -- watch it any more, so retire the message instead of retrying forever.
    orphans AS (
        UPDATE outbox o SET published_at = now()
        FROM pending p
        WHERE o.id = p.id AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id = p.event_id)
    )
    SELECT count(*) FROM assigned
""")


async def _lead(session) -> bool:
    return (
        await session.execute(text(f"SELECT pg_try_advisory_xact_lock({RELAY_LOCK})"))
    ).scalar_one()


async def number_once() -> int:
    """Step 1: number one batch of committed changes. Returns how many."""
    async with get_sessionmaker()() as session:
        if not await _lead(session):  # another worker is relaying right now
            return 0
        n = (await session.execute(_NUMBER, {"n": BATCH})).scalar_one()
        await session.commit()
        return n


async def publish_once() -> int:
    """Step 2: publish one batch of numbered changes. Returns how many."""
    async with get_sessionmaker()() as session:
        if not await _lead(session):
            return 0
        rows = (
            await session.execute(
                text("""SELECT id, event_id, payload FROM outbox
                        WHERE published_at IS NULL AND seq IS NOT NULL
                        ORDER BY event_id, seq LIMIT :n"""),
                {"n": BATCH},
            )
        ).all()
        if not rows:
            return 0
        published: list[int] = []
        try:
            pipe = get_redis().pipeline(transaction=False)
            for r in rows:
                pipe.publish(channel(r.event_id), json.dumps(r.payload, separators=(",", ":")))
            await pipe.execute()
            published = [r.id for r in rows]
        except Exception:
            # Nothing marked: the whole batch is retried next round (clients
            # de-duplicate by seq if part of it did reach Redis).
            log.warning("outbox relay: Redis publish failed; will retry", exc_info=True)
            await session.rollback()
            return 0
        await session.execute(
            text("UPDATE outbox SET published_at = now() WHERE id = ANY(:ids)"),
            {"ids": published},
        )
        await session.commit()
        runtime.incr("outbox_published", len(published))
        return len(published)


async def relay_once() -> int:
    """Number, then publish, one batch. Returns how many rows were published."""
    await number_once()
    return await publish_once()


async def relay_outbox() -> None:
    """Worker task: drain the outbox (several batches if there is a backlog)."""
    while True:
        numbered = await number_once()
        published = await publish_once()
        if numbered < BATCH and published < BATCH:
            return


async def publish_transient(event_id: int, message: dict) -> None:
    """Best-effort message that needs no ordering or durability (import progress)."""
    try:
        await get_redis().publish(channel(event_id), json.dumps(message, separators=(",", ":")))
    except Exception:
        log.debug("transient publish failed", exc_info=True)
