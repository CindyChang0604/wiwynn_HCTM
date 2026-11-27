"""Outbox relay: publish committed seat changes to Redis (DESIGN.md Q4.1).

Business transactions write ``outbox`` rows; this worker task moves them to
Redis channel ``hctm:event:{event_id}``, from which every API replica fans
them out to its own WebSocket clients.

Order: rows are published in ``id`` order by ONE relay at a time (a
transaction-scoped advisory lock; other workers skip the round). Within an
event, ``id`` order equals ``seq`` order, because both are assigned while the
transaction holds the event row lock (see app/realtime/changes.py).

Delivery is at-least-once: a row is marked published only after Redis
accepted it, in the same transaction that locked it. A crash between the two
republishes the row on the next round; clients drop any seq they already have.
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


async def relay_once() -> int:
    """Publish one batch. Returns how many rows were published."""
    async with get_sessionmaker()() as session:
        leader = (
            await session.execute(text(f"SELECT pg_try_advisory_xact_lock({RELAY_LOCK})"))
        ).scalar_one()
        if not leader:  # another worker is relaying right now
            return 0
        rows = (
            await session.execute(
                text("""SELECT id, event_id, payload FROM outbox
                        WHERE published_at IS NULL ORDER BY id LIMIT :n"""),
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


async def relay_outbox() -> None:
    """Worker task: drain the outbox (several batches if there is a backlog)."""
    while await relay_once() == BATCH:
        pass


async def publish_transient(event_id: int, message: dict) -> None:
    """Best-effort message that needs no ordering or durability (import progress)."""
    try:
        await get_redis().publish(channel(event_id), json.dumps(message, separators=(",", ":")))
    except Exception:
        log.debug("transient publish failed", exc_info=True)
