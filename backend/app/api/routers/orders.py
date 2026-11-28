"""Orders: place (with seat hold), list, view, cancel, pay; provider callback (F3)."""

import asyncio
import contextlib
from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.realtime import get_hub
from app.auth.deps import CanCreate
from app.auth.service import Principal
from app.core.db import get_session
from app.core.errors import PROBLEM_JSON, AppError, problem_body
from app.core.pagination import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    Page,
    decode_cursor,
    encode_cursor,
    fingerprint,
)
from app.core.redis import get_redis
from app.monitoring import runtime
from app.orders import idempotency, service
from app.orders.idempotency import Replay
from app.payments import provider
from app.payments.service import start_payment
from app.realtime.hub import ORDER_CHANNEL
from app.schemas.orders import (
    OrderCreate,
    OrderOut,
    OrderStatus,
    PaymentCallback,
    PaymentCreate,
    PaymentStarted,
)

MAX_WAIT_SECONDS = 10

router = APIRouter(tags=["orders"])


def _replay(r: Replay) -> JSONResponse:
    media = PROBLEM_JSON if r.status >= 400 else "application/json"
    return JSONResponse(
        r.body, status_code=r.status, media_type=media, headers={"Idempotent-Replayed": "true"}
    )


@router.post(
    "/events/{event_id}/orders",
    status_code=201,
    response_model=OrderOut,
    summary="Place an order: hold 1-4 seats until payment (requires Idempotency-Key)",
    responses={
        201: {"description": "Seats held; pay before `hold_expires_at`"},
        409: {"description": "`SEAT_UNAVAILABLE`, `INSUFFICIENT_SEATS`, "
                             "`PURCHASE_LIMIT_EXCEEDED`, `NOT_ON_SALE` or "
                             "`IDEMPOTENCY_IN_PROGRESS` (retry after `Retry-After`)"},
        422: {"description": "Invalid body, or `IDEMPOTENCY_KEY_REUSED` with a different body"},
        428: {"description": "Idempotency-Key header missing"},
    },
)  # fmt: skip
async def create_order(
    event_id: int,
    body: OrderCreate,
    idempotency_key: str | None = Header(
        None,
        alias="Idempotency-Key",
        description="A unique value (e.g. UUID) per purchase attempt; reuse it when retrying.",
    ),
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    """Retrying with the same key never creates a second order: a finished
    request is replayed (header `Idempotent-Replayed: true`), a request still
    running answers 409 with `Retry-After`."""
    key = idempotency.validate_key(idempotency_key)
    req_hash = idempotency.request_hash(
        "POST", f"/events/{event_id}/orders", body.model_dump(exclude_none=True)
    )
    began = await idempotency.begin(principal.id, key, req_hash)
    if isinstance(began, Replay):
        return _replay(began)
    claim = began
    try:
        order_id = await service.place_order(session, principal, event_id, body)
        order = await service.load_order(session, order_id)
        payload = OrderOut.model_validate(order).model_dump(mode="json")
        await idempotency.complete_in_tx(session, claim, 201, payload)
        await session.commit()  # order, seat holds and stored response: one commit
    except AppError as exc:
        await session.rollback()
        # A business outcome is final: a retry with this key gets the same answer.
        await idempotency.complete(
            claim, exc.status, problem_body(exc.status, exc.code, exc.title, exc.detail, exc.errors)
        )
        raise
    except idempotency.Abandoned as exc:
        await session.rollback()
        raise AppError(
            409, "IDEMPOTENCY_IN_PROGRESS", "Request superseded",
            "A retry with the same key took over this request.",
        ) from exc  # fmt: skip
    except Exception:
        await session.rollback()
        await idempotency.release(claim)  # unexpected: let the client retry
        raise
    runtime.incr("orders_created")
    runtime.incr("tickets_held", body.count)
    return JSONResponse(
        payload, status_code=201, headers={"Location": f"/api/v1/orders/{order_id}"}
    )


@router.get("/orders", response_model=Page[OrderOut], summary="My orders (admins: scope=all)")
async def list_orders(
    scope: str = Query("mine", pattern="^(mine|all)$"),
    event_id: int | None = None,
    status: OrderStatus | None = None,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, max_length=2048),
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    if scope == "all" and not principal.is_admin:
        raise AppError(403, "FORBIDDEN", "Forbidden", "Only admins can list every order.")
    fp = fingerprint(scope=scope, event_id=event_id, status=status, me=principal.id)
    after = decode_cursor(cursor, fp)
    where, params = ["TRUE"], {"limit": limit + 1}
    if scope == "mine":
        where.append("user_id = :me")
        params["me"] = principal.id
    if event_id is not None:
        where.append("event_id = :event_id")
        params["event_id"] = event_id
    if status is not None:
        where.append("status = :status")
        params["status"] = status
    if after is not None:
        try:
            params["after_t"] = datetime.fromisoformat(after[0])
            params["after_id"] = int(after[1])
        except (ValueError, TypeError, IndexError) as exc:
            raise AppError(422, "INVALID_CURSOR", "Invalid cursor") from exc
        where.append("(created_at, id) < (:after_t, :after_id)")
    ids = (
        await session.execute(
            text(f"SELECT id, created_at FROM orders WHERE {' AND '.join(where)} "
                 "ORDER BY created_at DESC, id DESC LIMIT :limit"),
            params,
        )
    ).all()  # fmt: skip
    has_more = len(ids) > limit
    ids = ids[:limit]
    items = [await service.load_order(session, r.id) for r in ids]
    next_cursor = (
        encode_cursor([ids[-1].created_at.isoformat(), ids[-1].id], fp) if has_more else None
    )
    return Page[OrderOut](items=items, next_cursor=next_cursor, has_more=has_more)


def _awaiting_result(order: dict) -> bool:
    return order["status"] == "pending_payment" and any(
        p["status"] == "pending" for p in order["payments"]
    )


@router.get("/orders/{order_id}", response_model=OrderOut, summary="Order detail and status")
async def get_order(
    order_id: int,
    request: Request,
    wait: float = Query(
        0,
        ge=0,
        le=MAX_WAIT_SECONDS,
        description="Long poll: if a payment is still pending, answer as soon as its "
        "result is applied, or after this many seconds, whichever comes first.",
    ),  # fmt: skip
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    """With `wait`, the checkout page needs one request per payment instead of
    polling every half second (LOADTEST.md §8.14). The request holds no database
    connection while it waits."""
    if not wait:
        return await service.get_order(session, principal, order_id)
    hub = get_hub(request)
    await hub.start()
    with hub.watch_order(order_id) as changed:  # before the read: no missed wake-up
        order = await service.get_order(session, principal, order_id)
        if not _awaiting_result(order):
            return order
        await session.commit()  # hand the connection back while waiting
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), timeout=wait)
    return await service.get_order(session, principal, order_id)


