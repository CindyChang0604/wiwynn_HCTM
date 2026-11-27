"""Correctness under many simultaneous requests (QA-04, DESIGN.md Q1.3, Q3.2, Q3.3).

Requests run concurrently through the real app against PostgreSQL; every
test ends with ``assert_consistent``, the same invariants the load test
checks afterwards.
"""

import asyncio
import random

import httpx
import pytest

from tests.ordering import key, on_sale_event, order, token

pytestmark = pytest.mark.concurrency


async def assert_consistent(db, event_id: int) -> None:
    """No seat in two active orders; seat state matches order state; limit holds."""
    double = await db.fetch(
        """SELECT seat_id FROM order_items WHERE is_active AND event_id = $1
           GROUP BY seat_id HAVING count(*) > 1""",
        event_id,
    )
    assert double == [], f"seats sold twice: {double}"
    mismatched = await db.fetchval(
        """SELECT count(*) FROM seats s
           LEFT JOIN order_items i ON i.seat_id = s.id AND i.is_active
           LEFT JOIN orders o ON o.id = i.order_id
           WHERE s.event_id = $1 AND NOT (
                (s.status = 'available' AND i.id IS NULL AND s.order_id IS NULL)
             OR (s.status = 'held' AND o.status = 'pending_payment' AND s.order_id = o.id)
             OR (s.status = 'sold' AND o.status = 'paid' AND s.order_id = o.id))""",
        event_id,
    )
    assert mismatched == 0
    over = await db.fetch(
        """SELECT user_id, sum(quantity) FROM orders
           WHERE event_id = $1 AND status IN ('pending_payment', 'paid')
           GROUP BY user_id HAVING sum(quantity) > 4""",
        event_id,
    )
    assert over == [], f"purchase limit exceeded: {over}"


@pytest.fixture
async def arena(app, db, make_user):
    owner = await make_user("owner@x.com")

    async def setup(zones, buyers):
        event_id, seats = await on_sale_event(db, owner, zones)
        for i in range(buyers):
            await make_user(f"b{i}@x.com")
        return event_id, seats

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, setup


async def _tokens(c, n):
    return await asyncio.gather(*(token(c, f"b{i}@x.com") for i in range(n)))


async def test_30_buyers_racing_for_one_seat_exactly_one_wins(arena, db):
    c, setup = arena
    event_id, seats = await setup({"A": (1000, 5)}, buyers=30)
    heads = await _tokens(c, 30)
    seat = seats["A"][0]
    results = await asyncio.gather(*(order(c, h, event_id, {"seat_ids": [seat]}) for h in heads))
    codes = [r.status_code for r in results]
    assert codes.count(201) == 1, codes
    assert codes.count(409) == 29
    assert all(r.json()["code"] == "SEAT_UNAVAILABLE" for r in results if r.status_code == 409)
    await assert_consistent(db, event_id)


async def test_overlapping_seat_sets_never_double_sell_or_deadlock(arena, db):
    """Buyers ask for random overlapping sets of 1-4 seats out of 8."""
    c, setup = arena
    event_id, seats = await setup({"A": (1000, 8)}, buyers=40)
    heads = await _tokens(c, 40)
    rng = random.Random(7)
    bodies = [{"seat_ids": rng.sample(seats["A"], rng.randint(1, 4))} for _ in heads]
    results = await asyncio.gather(
        *(order(c, h, event_id, b) for h, b in zip(heads, bodies, strict=True))
    )
    assert {r.status_code for r in results} <= {201, 409}, [
        r.text for r in results if r.status_code >= 500
    ]
    won = [
        s
        for r in results
        if r.status_code == 201
        for s in (i["seat_id"] for i in r.json()["items"])
    ]
    assert len(won) == len(set(won))
    await assert_consistent(db, event_id)


async def test_zone_allocation_hands_out_each_seat_once(arena, db):
    """Q3.3: 40 buyers x 2 seats on a 50-seat zone -> exactly 25 orders, all seats taken."""
    c, setup = arena
    event_id, _ = await setup({"A": (1000, 50)}, buyers=40)
    heads = await _tokens(c, 40)
    results = await asyncio.gather(
        *(order(c, h, event_id, {"zone_code": "A", "quantity": 2}) for h in heads)
    )
    codes = [r.status_code for r in results]
    assert codes.count(201) == 25, codes
    assert all(r.json()["code"] == "INSUFFICIENT_SEATS" for r in results if r.status_code == 409)
    assert (
        await db.fetchval(
            "SELECT count(*) FROM seats WHERE event_id=$1 AND status='held'", event_id
        )
        == 50
    )
    await assert_consistent(db, event_id)


async def test_one_user_two_keys_at_once_cannot_exceed_the_limit(arena, db):
    """Q3.2: the same buyer sends 3 + 3 tickets with different keys simultaneously,
    10 rounds. The limit check and the insert are one atomic step."""
    c, setup = arena
    event_id, _ = await setup({"A": (1000, 80)}, buyers=10)
    heads = await _tokens(c, 10)
    results = await asyncio.gather(
        *(order(c, h, event_id, {"zone_code": "A", "quantity": 3}, idem=key())
          for h in heads for _ in range(2))
    )  # fmt: skip
    codes = [r.status_code for r in results]
    assert codes.count(201) == 10, codes
    assert codes.count(409) == 10
    assert all(
        r.json()["code"] == "PURCHASE_LIMIT_EXCEEDED" for r in results if r.status_code == 409
    )
    await assert_consistent(db, event_id)


async def test_many_small_orders_from_one_user_stop_at_four(arena, db):
    c, setup = arena
    event_id, _ = await setup({"A": (1000, 20)}, buyers=1)
    (h,) = await _tokens(c, 1)
    results = await asyncio.gather(
        *(order(c, h, event_id, {"zone_code": "A", "quantity": 1}) for _ in range(12))
    )
    assert [r.status_code for r in results].count(201) == 4
    await assert_consistent(db, event_id)
