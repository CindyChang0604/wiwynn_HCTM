"""Mock payment flow, signed callbacks and hold expiry (F3-05, F3-06, DQ-1.2, DQ-2.3, DQ-2.4)."""

import asyncio
import time

import pytest

from app.core.config import get_settings
from app.core.db import dispose_engine
from app.core.errors import AppError
from app.orders import service
from app.payments import provider
from tests.ordering import callback, on_sale_event, order


@pytest.fixture
def provider_calls(monkeypatch):
    calls = []

    async def fake_create(payment_id, order_id, amount, outcome):
        calls.append((payment_id, order_id, amount, outcome))
        return f"http://pay/{payment_id}"

    monkeypatch.setattr(provider, "create_payment", fake_create)
    return calls


@pytest.fixture
async def held(client, db, make_user, login, provider_calls):
    """A buyer with a pending order for two seats and a started payment."""
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    h = await login("buyer@x.com")
    o = (await order(client, h, event_id, {"seat_ids": seats["A"][:2]})).json()
    p = (await client.post(f"/api/v1/orders/{o['id']}/payments", json={}, headers=h)).json()
    return {"h": h, "order": o, "payment": p, "seats": seats["A"][:2], "event": event_id}


async def _status(db, order_id):
    return await db.fetchval("SELECT status FROM orders WHERE id=$1", order_id)


async def _seat_states(db, seat_ids):
    return [r["status"] for r in await db.fetch(
        "SELECT status FROM seats WHERE id = ANY($1) ORDER BY id", seat_ids)]  # fmt: skip


# ------------------------------------------------------------ start payment
async def test_starting_a_payment_records_it_and_calls_the_provider(held, provider_calls, db):
    p = held["payment"]
    assert p["status"] == "pending" and p["amount"] == held["order"]["total"]
    assert p["pay_url"] == f"http://pay/{p['payment_id']}"
    assert provider_calls == [(p["payment_id"], held["order"]["id"], 2100, None)]


async def test_starting_twice_returns_the_payment_in_flight(client, held, provider_calls):
    again = await client.post(f"/api/v1/orders/{held['order']['id']}/payments", headers=held["h"])
    assert again.json()["payment_id"] == held["payment"]["payment_id"]
    assert len(provider_calls) == 1


async def test_provider_outage_is_503_and_marks_the_attempt_failed(client, held, db, monkeypatch):
    await callback(client, held["payment"]["payment_id"], held["order"]["id"], "failed", 2100)

    async def down(*a):
        raise AppError(503, "PAYMENT_PROVIDER_UNAVAILABLE", "down")

    monkeypatch.setattr(provider, "create_payment", down)
    r = await client.post(f"/api/v1/orders/{held['order']['id']}/payments", headers=held["h"])
    assert r.status_code == 503
    assert await db.fetchval("SELECT count(*) FROM payments WHERE status='pending'") == 0


async def test_only_the_buyer_can_pay(client, held, make_user, login):
    await make_user("x@x.com")
    r = await client.post(
        f"/api/v1/orders/{held['order']['id']}/payments", headers=await login("x@x.com")
    )
    assert r.status_code == 404


# ----------------------------------------------------------------- callback
async def test_success_callback_marks_paid_and_sells_seats(client, held, db):
    r = await callback(
        client, held["payment"]["payment_id"], held["order"]["id"], "succeeded", 2100
    )
    assert r.status_code == 200 and r.json() == {"result": "paid"}
    assert await _status(db, held["order"]["id"]) == "paid"
    assert await _seat_states(db, held["seats"]) == ["sold", "sold"]
    order = (await client.get(f"/api/v1/orders/{held['order']['id']}", headers=held["h"])).json()
    assert order["payments"][0]["status"] == "succeeded" and order["paid_at"]


async def test_duplicate_callbacks_are_acknowledged_and_ignored(client, held, db):
    args = (held["payment"]["payment_id"], held["order"]["id"], "succeeded", 2100)
    first, second = await callback(client, *args), await callback(client, *args)
    assert first.json() == {"result": "paid"} and second.json() == {"result": "duplicate"}
    events = await db.fetchval("SELECT count(*) FROM seat_events WHERE to_status='sold'")
    assert events == 2  # one change (2 seats), not two


