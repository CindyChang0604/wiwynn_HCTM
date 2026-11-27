"""Gap fill: rebuild missed seat changes from ``seat_events`` (DESIGN.md Q4.2).

``seat_events`` is the durable, append-only history written in the same
transaction as each change (app/realtime/changes.py), so a client that missed
messages (disconnect, slow link, Redis blip) can ask for everything after the
last seq it applied instead of reloading the whole seat map.

Each rebuilt message is identical to the live one for the same seq (same
seat order: rows are read back in insertion order), so clients apply replayed
and live messages with one code path and de-duplicate by seq.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Beyond this many changes it is cheaper for the client to reload the seat map.
MAX_REPLAY = 1000


async def changes_since(
    session: AsyncSession, event_id: int, since_seq: int, upto_seq: int, limit: int = MAX_REPLAY
) -> list[dict]:
    """``seats`` messages with ``since_seq < seq <= upto_seq``, oldest first."""
    rows = (
        await session.execute(
            text("""SELECT seq, to_status, reason, array_agg(seat_id ORDER BY id) AS seat_ids,
                           floor(extract(epoch FROM min(created_at)) * 1000)::bigint AS at_ms
                    FROM seat_events
                    WHERE event_id = :e AND seq > :since AND seq <= :upto
                    GROUP BY seq, to_status, reason
                    ORDER BY seq
                    LIMIT :n"""),
            {"e": event_id, "since": since_seq, "upto": upto_seq, "n": limit},
        )
    ).all()
    return [
        {"type": "seats", "event_id": event_id, "seq": r.seq, "status": r.to_status,
         "seat_ids": list(r.seat_ids), "reason": r.reason, "changed_at_ms": r.at_ms}
        for r in rows
    ]  # fmt: skip


async def last_seq(session: AsyncSession, event_id: int) -> int:
    return (
        await session.execute(text("SELECT last_seq FROM events WHERE id = :id"), {"id": event_id})
    ).scalar_one()
