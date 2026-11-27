"""Payment reconciliation: close the "charged, but we never heard" window (DESIGN.md Q2.2).

The most dangerous partial failure is the provider having taken the money
while our database still says ``pending`` (API down when the callback came,
callback retries exhausted, a crash mid-callback). Left alone, the hold
expires, the seats are sold to someone else, and the buyer has paid for
nothing.

Every few seconds this worker task asks the provider about payments still
``pending`` after ``PAYMENT_RECONCILE_AFTER_SECONDS`` and applies the answer
through the SAME idempotent function as the callback
(``apply_payment_result``), so a callback and a reconciliation racing each
other are harmless: whichever locks the payment row second sees it is no
longer pending and does nothing.

* provider says succeeded -> order paid (or, if the hold already expired,
  ``needs_refund`` -- the same rule as a late callback)
* provider says failed    -> payment failed; the buyer may retry
* provider says pending   -> ask again next round
* provider has no record  -> after ``PAYMENT_UNKNOWN_FAIL_SECONDS`` the attempt
  is marked failed (no record means no charge)
* provider unreachable    -> ask again next round
"""

import logging

from sqlalchemy import text

from app.core.config import get_settings
from app.core.context import use_request_id
from app.core.db import get_sessionmaker
from app.core.errors import AppError
from app.monitoring import runtime
from app.orders.service import apply_payment_result
from app.payments import provider

log = logging.getLogger("payments.reconcile")

BATCH = 100


async def reconcile_payments() -> dict[str, int]:
    """One round. Returns counts per outcome (for tests and logs)."""
    s = get_settings()
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                text("""SELECT provider_payment_id, order_id, request_id,
                               created_at < now() - make_interval(secs => :unknown) AS old
                        FROM payments
                        WHERE status = 'pending'
                          AND created_at < now() - make_interval(secs => :after)
                        ORDER BY id LIMIT :n"""),
                {"after": s.payment_reconcile_after_seconds,
                 "unknown": s.payment_unknown_fail_seconds, "n": BATCH},
            )
        ).all()  # fmt: skip
    counts: dict[str, int] = {}
    for row in rows:
        with use_request_id(row.request_id):  # the request that started the payment
            outcome = await _reconcile_one(row.provider_payment_id, row.order_id, row.old)
        counts[outcome] = counts.get(outcome, 0) + 1
        runtime.incr(f"reconcile_{outcome}")
    if rows:
        log.info("payment reconciliation: %s", counts)
    return counts


async def _reconcile_one(payment_id: str, order_id: int, old: bool) -> str:
    try:
        info = await provider.get_payment(payment_id)
    except AppError:
        return "unreachable"
    async with get_sessionmaker()() as session:
        if info is None:
            if not old:
                return "unknown"
            await session.execute(
                text("""UPDATE payments SET status = 'failed', updated_at = now()
                        WHERE provider_payment_id = :p AND status = 'pending'"""),
                {"p": payment_id},
            )
            await session.commit()
            log.warning("payment %s unknown to the provider; marked failed", payment_id)
            return "unknown_failed"
        if info["status"] not in ("succeeded", "failed"):
            return "still_pending"
        try:
            result = await apply_payment_result(
                session, payment_id, order_id, info["status"] == "succeeded", info["amount"]
            )
        except AppError as exc:  # e.g. amount mismatch: needs a human
            await session.rollback()
            log.error("payment %s cannot be reconciled: %s", payment_id, exc.detail)
            return "error"
    if result != "duplicate":
        log.warning("payment %s reconciled without a callback: %s", payment_id, result)
    return result