async def test_failed_payment_keeps_the_order_payable(client, held, db, provider_calls):
    r = await callback(client, held["payment"]["payment_id"], held["order"]["id"], "failed", 2100)
    assert r.json() == {"result": "failed"}
    assert await _status(db, held["order"]["id"]) == "pending_payment"
    assert await _seat_states(db, held["seats"]) == ["held", "held"]
    retry = await client.post(f"/api/v1/orders/{held['order']['id']}/payments", headers=held["h"])
    assert retry.status_code == 200 and retry.json()["payment_id"] != held["payment"]["payment_id"]


async def test_out_of_order_callbacks_from_two_attempts_leave_the_order_paid(
    client, held, db, provider_calls
):
    """Attempt 1 is slow; the buyer retries, attempt 2 succeeds first; then
    attempt 1's FAILED callback arrives late, and finally a late duplicate of
    attempt 2's success. Final state must stay paid with seats sold."""
    first = held["payment"]["payment_id"]
    # Attempt 1 must be finished before a new attempt can start; simulate its
    # failure being *recorded* by the provider but its callback still in flight
    # by marking it failed locally, then starting attempt 2.
    await db.execute("UPDATE payments SET status='failed' WHERE provider_payment_id=$1", first)
    second = (
        await client.post(f"/api/v1/orders/{held['order']['id']}/payments", headers=held["h"])
    ).json()
    await db.execute("UPDATE payments SET status='pending' WHERE provider_payment_id=$1", first)

    oid = held["order"]["id"]
    assert (await callback(client, second["payment_id"], oid, "succeeded", 2100)).json() == {
        "result": "paid"
    }
    late_fail = await callback(client, first, oid, "failed", 2100)
    late_dup = await callback(client, second["payment_id"], oid, "succeeded", 2100)
    assert late_fail.json() == {"result": "failed"}  # recorded on that attempt only
    assert late_dup.json() == {"result": "duplicate"}
    assert await _status(db, oid) == "paid"
    assert await _seat_states(db, held["seats"]) == ["sold", "sold"]


async def test_late_success_of_an_old_attempt_after_payment_is_refunded(
    client, held, db, provider_calls
):
    """Two attempts both succeed (provider was slow on the first): the order is
    paid once; the second success to arrive is flagged for refund, not double-charged silently."""
    first = held["payment"]["payment_id"]
    await db.execute("UPDATE payments SET status='failed' WHERE provider_payment_id=$1", first)
    second = (
        await client.post(f"/api/v1/orders/{held['order']['id']}/payments", headers=held["h"])
    ).json()
    await db.execute("UPDATE payments SET status='pending' WHERE provider_payment_id=$1", first)
    oid = held["order"]["id"]
    assert (await callback(client, second["payment_id"], oid, "succeeded", 2100)).json() == {
        "result": "paid"
    }
    assert (await callback(client, first, oid, "succeeded", 2100)).json() == {"result": "refund"}
    assert await db.fetchval("SELECT count(*) FROM payments WHERE needs_refund") == 1


@pytest.mark.parametrize("signed", [False, "tampered"])
async def test_unsigned_or_tampered_callbacks_are_rejected(client, held, db, signed):
    if signed is False:
        r = await callback(
            client,
            held["payment"]["payment_id"],
            held["order"]["id"],
            "succeeded",
            2100,
            sign=False,
        )
    else:
        raw = b'{"payment_id":"%s","order_id":%d,"status":"succeeded","amount":2100}' % (
            held["payment"]["payment_id"].encode(),
            held["order"]["id"],
        )
        r = await client.post("/api/v1/payments/callback", content=raw,
                              headers={"X-Payment-Signature": provider.sign(raw + b" ")})  # fmt: skip
    assert r.status_code == 401 and r.json()["code"] == "INVALID_SIGNATURE"
    assert await _status(db, held["order"]["id"]) == "pending_payment"


async def test_callback_with_wrong_amount_is_rejected(client, held, db):
    r = await callback(client, held["payment"]["payment_id"], held["order"]["id"], "succeeded", 1)
    assert r.status_code == 422
    assert await _status(db, held["order"]["id"]) == "pending_payment"


async def test_cannot_cancel_a_paid_order(client, held):
    await callback(client, held["payment"]["payment_id"], held["order"]["id"], "succeeded", 2100)
    r = await client.post(f"/api/v1/orders/{held['order']['id']}/cancel", headers=held["h"])
    assert r.status_code == 409


