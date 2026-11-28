"""Order placement, seat holds, payment results, expiry and cancellation.

How "never sell a seat twice" is guaranteed (DESIGN.md Q1). Three layers,
any one of which alone prevents a double sale:

1. Row locks. A purchase locks the requested seat rows (``FOR UPDATE``, in id
   order so two buyers never deadlock) and re-checks ``status = 'available'``
   AFTER acquiring the lock. Zone allocation picks seats INSIDE the database
   with ``FOR UPDATE SKIP LOCKED``.
2. Conditional state transitions. Every order/seat change is an UPDATE with
   the expected old status in its WHERE clause; zero affected rows means
   someone else got there first.
3. A partial unique index ``order_items_active_seat_uq`` (seat_id WHERE
   is_active): the database rejects a second active order line for a seat
   even if layers 1-2 had a bug.

Lock order in every transaction: purchase-quota advisory lock -> order row
-> seat rows (ascending id). A consistent order means no deadlock cycle.
Seat-change events take no lock at all here: the outbox relay numbers them
after COMMIT (app/realtime/changes.py), so purchases of one event do not
queue behind each other.
"""

import logging
from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import Principal
from app.core.config import get_settings
from app.core.context import get_request_id, use_request_id
from app.core.errors import AppError
from app.monitoring import runtime
from app.orders.pricing import totals
from app.realtime.changes import record_seat_changes
from app.schemas.orders import OrderCreate

log = logging.getLogger("orders")

ACTIVE = ("pending_payment", "paid")


# --------------------------------------------------------------------- reads
async def load_order(session: AsyncSession, order_id: int) -> dict | None:
    order = (
        await session.execute(
            text("""SELECT o.id, o.event_id, e.title AS event_title, o.user_id, o.status,
                           o.quantity, o.subtotal, o.service_fee, o.total, o.hold_expires_at,
                           o.created_at, o.paid_at, o.closed_at
                    FROM orders o JOIN events e ON e.id = o.event_id WHERE o.id = :id"""),
            {"id": order_id},
        )
    ).first()
    if order is None:
        return None
    items = (
        await session.execute(
            text("""SELECT i.seat_id, i.zone_code, s.row_label, s.seat_number, i.unit_price
                    FROM order_items i JOIN seats s ON s.id = i.seat_id
                    WHERE i.order_id = :id ORDER BY i.seat_id"""),
            {"id": order_id},
        )
    ).all()
    payments = (
        await session.execute(
            text("""SELECT provider_payment_id AS payment_id, status, amount, needs_refund,
                           created_at
                    FROM payments WHERE order_id = :id ORDER BY id"""),
            {"id": order_id},
        )
    ).all()
    d = dict(order._mapping)
    d["items"] = [dict(r._mapping) for r in items]
    d["payments"] = [dict(r._mapping) for r in payments]
    return d


async def get_order(session: AsyncSession, principal: Principal, order_id: int) -> dict:
    order = await load_order(session, order_id)
    if order is None or not (principal.is_admin or order["user_id"] == principal.id):
        raise AppError(404, "NOT_FOUND", "Order not found")
    return order


