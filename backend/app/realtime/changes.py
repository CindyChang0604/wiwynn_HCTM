"""Record seat state changes for real-time push (DESIGN.md Q4.1).

Called INSIDE the business transaction that changes seats, so the change and
its outbox row commit (or roll back) together: a crash can never produce a
seat change without an event, or an event without the change
(transactional outbox, DESIGN.md Q2/Q4).

The change is written WITHOUT a sequence number. The outbox relay (one at a
time, app/realtime/relay.py) numbers committed changes per event and only
then publishes them, so clients still get consecutive seqs and can detect a
missed message by a gap.

Why not number it here: an earlier version incremented ``events.last_seq`` in
this transaction. That row lock is held until COMMIT, so every purchase of an
event waited for the one before it, including its commit's disk flush and any
delay of the API process before sending COMMIT. Load test A measured about
40 completed requests per second and 70 % timeouts with 3,000 buyers
(LOADTEST.md §8). Business transactions now touch no shared row.

Ordering is still safe: two changes to the same seat are serialised by that
seat's row lock, so the second one is inserted after the first committed and
gets a larger outbox id; the relay only sees the second once the first is
visible too, and numbers in id order. Changes to different seats commute.
"""

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# One statement: the outbox message and one history row per seat, linked by
# the outbox id. ``changed_at_ms`` is clock_timestamp() (not now(), which is
# the transaction's start): when the change was written, a few ms before its
# commit, for push-latency measurement (load test B, DQ-4.4). The same instant
# is stored in seat_events.created_at, so a replayed message is identical.
_RECORD = text("""
    WITH c AS (SELECT clock_timestamp() AS at),
    box AS (
        INSERT INTO outbox (event_id, topic, payload, created_at)
        SELECT CAST(:e AS bigint), 'seats',
               jsonb_build_object(
                   'type', 'seats', 'event_id', CAST(:e AS bigint),
                   'status', CAST(:to_s AS text), 'seat_ids', to_jsonb(CAST(:ids AS bigint[])),
                   'reason', CAST(:reason AS text),
                   'changed_at_ms', floor(extract(epoch FROM c.at) * 1000)::bigint),
               c.at
        FROM c
        RETURNING id, created_at
    )
    INSERT INTO seat_events (event_id, seat_id, from_status, to_status, order_id, reason,
                             created_at, outbox_id)
    SELECT CAST(:e AS bigint), unnest(CAST(:ids AS bigint[])),
           CAST(:from_s AS text), CAST(:to_s AS text), CAST(:order AS bigint),
           CAST(:reason AS text), box.created_at, box.id
    FROM box
""")


async def record_seat_changes(
    session: AsyncSession,
    event_id: int,
    seat_ids: Sequence[int],
    from_status: str | None,
    to_status: str,
    order_id: int | None,
    reason: str,
) -> None:
    """Append one change for ``seat_ids``; the relay numbers it after COMMIT."""
    await session.execute(
        _RECORD,
        {"e": event_id, "ids": list(seat_ids), "from_s": from_status, "to_s": to_status,
         "order": order_id, "reason": reason},
    )  # fmt: skip
