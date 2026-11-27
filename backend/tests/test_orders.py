"""Placing orders: seat holds, allocation, limits, pricing, cancel (F3-01 ... F3-08)."""

import pytest

from tests.ordering import on_sale_event, order


@pytest.fixture
async def shop(db, make_user, login):
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner)
    return {"event": event_id, "seats": seats, "h": await login("buyer@x.com")}


async def test_buying_specific_seats_holds_them_and_prices_the_order(client, shop, db):
    a1, a2 = shop["seats"]["A"][:2]
    b1 = shop["seats"]["B"][0]
    r = await order(client, shop["h"], shop["event"], {"seat_ids": [a1, a2, b1]})
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["status"] == "pending_payment" and o["quantity"] == 3
    # 1000 + 1000 + 2010 = 4010; 5% = 200.5 -> 201 (half up)
    assert (o["subtotal"], o["service_fee"], o["total"]) == (4010, 201, 4211)
    assert sorted(i["seat_id"] for i in o["items"]) == sorted([a1, a2, b1])
    assert r.headers["location"] == f"/api/v1/orders/{o['id']}"
    held = await db.fetchval(
        "SELECT count(*) FROM seats WHERE status='held' AND order_id=$1", o["id"]
    )
    assert held == 3


async def test_hold_expiry_uses_the_database_clock(client, shop, db):
    r = await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]})
    diff = await db.fetchval(
        "SELECT extract(epoch FROM hold_expires_at - created_at) FROM orders WHERE id=$1",
        r.json()["id"],
    )
    assert abs(float(diff) - 600) < 1


async def test_zone_allocation_picks_available_seats_in_order(client, shop):
    first = shop["seats"]["A"][0]
    await order(client, shop["h"], shop["event"], {"seat_ids": [first]})
    r = await order(client, shop["h"], shop["event"], {"zone_code": "A", "quantity": 2})
    assert r.status_code == 201
    assert [i["seat_id"] for i in r.json()["items"]] == shop["seats"]["A"][1:3]


async def test_taken_seat_is_409_with_the_offending_seats(client, shop, make_user, login):
    seat = shop["seats"]["A"][0]
    await order(client, shop["h"], shop["event"], {"seat_ids": [seat]})
    await make_user("other@x.com")
    other = await login("other@x.com")
    r = await order(client, other, shop["event"], {"seat_ids": [seat, shop["seats"]["A"][1]]})
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "SEAT_UNAVAILABLE"
    assert body["errors"] == [{"seat_id": seat, "reason": "held"}]


async def test_not_enough_seats_in_zone(client, db, make_user, login):
    owner = await make_user("o@x.com")
    await make_user("b@x.com")
    event_id, _ = await on_sale_event(db, owner, {"A": (100, 1)})
    r = await order(client, await login("b@x.com"), event_id, {"zone_code": "A", "quantity": 2})
    assert r.status_code == 409 and r.json()["code"] == "INSUFFICIENT_SEATS"


@pytest.mark.parametrize(
    "body",
    [
        {"seat_ids": []},
        {"seat_ids": [1, 2, 3, 4, 5]},
        {"seat_ids": [1, 1]},
        {"zone_code": "A", "quantity": 0},
        {"zone_code": "A", "quantity": 5},
        {"zone_code": "A"},
        {"seat_ids": [1], "zone_code": "A", "quantity": 1},
        {},
    ],
)
async def test_order_body_validation(client, shop, body):
    r = await order(client, shop["h"], shop["event"], body)
    assert r.status_code == 422, r.text


async def test_seat_from_another_event_is_rejected(client, shop, db):
    other_event, other_seats = await on_sale_event(
        db, await db.fetchval("SELECT id FROM users LIMIT 1")
    )
    r = await order(client, shop["h"], shop["event"], {"seat_ids": [other_seats["A"][0]]})
    assert r.status_code == 422


async def test_purchase_limit_is_four_per_user_per_event(client, shop):
    a = shop["seats"]["A"]
    assert (await order(client, shop["h"], shop["event"], {"seat_ids": a[:3]})).status_code == 201
    r = await order(client, shop["h"], shop["event"], {"seat_ids": a[3:5]})
    assert r.status_code == 409 and r.json()["code"] == "PURCHASE_LIMIT_EXCEEDED"
    assert (await order(client, shop["h"], shop["event"], {"seat_ids": [a[3]]})).status_code == 201


async def test_cancelled_orders_do_not_count_toward_the_limit(client, shop):
    a = shop["seats"]["A"]
    o = (await order(client, shop["h"], shop["event"], {"seat_ids": a[:4]})).json()
    await client.post(f"/api/v1/orders/{o['id']}/cancel", headers=shop["h"])
    assert (await order(client, shop["h"], shop["event"], {"seat_ids": a[4:8]})).status_code == 201