# --------------------------------------------------------------- placement
async def place_order(
    session: AsyncSession, principal: Principal, event_id: int, body: OrderCreate
) -> int:
    """Hold seats and create a pending order in ONE transaction.

    Does not commit: the caller commits after recording the idempotent
    response in the same transaction. Returns the new order id.
    """
    s = get_settings()
    n = body.count

    event = (
        await session.execute(
            text("""SELECT status,
                           (sale_start_at <= now() AND now() < sale_end_at) AS on_sale
                    FROM events WHERE id = :id"""),
            {"id": event_id},
        )
    ).first()
    if event is None or event.status != "published":
        raise AppError(404, "NOT_FOUND", "Event not found")
    if not event.on_sale:  # judged by the database clock, like every time rule
        raise AppError(409, "NOT_ON_SALE", "Tickets are not on sale now")

    # ===== PROTECTION START: purchase limit (DESIGN.md Q3.2) ==================
    # Serialise this user's purchases for this event for the rest of the
    # transaction; the count below and the INSERT further down are therefore
    # one atomic step. Two concurrent requests with different idempotency keys
    # queue here instead of both seeing "0 tickets so far".
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('quota'), hashtext(:k))"),
        {"k": f"{principal.id}:{event_id}"},
    )
    held = (
        await session.execute(
            text("""SELECT COALESCE(sum(quantity), 0) FROM orders
                    WHERE user_id = :u AND event_id = :e
                      AND status IN ('pending_payment', 'paid')"""),
            {"u": principal.id, "e": event_id},
        )
    ).scalar_one()
    limit = s.max_tickets_per_user_per_event
    if held + n > limit:
        raise AppError(
            409, "PURCHASE_LIMIT_EXCEEDED", "Purchase limit exceeded",
            f"You already hold {held} ticket(s) for this event; the limit is {limit}.",
        )  # fmt: skip

    # ===== PROTECTION START: seat ownership (DESIGN.md Q1.1) ==================
    if body.seat_ids is not None:
        # Lock the requested seats in ascending id order (deadlock-free), then
        # check availability on the LOCKED, current row versions.
        seats = (
            await session.execute(
                text("""SELECT s.id, s.zone_code, s.status, z.price
                        FROM seats s JOIN zones z ON z.id = s.zone_id
                        WHERE s.event_id = :e AND s.id = ANY(:ids)
                        ORDER BY s.id
                        FOR UPDATE OF s"""),
                {"e": event_id, "ids": body.seat_ids},
            )
        ).all()
        if len(seats) != n:
            missing = sorted(set(body.seat_ids) - {r.id for r in seats})
            raise AppError(
                422, "VALIDATION_ERROR", "Unknown seats",
                "Some seats do not belong to this event.",
                [{"seat_id": m, "reason": "not found"} for m in missing],
            )  # fmt: skip
        taken = [r for r in seats if r.status != "available"]
        if taken:
            raise AppError(
                409, "SEAT_UNAVAILABLE", "Seat unavailable",
                f"{len(taken)} of the requested seats are no longer available.",
                [{"seat_id": r.id, "reason": r.status} for r in taken],
            )  # fmt: skip
    else:
        # Allocation happens INSIDE the database (DESIGN.md Q3.3): candidates
        # are locked as they are chosen, and rows another buyer has locked are
        # skipped rather than waited on, so concurrent buyers get different
        # seats and never block each other.
        seats = (
            await session.execute(
                text("""SELECT s.id, s.zone_code, s.status, z.price
                        FROM seats s JOIN zones z ON z.id = s.zone_id
                        WHERE s.event_id = :e AND s.zone_code = :z AND s.status = 'available'
                        ORDER BY s.row_label, s.seat_number, s.id
                        LIMIT :n
                        FOR UPDATE OF s SKIP LOCKED"""),
                {"e": event_id, "z": body.zone_code, "n": n},
            )
        ).all()
        if len(seats) < n:
            raise AppError(
                409, "INSUFFICIENT_SEATS", "Not enough seats",
                f"Only {len(seats)} seat(s) available in zone {body.zone_code} right now.",
            )  # fmt: skip

    subtotal, fee, total = totals([r.price for r in seats])
    order_id = (
        await session.execute(
            text("""INSERT INTO orders (user_id, event_id, status, quantity, subtotal,
                                        service_fee, total, hold_expires_at, request_id)
                    VALUES (:u, :e, 'pending_payment', :n, :sub, :fee, :tot,
                            now() + make_interval(secs => :hold), :rid)
                    RETURNING id"""),
            {
                "u": principal.id,
                "e": event_id,
                "n": n,
                "sub": subtotal,
                "fee": fee,
                "tot": total,
                "hold": s.seat_hold_seconds,
                "rid": get_request_id(),
            },
        )  # fmt: skip
    ).scalar_one()
    try:
        await session.execute(
            text("""INSERT INTO order_items (order_id, event_id, seat_id, zone_code, unit_price)
                    VALUES (:o, :e, :seat, :z, :p)"""),
            [{"o": order_id, "e": event_id, "seat": r.id, "z": r.zone_code, "p": r.price}
             for r in seats],
        )  # fmt: skip
    except IntegrityError as exc:
        # Layer 3: unreachable while layers 1-2 hold; turns a bug into a 409.
        raise AppError(409, "SEAT_UNAVAILABLE", "Seat unavailable") from exc
    ids = [r.id for r in seats]
    await session.execute(
        text("""UPDATE seats SET status = 'held', order_id = :o, updated_at = now()
                WHERE id = ANY(:ids) AND status = 'available'"""),
        {"o": order_id, "ids": ids},
    )
    await record_seat_changes(session, event_id, ids, "available", "held", order_id, "hold")
    # ===== PROTECTION END: released when the caller commits ===================
    return order_id


# ------------------------------------------------------------ seat release
async def _release(
    session: AsyncSession, order_ids: Sequence[int], new_status: str, reason: str
) -> None:
    """Free the seats of orders that were just closed (same transaction)."""
    if not order_ids:
        return
    await session.execute(
        text("UPDATE order_items SET is_active = false WHERE order_id = ANY(:ids)"),
        {"ids": list(order_ids)},
    )
    freed = (
        await session.execute(
            text("""UPDATE seats SET status = 'available', order_id = NULL, updated_at = now()
                    WHERE order_id = ANY(:ids) AND status = 'held'
                    RETURNING id, event_id, order_id"""),
            {"ids": list(order_ids)},
        )
    ).all()
    by_order: dict[tuple[int, int], list[int]] = {}
    for r in freed:
        by_order.setdefault((r.event_id, r.order_id), []).append(r.id)
    for (event_id, order_id), seat_ids in sorted(by_order.items()):
        await record_seat_changes(
            session, event_id, sorted(seat_ids), "held", "available", order_id, reason
        )


