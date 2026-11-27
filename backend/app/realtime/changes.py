"""Record seat state changes for real-time push (used from Phase 4; relayed in Phase 5).

Called INSIDE the business transaction that changes seats, so the change,
its sequence number and its outbox row commit (or roll back) together:
a crash can never produce a seat change without an event, or an event
without the change (transactional outbox, DESIGN.md Q2/Q4).

Ordering: ``events.last_seq`` is incremented with an UPDATE, which takes the
event row's lock until commit. Seat-changing transactions of one event
therefore get consecutive sequence numbers in commit order, and clients can
detect a missed event by a gap. This row is acquired LAST in every
transaction (after seat locks), which keeps lock ordering acyclic.
"""

import json
from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def record_seat_changes(
    session: AsyncSession,
    event_id: int,
    seat_ids: Sequence[int],
    from_status: str | None,
    to_status: str,
    order_id: int | None,
    reason: str,
) -> int:
    """Append one ordered change for ``seat_ids`` and return its sequence number."""
    seq = (
        await session.execute(
            text("UPDATE events SET last_seq = last_seq + 1 WHERE id = :id RETURNING last_seq"),
            {"id": event_id},
        )
    ).scalar_one()
    ids = list(seat_ids)
    await session.execute(
        text("""INSERT INTO seat_events (event_id, seq, seat_id, from_status, to_status,
                                         order_id, reason)
                SELECT :e, :seq, unnest(CAST(:ids AS bigint[])),
                       :from_s, :to_s, :order, :reason"""),
        {"e": event_id, "seq": seq, "ids": ids, "from_s": from_status, "to_s": to_status,
         "order": order_id, "reason": reason},
    )  # fmt: skip
    payload = {
        "type": "seats",
        "event_id": event_id,
        "seq": seq,
        "status": to_status,
        "seat_ids": ids,
        "reason": reason,
    }
    await session.execute(
        text("""INSERT INTO outbox (event_id, seq, topic, payload)
                VALUES (:e, :seq, 'seats', CAST(:p AS jsonb))"""),
        {"e": event_id, "seq": seq, "p": json.dumps(payload)},
    )
    return seq