@router.post(
    "/orders/{order_id}/cancel",
    response_model=OrderOut,
    summary="Cancel an unpaid order and release its seats",
    responses={409: {"description": "Order is already paid, cancelled or expired"}},
)
async def cancel_order(
    order_id: int,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    return await service.cancel_order(session, principal, order_id)


@router.post(
    "/orders/{order_id}/payments",
    response_model=PaymentStarted,
    summary="Start paying an order through the mock provider",
    responses={
        409: {"description": "Order not payable (paid, closed, or hold expired)"},
        503: {"description": "Payment provider unavailable"},
    },
)
async def pay_order(
    order_id: int,
    body: PaymentCreate | None = None,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    """The result arrives later through the provider's callback; ask
    `GET /orders/{id}?wait=10` (answers as soon as it is applied) for `paid`. A failed payment
    leaves the order unpaid, so the buyer can try again before the hold expires."""
    return await start_payment(session, principal, order_id, body.outcome if body else None)


@router.post(
    "/payments/callback",
    summary="Payment result from the provider (HMAC-signed; not for users)",
    responses={401: {"description": "Bad or missing `X-Payment-Signature`"}},
)
async def payment_callback(
    request: Request,
    x_payment_signature: str | None = Header(None, alias="X-Payment-Signature"),
    session: AsyncSession = Depends(get_session),
):
    """Authenticated by `X-Payment-Signature: sha256=<HMAC-SHA256(secret, raw body)>`
    instead of a user token. Idempotent: duplicates are acknowledged and ignored."""
    raw = await request.body()
    provider.verify(raw, x_payment_signature)
    cb = PaymentCallback.model_validate_json(raw)
    outcome = await service.apply_payment_result(
        session, cb.payment_id, cb.order_id, cb.status == "succeeded", cb.amount
    )
    runtime.incr(f"payment_{outcome}")  # paid / failed / duplicate / refund
    if outcome != "duplicate":
        # Committed: wake GET /orders/{id}?wait=... on every replica. Best
        # effort: a missed wake-up only means that request waits its timeout.
        with contextlib.suppress(Exception):
            await get_redis().publish(ORDER_CHANNEL, str(cb.order_id))
    return {"result": outcome}