# ------------------------------------------------------------------ expiry
async def _expire_now(db, order_id):
    await db.execute(
        "UPDATE orders SET hold_expires_at = now() - interval '1 second' WHERE id=$1", order_id
    )


async def test_expiry_releases_seats_without_sleeping(held, db):
    """DQ-2.3: the hold is judged by the database clock, so the test moves the
    deadline into the past instead of sleeping for 10 minutes."""
    assert await service.expire_holds() == 0  # not due yet
    await _expire_now(db, held["order"]["id"])
    assert await service.expire_holds() == 1
    assert await _status(db, held["order"]["id"]) == "expired"
    assert await _seat_states(db, held["seats"]) == ["available", "available"]
    assert await db.fetchval("SELECT count(*) FROM order_items WHERE is_active") == 0


async def test_app_clock_skew_does_not_change_expiry(held, db, monkeypatch):
    """Even if the worker's own clock ran an hour fast, nothing expires early:
    the decision uses now() inside PostgreSQL."""
    import datetime as dt

    class FastClock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.now(tz) + dt.timedelta(hours=1)

    monkeypatch.setattr(dt, "datetime", FastClock)
    assert await service.expire_holds() == 0
    assert await _status(db, held["order"]["id"]) == "pending_payment"


async def test_expired_order_cannot_be_paid(client, held, db):
    await _expire_now(db, held["order"]["id"])
    r = await client.post(f"/api/v1/orders/{held['order']['id']}/payments", headers=held["h"])
    assert r.status_code == 409


async def test_late_success_after_expiry_never_sells_the_seat(client, held, db):
    """DQ-1.2: the provider's success arrives after the hold expired and the
    seat was resold. The seat stays with the new buyer; the late payment is
    flagged for refund."""
    await _expire_now(db, held["order"]["id"])
    await service.expire_holds()
    other = await db.fetchval(
        "INSERT INTO users (email, password_hash) VALUES ('late@x.com','h') RETURNING id"
    )
    # Someone else buys the released seats.
    from app.auth.service import Principal
    from app.core.db import get_sessionmaker
    from app.schemas.orders import OrderCreate

    async with get_sessionmaker()() as session:
        new_id = await service.place_order(
            session,
            Principal(other, "user", "s"),
            held["event"],
            OrderCreate(seat_ids=held["seats"]),
        )
        await session.commit()

    r = await callback(
        client, held["payment"]["payment_id"], held["order"]["id"], "succeeded", 2100
    )
    assert r.json() == {"result": "refund"}
    assert await _status(db, held["order"]["id"]) == "expired"
    assert await db.fetchval("SELECT needs_refund FROM payments") is True
    owners = await db.fetch("SELECT order_id FROM seats WHERE id = ANY($1)", held["seats"])
    assert {r["order_id"] for r in owners} == {new_id}


@pytest.mark.concurrency
async def test_two_expiry_workers_release_each_order_once(client, db, make_user, login):
    """DQ-2.4: run the expiry task twice concurrently over 20 due orders."""
    owner = await make_user("owner@x.com")
    event_id, seats = await on_sale_event(db, owner, {"A": (100, 40)})
    for i in range(20):
        uid = await make_user(f"b{i}@x.com")
        await db.execute(
            """INSERT INTO orders (user_id, event_id, status, quantity, subtotal, service_fee,
                                   total, hold_expires_at)
               VALUES ($1, $2, 'pending_payment', 1, 100, 5, 105, now() - interval '1 s')""",
            uid, event_id,
        )  # fmt: skip
        oid = await db.fetchval("SELECT max(id) FROM orders")
        seat = seats["A"][i]
        await db.execute(
            "INSERT INTO order_items (order_id, event_id, seat_id, zone_code, unit_price) VALUES ($1,$2,$3,'A',100)",
            oid,
            event_id,
            seat,
        )
        await db.execute("UPDATE seats SET status='held', order_id=$1 WHERE id=$2", oid, seat)

    counts = await asyncio.gather(service.expire_holds(batch=7), service.expire_holds(batch=7),
                                  service.expire_holds(batch=7), service.expire_holds(batch=7))  # fmt: skip
    while sum(counts) < 20 and (n := await service.expire_holds()):
        counts = [*counts, n]
    assert sum(counts) == 20
    assert await db.fetchval("SELECT count(*) FROM orders WHERE status='expired'") == 20
    # Each seat released exactly once: one 'available' event per seat.
    assert await db.fetchval("SELECT count(*) FROM seat_events WHERE to_status='available'") == 20
    assert await db.fetchval("SELECT count(*) FROM seats WHERE status='available'") == 40


