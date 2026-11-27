"""Outbox relay: committed seat changes reach Redis, in order, at least once (DESIGN.md Q4.1)."""

import asyncio
import json

import pytest
from redis.asyncio import Redis

from app.core.config import get_settings
from app.realtime import relay
from tests.ordering import on_sale_event, order


@pytest.fixture
async def subscriber():
    """Collect messages published to one event's channel."""
    r = Redis.from_url(get_settings().redis_url, decode_responses=True)
    pubsub = r.pubsub()
    received: list[dict] = []

    async def listen(event_id: int):
        await pubsub.subscribe(relay.channel(event_id))
        await pubsub.get_message(timeout=1)  # subscribe confirmation

    async def drain(expected: int, wait_s: float = 2.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while len(received) < expected and loop.time() < deadline:
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)
            if msg:
                received.append(json.loads(msg["data"]))
        return received

    yield listen, drain
    await pubsub.aclose()
    await r.aclose()


@pytest.fixture
async def shop(db, make_user, login):
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    event_id, seats = await on_sale_event(db, owner, {"A": (100, 20)})
    return {"event": event_id, "seats": seats["A"], "h": await login("buyer@x.com")}


async def test_committed_changes_are_published_in_seq_order(client, shop, subscriber, db):
    listen, drain = subscriber
    await listen(shop["event"])
    for seat in shop["seats"][:4]:
        await order(client, shop["h"], shop["event"], {"seat_ids": [seat]})
    assert await relay.relay_once() == 4
    msgs = await drain(4)
    assert [m["seq"] for m in msgs] == [1, 2, 3, 4]
    assert msgs[0] == {"type": "seats", "event_id": shop["event"], "seq": 1, "status": "held",
                       "seat_ids": [shop["seats"][0]], "reason": "hold"}  # fmt: skip
    assert await db.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL") == 0


async def test_nothing_is_lost_when_redis_is_down(client, shop, subscriber, db, monkeypatch):
    listen, drain = subscriber
    await listen(shop["event"])
    await order(client, shop["h"], shop["event"], {"seat_ids": shop["seats"][:2]})

    real = relay.get_redis

    def down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(relay, "get_redis", down)
    assert await relay.relay_once() == 0
    assert await db.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL") == 1

    monkeypatch.setattr(relay, "get_redis", real)  # Redis is back
    assert await relay.relay_once() == 1
    assert [m["seq"] for m in await drain(1)] == [1]


async def test_only_one_relay_publishes_at_a_time(client, shop, subscriber, db):
    """Two workers relaying concurrently never publish a row twice or out of order."""
    from app.core.db import get_sessionmaker
    from app.realtime.changes import record_seat_changes

    listen, drain = subscriber
    await listen(shop["event"])
    for seat in shop["seats"][:10]:  # 10 committed changes (one buyer may only hold 4)
        async with get_sessionmaker()() as session:
            await record_seat_changes(
                session, shop["event"], [seat], "available", "held", None, "t"
            )
            await session.commit()
    results = list(await asyncio.gather(*(relay.relay_once() for _ in range(4))))
    for _ in range(10):  # bounded: a bug must fail the test, not hang it
        if sum(results) >= 10:
            break
        results.append(await relay.relay_once())
    assert sum(results) == 10
    msgs = await drain(10)
    assert [m["seq"] for m in msgs] == list(range(1, 11))


async def test_payment_and_release_changes_are_published_too(client, shop, subscriber, db):
    listen, drain = subscriber
    await listen(shop["event"])
    o = (await order(client, shop["h"], shop["event"], {"seat_ids": shop["seats"][:1]})).json()
    await client.post(f"/api/v1/orders/{o['id']}/cancel", headers=shop["h"])
    await relay.relay_once()
    msgs = await drain(2)
    assert [(m["seq"], m["status"], m["reason"]) for m in msgs] == [
        (1, "held", "hold"),
        (2, "available", "cancelled"),
    ]


async def test_import_progress_is_pushed_live(client, make_user, login, subscriber):
    from app.imports import worker
    from tests.test_events import payload

    listen, drain = subscriber
    await make_user("o@x.com")
    h = await login("o@x.com")
    eid = (await client.post("/api/v1/events", json=payload(), headers=h)).json()["id"]
    await listen(eid)
    await client.post(f"/api/v1/events/{eid}/seat-imports",
                      files={"file": ("s.csv", b"zone_code,row_label,seat_number\nA,1,1\nA,1,2\n")},
                      headers=h)  # fmt: skip
    await worker.run_import_jobs()
    msgs = await drain(2)
    assert [m["type"] for m in msgs] == ["import_progress", "import_progress"]
    assert msgs[-1]["status"] == "succeeded" and msgs[-1]["inserted_rows"] == 2


async def test_crash_between_publish_and_mark_only_duplicates(client, shop, subscriber, db):
    """kill -9 after Redis accepted a batch but before published_at was saved:
    the restarted relay sends the batch again. Same seq, so clients drop it and
    nothing is lost (DESIGN.md Q2.1 window 1)."""
    from redis.asyncio import Redis

    from app.realtime.watch import SeatView

    listen, drain = subscriber
    await listen(shop["event"])
    await order(client, shop["h"], shop["event"], {"seat_ids": shop["seats"][:1]})
    # The crashed relay's half: published, never marked.
    r = Redis.from_url(get_settings().redis_url, decode_responses=True)
    for row in await db.fetch("SELECT event_id, payload FROM outbox ORDER BY id"):
        await r.publish(relay.channel(row["event_id"]), row["payload"])
    await r.aclose()
    assert await db.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL") == 1
    # Restart: the outbox row is still unpublished, so it goes out again.
    assert await relay.relay_once() == 1
    msgs = await drain(2)
    assert [m["seq"] for m in msgs] == [1, 1]

    view = SeatView({"seq": 0, "seats": [{"id": shop["seats"][0], "status": "available"}]})
    assert [view.apply(m) for m in msgs] == ["applied", "duplicate"]
    assert view.status[shop["seats"][0]] == "held"