async def test_cannot_buy_outside_the_sale_window_or_from_a_draft(client, shop, db):
    await db.execute(
        "UPDATE events SET sale_start_at = now() + interval '1 hour' WHERE id=$1", shop["event"]
    )
    r = await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]})
    assert r.status_code == 409 and r.json()["code"] == "NOT_ON_SALE"
    await db.execute("UPDATE events SET status='draft' WHERE id=$1", shop["event"])
    r = await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]})
    assert r.status_code == 404


async def test_viewer_cannot_buy(client, shop, make_user, login):
    await make_user("v@x.com", role="viewer")
    r = await order(
        client, await login("v@x.com"), shop["event"], {"seat_ids": [shop["seats"]["A"][0]]}
    )
    assert r.status_code == 403


async def test_holding_writes_ordered_seat_events_and_outbox(client, shop, db):
    from app.realtime import relay

    a = shop["seats"]["A"]
    await order(client, shop["h"], shop["event"], {"seat_ids": a[:2]})
    await order(client, shop["h"], shop["event"], {"seat_ids": a[2:3]})
    # The order transactions leave the changes unnumbered and never touch the
    # event row (purchases do not queue on it); the relay numbers them.
    assert await db.fetchval("SELECT last_seq FROM events WHERE id=$1", shop["event"]) == 0
    assert await db.fetchval("SELECT count(*) FROM outbox WHERE seq IS NULL") == 2
    assert await relay.number_once() == 2
    rows = await db.fetch(
        "SELECT seq, seat_id, to_status FROM seat_events WHERE event_id=$1 ORDER BY seq, seat_id",
        shop["event"],
    )
    assert [(r["seq"], r["seat_id"]) for r in rows] == [(1, a[0]), (1, a[1]), (2, a[2])]
    outbox = await db.fetch(
        "SELECT seq, payload FROM outbox WHERE event_id=$1 ORDER BY seq", shop["event"]
    )
    assert [r["seq"] for r in outbox] == [1, 2]
    assert await db.fetchval("SELECT last_seq FROM events WHERE id=$1", shop["event"]) == 2


# ----------------------------------------------------------------- cancel
async def test_cancel_releases_seats_immediately(client, shop, db):
    a = shop["seats"]["A"][:2]
    o = (await order(client, shop["h"], shop["event"], {"seat_ids": a})).json()
    r = await client.post(f"/api/v1/orders/{o['id']}/cancel", headers=shop["h"])
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert (
        await db.fetchval("SELECT count(*) FROM seats WHERE id = ANY($1) AND status='available'", a)
        == 2
    )
    assert await db.fetchval("SELECT count(*) FROM order_items WHERE is_active") == 0
    # The seat can be bought again.
    assert (await order(client, shop["h"], shop["event"], {"seat_ids": a})).status_code == 201


async def test_cancel_twice_is_409(client, shop):
    o = (
        await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]})
    ).json()
    await client.post(f"/api/v1/orders/{o['id']}/cancel", headers=shop["h"])
    r = await client.post(f"/api/v1/orders/{o['id']}/cancel", headers=shop["h"])
    assert r.status_code == 409


# ------------------------------------------------------------------ reads
async def test_orders_are_private_to_their_buyer_and_admins(client, shop, make_user, login):
    o = (
        await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]})
    ).json()
    await make_user("other@x.com")
    await make_user("admin@x.com", role="admin")
    other, admin = await login("other@x.com"), await login("admin@x.com")
    assert (await client.get(f"/api/v1/orders/{o['id']}", headers=other)).status_code == 404
    assert (await client.post(f"/api/v1/orders/{o['id']}/cancel", headers=other)).status_code == 404
    assert (await client.get(f"/api/v1/orders/{o['id']}", headers=admin)).status_code == 200
    assert (await client.get("/api/v1/orders", headers=other)).json()["items"] == []
    assert (
        await client.get("/api/v1/orders", params={"scope": "all"}, headers=other)
    ).status_code == 403
    assert (
        len(
            (await client.get("/api/v1/orders", params={"scope": "all"}, headers=admin)).json()[
                "items"
            ]
        )
        == 1
    )


async def test_my_orders_are_paginated_newest_first(client, shop):
    ids = []
    for seat in shop["seats"]["A"][:4]:
        ids.append(
            (await order(client, shop["h"], shop["event"], {"seat_ids": [seat]})).json()["id"]
        )
    p1 = (await client.get("/api/v1/orders", params={"limit": 3}, headers=shop["h"])).json()
    p2 = (await client.get("/api/v1/orders", params={"limit": 3, "cursor": p1["next_cursor"]},
                           headers=shop["h"])).json()  # fmt: skip
    assert [o["id"] for o in p1["items"] + p2["items"]] == ids[::-1]


async def test_event_with_orders_still_cannot_be_deleted(client, shop, db, login):
    await order(client, shop["h"], shop["event"], {"seat_ids": [shop["seats"]["A"][0]]})
    owner = await login("owner@x.com")
    version = await db.fetchval("SELECT version FROM events WHERE id=$1", shop["event"])
    r = await client.delete(
        f"/api/v1/events/{shop['event']}", headers={**owner, "If-Match": f'"{version}"'}
    )
    assert r.status_code == 409
