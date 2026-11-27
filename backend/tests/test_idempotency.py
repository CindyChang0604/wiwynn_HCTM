"""Idempotency-Key semantics for order creation (DESIGN.md Q3.1)."""

import asyncio

import httpx
import pytest

from app.orders import idempotency, service
from tests.ordering import key, on_sale_event, order, token


@pytest.fixture
async def shop(db, make_user, login):
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    return {"event": event_id, "seats": seats, "h": await login("buyer@x.com")}


async def test_missing_key_is_428(client, shop):
    r = await client.post(
        f"/api/v1/events/{shop['event']}/orders",
        json={"seat_ids": [shop["seats"]["A"][0]]},
        headers=shop["h"],
    )
    assert r.status_code == 428


async def test_case1_first_request_succeeded_retry_replays_the_same_order(client, shop, db):
    k, body = key(), {"seat_ids": [shop["seats"]["A"][0]]}
    first = await order(client, shop["h"], shop["event"], body, idem=k)
    again = await order(client, shop["h"], shop["event"], body, idem=k)
    assert first.status_code == again.status_code == 201
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert await db.fetchval("SELECT count(*) FROM orders") == 1


async def test_a_business_failure_is_also_replayed(client, shop, make_user, login):
    seat = shop["seats"]["A"][0]
    await make_user("other@x.com")
    await order(client, await login("other@x.com"), shop["event"], {"seat_ids": [seat]})
    k = key()
    first = await order(client, shop["h"], shop["event"], {"seat_ids": [seat]}, idem=k)
    again = await order(client, shop["h"], shop["event"], {"seat_ids": [seat]}, idem=k)
    assert first.status_code == again.status_code == 409
    assert again.json()["code"] == "SEAT_UNAVAILABLE"
    assert again.headers["idempotent-replayed"] == "true"


async def test_case2_retry_while_first_is_still_running_is_409_with_retry_after(client, shop, db):
    k, body = key(), {"seat_ids": [shop["seats"]["A"][0]]}
    user_id = await db.fetchval("SELECT id FROM users WHERE email='buyer@x.com'")
    req_hash = idempotency.request_hash("POST", f"/events/{shop['event']}/orders", body)
    await idempotency.begin(user_id, k, req_hash)  # the "first" request, not finished
    r = await order(client, shop["h"], shop["event"], body, idem=k)
    assert r.status_code == 409
    assert r.json()["code"] == "IDEMPOTENCY_IN_PROGRESS"
    assert r.headers["retry-after"] == "1"
    assert await db.fetchval("SELECT count(*) FROM orders") == 0


async def test_case3_same_key_different_body_is_422(client, shop):
    k = key()
    await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]}, idem=k)
    r = await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][1]]}, idem=k)
    assert r.status_code == 422 and r.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_keys_are_scoped_per_user(client, shop, make_user, login):
    k = key()
    await make_user("other@x.com")
    r1 = await order(
        client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]}, idem=k
    )
    r2 = await order(client, await login("other@x.com"), shop["event"],
                     {"seat_ids": [shop["seats"]["A"][1]]}, idem=k)  # fmt: skip
    assert r1.status_code == r2.status_code == 201


async def test_crashed_request_is_taken_over_after_its_lease(client, shop, db):
    """kill -9 after `begin`: no order was committed; after the lease a retry proceeds."""
    k, body = key(), {"seat_ids": [shop["seats"]["A"][0]]}
    user_id = await db.fetchval("SELECT id FROM users WHERE email='buyer@x.com'")
    await idempotency.begin(
        user_id, k, idempotency.request_hash("POST", f"/events/{shop['event']}/orders", body)
    )
    await db.execute("UPDATE idempotency_keys SET locked_until = now() - interval '1 second'")
    r = await order(client, shop["h"], shop["event"], body, idem=k)
    assert r.status_code == 201
    assert await db.fetchval("SELECT count(*) FROM orders") == 1


async def test_slow_original_cannot_commit_after_being_taken_over(client, shop, db):
    """The original request outlives its lease; a retry takes over and wins.
    The original's order transaction must then roll back, not create a 2nd order."""
    from app.core.db import get_sessionmaker
    from app.schemas.orders import OrderCreate

    k = key()
    body = {"zone_code": "A", "quantity": 1}
    user_id = await db.fetchval("SELECT id FROM users WHERE email='buyer@x.com'")
    path_hash = idempotency.request_hash("POST", f"/events/{shop['event']}/orders", body)
    slow = await idempotency.begin(user_id, k, path_hash)
    await db.execute("UPDATE idempotency_keys SET locked_until = now() - interval '1 second'")
    retry = await order(client, shop["h"], shop["event"], body, idem=k)
    assert retry.status_code == 201

    from app.auth.service import Principal

    async with get_sessionmaker()() as session:
        await service.place_order(session, Principal(user_id, "user", "s"), shop["event"],
                                  OrderCreate(**body))  # fmt: skip
        with pytest.raises(idempotency.Abandoned):
            await idempotency.complete_in_tx(session, slow, 201, {})
        await session.rollback()
    assert await db.fetchval("SELECT count(*) FROM orders") == 1


@pytest.mark.concurrency
async def test_concurrent_retries_with_one_key_create_one_order(app, db, make_user):
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        h = await token(c, "buyer@x.com")
        k = key()
        results = await asyncio.gather(
            *(order(c, h, event_id, {"zone_code": "A", "quantity": 2}, idem=k) for _ in range(10))
        )
    codes = sorted(r.status_code for r in results)
    assert codes.count(201) >= 1 and set(codes) <= {201, 409}
    assert len({r.json()["id"] for r in results if r.status_code == 201}) == 1
    assert await db.fetchval("SELECT count(*) FROM orders") == 1
    assert await db.fetchval("SELECT count(*) FROM seats WHERE status='held'") == 2