async def expire_holds(batch: int = 500) -> int:
    """Worker task: expire unpaid orders past their hold time (DESIGN.md Q2.3, Q2.4).

    Safe to run in several workers at once: rows are claimed with
    SKIP LOCKED, and the UPDATE only fires while status is still
    'pending_payment'. A payment callback racing with this either commits
    first (order paid, nothing to expire) or waits for our row lock and then
    finds the order already expired (late payment -> refund).
    """
    from app.core.db import get_sessionmaker

    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                text("""WITH due AS (
                            SELECT id FROM orders
                            WHERE status = 'pending_payment' AND hold_expires_at <= now()
                            ORDER BY hold_expires_at
                            LIMIT :batch
                            FOR UPDATE SKIP LOCKED)
                        UPDATE orders o
                        SET status = 'expired', closed_at = now(), updated_at = now()
                        FROM due
                        WHERE o.id = due.id AND o.status = 'pending_payment'
                        RETURNING o.id, o.request_id"""),
                {"batch": batch},
            )
        ).all()
        expired = [r.id for r in rows]
        await _release(session, sorted(expired), "expired", "expired")
        await session.commit()
    for r in rows:  # one line per order, under the request id that placed it (F6-02)
        with use_request_id(r.request_id):
            log.info("order %s expired: hold ran out before payment; seats released", r.id)
    runtime.incr("holds_expired", len(expired))
    return len(expired)


async def cancel_order(session: AsyncSession, principal: Principal, order_id: int) -> dict:
    order = (
        await session.execute(
            text("SELECT id, user_id, status FROM orders WHERE id = :id FOR UPDATE"),
            {"id": order_id},
        )
    ).first()
    if order is None or not (principal.is_admin or order.user_id == principal.id):
        raise AppError(404, "NOT_FOUND", "Order not found")
    if order.status != "pending_payment":
        raise AppError(
            409, "INVALID_STATE", "Order cannot be cancelled",
            f"Only unpaid orders can be cancelled; this order is {order.status}.",
        )  # fmt: skip
    await session.execute(
        text("""UPDATE orders SET status = 'cancelled', closed_at = now(), updated_at = now()
                WHERE id = :id AND status = 'pending_payment'"""),
        {"id": order_id},
    )
    await _release(session, [order_id], "cancelled", "cancelled")
    await session.commit()
    return await get_order(session, principal, order_id)


# ---------------------------------------------------------- payment result
async def apply_payment_result(
    session: AsyncSession, payment_id: str, order_id: int, succeeded: bool, amount: int
) -> str:
    """Apply a provider callback. Idempotent: duplicates and replays are no-ops.

    Returns what happened: "paid", "failed", "duplicate" or "refund".
    """
    payment = (
        await session.execute(
            text("""SELECT id, order_id, status, amount FROM payments
                    WHERE provider_payment_id = :p FOR UPDATE"""),
            {"p": payment_id},
        )
    ).first()
    if payment is None or payment.order_id != order_id:
        raise AppError(404, "NOT_FOUND", "Unknown payment")
    if payment.status != "pending":
        await session.rollback()
        return "duplicate"
    if amount != payment.amount:
        raise AppError(422, "VALIDATION_ERROR", "Amount does not match the payment")

    if not succeeded:
        # The order stays pending: the buyer may retry until the hold expires.
        await session.execute(
            text("""UPDATE payments SET status = 'failed', callback_received_at = now(),
                                        updated_at = now() WHERE id = :id"""),
            {"id": payment.id},
        )
        await session.commit()
        return "failed"

    # Conditional: only a still-pending order becomes paid. If the expiry
    # worker got the row first, this matches nothing (DESIGN.md Q1.2).
    paid = (
        await session.execute(
            text("""UPDATE orders SET status = 'paid', paid_at = now(), updated_at = now()
                    WHERE id = :id AND status = 'pending_payment'
                    RETURNING event_id"""),
            {"id": order_id},
        )
    ).first()
    if paid is None:
        await session.execute(
            text("""UPDATE payments SET status = 'succeeded', needs_refund = true,
                                        callback_received_at = now(), updated_at = now()
                    WHERE id = :id"""),
            {"id": payment.id},
        )
        await session.commit()
        log.warning("payment %s succeeded for closed order %s: refund needed", payment_id, order_id)
        return "refund"

    sold = (
        (
            await session.execute(
                text("""UPDATE seats SET status = 'sold', updated_at = now()
                    WHERE order_id = :o AND status = 'held' RETURNING id"""),
                {"o": order_id},
            )
        )
        .scalars()
        .all()
    )
    await session.execute(
        text("""UPDATE payments SET status = 'succeeded', callback_received_at = now(),
                                    updated_at = now() WHERE id = :id"""),
        {"id": payment.id},
    )
    await record_seat_changes(
        session, paid.event_id, sorted(sold), "held", "sold", order_id, "paid"
    )
    await session.commit()
    return "paid"
