"""Starting a payment for an order."""

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import Principal
from app.core.context import get_request_id
from app.core.errors import AppError
from app.payments import provider


async def start_payment(
    session: AsyncSession, principal: Principal, order_id: int, outcome: str | None
) -> dict:
    order = (
        await session.execute(
            text("""SELECT id, user_id, status, total, hold_expires_at > now() AS holding
                    FROM orders WHERE id = :id FOR UPDATE"""),
            {"id": order_id},
        )
    ).first()
    if order is None or order.user_id != principal.id:
        raise AppError(404, "NOT_FOUND", "Order not found")
    if order.status != "pending_payment" or not order.holding:
        raise AppError(
            409, "INVALID_STATE", "Order cannot be paid",
            "Only unpaid orders whose seat hold has not expired can be paid.",
        )  # fmt: skip

    # At most one payment in flight per order: repeat calls return it.
    pending = (
        await session.execute(
            text("""SELECT provider_payment_id, status, amount FROM payments
                    WHERE order_id = :o AND status = 'pending' ORDER BY id DESC LIMIT 1"""),
            {"o": order_id},
        )
    ).first()
    if pending is not None:
        await session.commit()
        return {"payment_id": pending.provider_payment_id, "status": "pending",
                "amount": pending.amount, "pay_url": None}  # fmt: skip

    payment_id = f"pay_{uuid.uuid4().hex}"
    await session.execute(
        text("""INSERT INTO payments (order_id, provider_payment_id, amount, request_id)
                VALUES (:o, :p, :a, :rid)"""),
        {"o": order_id, "p": payment_id, "a": order.total, "rid": get_request_id()},
    )
    # Commit BEFORE calling the provider: its callback may arrive (and must
    # find this row) before our HTTP call even returns.
    await session.commit()
    try:
        pay_url = await provider.create_payment(payment_id, order_id, order.total, outcome)
    except AppError:
        await session.execute(
            text("""UPDATE payments SET status = 'failed', updated_at = now()
                    WHERE provider_payment_id = :p AND status = 'pending'"""),
            {"p": payment_id},
        )
        await session.commit()
        raise
    return {"payment_id": payment_id, "status": "pending", "amount": order.total,
            "pay_url": pay_url}  # fmt: skip