@pytest.mark.concurrency
async def test_payment_and_expiry_racing_agree_on_one_outcome(client, held, db):
    """Whichever commits first wins; the other sees the new status. Never both."""
    await _expire_now(db, held["order"]["id"])
    results = await asyncio.gather(
        callback(client, held["payment"]["payment_id"], held["order"]["id"], "succeeded", 2100),
        service.expire_holds(),
    )
    outcome = results[0].json()["result"]
    status = await _status(db, held["order"]["id"])
    seats = await _seat_states(db, held["seats"])
    if outcome == "paid":
        assert status == "paid" and seats == ["sold", "sold"] and results[1] == 0
    else:
        assert outcome == "refund" and status == "expired" and seats == ["available", "available"]


# ------------------------------------------------ long poll for the result
# GET /orders/{id}?wait=N (LOADTEST.md §8.14): the checkout page asks once and
# is answered as soon as the callback is applied, on any replica, instead of
# polling every half second.
@pytest.fixture
async def stop_hub(app):
    yield
    hub = getattr(app.state, "hub", None)
    if hub is not None:
        await hub.stop()


async def _wait(client, held, seconds):
    return await client.get(
        f"/api/v1/orders/{held['order']['id']}", params={"wait": seconds}, headers=held["h"]
    )


async def test_answers_as_soon_as_the_callback_is_applied(client, held, stop_hub):
    async def pay_later():
        await asyncio.sleep(0.3)
        await callback(client, held["payment"]["payment_id"], held["order"]["id"],
                       "succeeded", 2100)  # fmt: skip

    t0 = time.monotonic()
    r, _ = await asyncio.gather(_wait(client, held, 8), pay_later())
    assert r.status_code == 200 and r.json()["status"] == "paid"
    assert time.monotonic() - t0 < 3  # woke up, did not sit out the 8 s


async def test_a_declined_payment_also_wakes_the_wait(client, held, stop_hub):
    async def decline_later():
        await asyncio.sleep(0.3)
        await callback(client, held["payment"]["payment_id"], held["order"]["id"],
                       "failed", 2100)  # fmt: skip

    r, _ = await asyncio.gather(_wait(client, held, 8), decline_later())
    body = r.json()
    assert body["status"] == "pending_payment" and body["payments"][0]["status"] == "failed"


async def test_without_a_result_it_answers_after_the_timeout(client, held, stop_hub):
    t0 = time.monotonic()
    r = await _wait(client, held, 0.5)
    assert r.json()["status"] == "pending_payment"
    assert 0.4 < time.monotonic() - t0 < 3


async def test_nothing_to_wait_for_answers_at_once(client, held, stop_hub):
    await callback(client, held["payment"]["payment_id"], held["order"]["id"], "succeeded", 2100)
    t0 = time.monotonic()
    r = await _wait(client, held, 8)
    assert r.json()["status"] == "paid" and time.monotonic() - t0 < 2


async def test_wait_is_capped(client, held, stop_hub):
    assert (await _wait(client, held, 60)).status_code == 422


async def test_waiting_holds_no_database_connection(client, held, stop_hub, monkeypatch):
    """With ONE pooled connection, a waiting request must not block others."""
    s = get_settings()
    await dispose_engine()
    monkeypatch.setattr(s, "db_null_pool", False)
    monkeypatch.setattr(s, "db_pool_size", 1)
    monkeypatch.setattr(s, "db_max_overflow", 0)
    monkeypatch.setattr(s, "db_pool_timeout_seconds", 2.0)
    try:
        waiting = asyncio.create_task(_wait(client, held, 3))
        await asyncio.sleep(0.3)
        other = await client.get("/api/v1/events", headers=held["h"])
        assert other.status_code == 200  # got the one connection while the other waits
        assert (await waiting).status_code == 200
    finally:
        await dispose_engine()
