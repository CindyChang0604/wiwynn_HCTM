"""Resuming the seat stream: since_seq replay, HTTP gap fill, and a multi-replica
consistency run where every client must end with exactly the database's seat
states (DESIGN.md Q4.2, Q4.3)."""

import asyncio
import contextlib
import json
import random

import pytest
from websockets.asyncio.client import connect

from app.realtime import relay, replay
from app.realtime.watch import SeatStream, SeatView
from tests.ordering import order
from tests.wsutil import make_shop, recv, recv_type, tok


@pytest.fixture
async def shop(db, make_user, login):
    return await make_shop(db, make_user, login)


async def _changes(client, shop, n: int) -> None:
    """n seat changes: holds of one seat each, numbered by the relay (not yet published)."""
    for seat in shop["seats"][:n]:
        r = await order(client, shop["buyer"], shop["event"], {"seat_ids": [seat]})
        assert r.status_code == 201, r.text
    await relay.number_once()


# ---------------------------------------------------------------- since_seq
async def test_reconnect_with_since_seq_replays_what_was_missed(servers, shop, client, db):
    await _changes(client, shop, 3)
    (base,) = await servers()
    url = f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}&since_seq=1"
    async with connect(url) as ws:
        assert (await recv(ws))["seq"] == 3
        replayed = [await recv_type(ws, "seats"), await recv_type(ws, "seats")]
    live = [r["payload"] for r in await db.fetch("SELECT payload FROM outbox ORDER BY seq")]
    assert replayed == [json.loads(p) for p in live[1:]]  # byte-for-byte the live messages


async def test_replay_then_live_without_a_gap(servers, shop, client):
    await _changes(client, shop, 2)
    (base,) = await servers()
    url = f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}&since_seq=0"
    async with connect(url) as ws:
        await recv(ws)
        await _changes(client, {**shop, "seats": shop["seats"][2:]}, 1)
        await relay.relay_once()  # publishes seq 1, 2 (duplicates) and 3 (new)
        seqs = [(await recv_type(ws, "seats"))["seq"] for _ in range(5)]
    assert seqs == [1, 2, 1, 2, 3]  # replay, then live; the client drops 1 and 2


@pytest.mark.parametrize("since", ["99", "-1", "abc"])
async def test_impossible_since_seq_asks_for_resync(servers, shop, client, since):
    await _changes(client, shop, 1)
    (base,) = await servers()
    url = f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}&since_seq={since}"
    async with connect(url) as ws:
        await recv(ws)
        assert await recv(ws) == {"type": "resync_required", "reason": "invalid_since_seq"}


async def test_too_far_behind_asks_for_resync(servers, shop, client, monkeypatch):
    monkeypatch.setattr(replay, "MAX_REPLAY", 2)
    await _changes(client, shop, 3)
    (base,) = await servers()
    url = f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}&since_seq=0"
    async with connect(url) as ws:
        await recv(ws)
        assert await recv(ws) == {"type": "resync_required", "reason": "too_far_behind"}


# -------------------------------------------------------------- HTTP gap fill
async def test_seat_changes_pages_through_history(client, shop):
    await _changes(client, shop, 3)
    url = f"/api/v1/events/{shop['event']}/seat-changes"
    r = await client.get(url, params={"since_seq": 0, "limit": 2}, headers=shop["viewer"])
    assert r.status_code == 200
    page = r.json()
    assert [c["seq"] for c in page["changes"]] == [1, 2]
    assert page["has_more"] and page["last_seq"] == 3
    r = await client.get(url, params={"since_seq": 2}, headers=shop["viewer"])
    assert [c["seq"] for c in r.json()["changes"]] == [3] and not r.json()["has_more"]
    r = await client.get(url, params={"since_seq": 3}, headers=shop["viewer"])
    assert r.json()["changes"] == [] and not r.json()["has_more"]


async def test_seat_changes_rejects_a_seq_from_the_future(client, shop):
    r = await client.get(f"/api/v1/events/{shop['event']}/seat-changes",
                         params={"since_seq": 5}, headers=shop["viewer"])  # fmt: skip
    assert r.status_code == 422 and r.json()["code"] == "SEQ_AHEAD"


async def test_seat_changes_hides_drafts(client, shop):
    from tests.test_events import payload

    draft = (await client.post("/api/v1/events", json=payload(), headers=shop["owner"])).json()
    r = await client.get(f"/api/v1/events/{draft['id']}/seat-changes",
                         params={"since_seq": 0}, headers=shop["buyer"])  # fmt: skip
    assert r.status_code == 404


# -------------------------------------------------------------- client logic
def test_seat_view_dedupes_and_detects_gaps():
    v = SeatView({"seq": 5, "seats": [{"id": 1, "status": "available"}]})
    seats = {"type": "seats", "status": "held", "seat_ids": [1]}
    assert v.apply({**seats, "seq": 5}) == "duplicate"
    assert v.apply({**seats, "seq": 7}) == "gap" and v.seq == 5  # nothing applied
    assert v.apply({**seats, "seq": 6}) == "applied" and v.status[1] == "held"
    assert v.apply({"type": "heartbeat", "seq": 6}) == "ignored"
    assert v.apply({"type": "heartbeat", "seq": 8}) == "gap"
    assert v.apply({"type": "resync_required"}) == "resync"


async def test_stream_fills_a_gap_over_http(client, shop):
    await _changes(client, shop, 3)
    s = SeatStream(client, "ws://unused", shop["event"], tok(shop["viewer"]))
    await s.load_snapshot()
    s.view.reset({"seq": 0, "seats": [{"id": i, "status": "available"} for i in shop["seats"]]})
    live_seq_3 = {"type": "seats", "seq": 3, "status": "held", "seat_ids": [shop["seats"][2]]}
    assert await s.handle(live_seq_3) == "duplicate"  # 1..3 fetched, so 3 is now old
    assert s.view.seq == 3 and s.stats["gap_fills"] == 1
    assert [s.view.status[i] for i in shop["seats"][:3]] == ["held"] * 3


# ----------------------------------------------- multi-replica consistency
@pytest.mark.concurrency
async def test_every_client_converges_to_the_database(
    servers, db, make_user, login, client, fast_heartbeat
):
    """Concurrent buying and cancelling while clients on two replicas watch,
    one of them losing its connection repeatedly. Afterwards every client's
    seat map must equal the database, with no seq skipped (DQ-4.3)."""
    owner = await make_user("owner@x.com")
    await make_user("viewer@x.com", role="viewer")
    from tests.ordering import on_sale_event

    event_id, seats = await on_sale_event(db, owner, {"A": (100, 60)})
    buyers = []
    for i in range(15):
        await make_user(f"b{i}@x.com")
        buyers.append(await login(f"b{i}@x.com"))
    viewer = tok(await login("viewer@x.com"))
    a, b = await servers(2)
    streams = [SeatStream(client, url, event_id, viewer) for url in (a, b, a)]
    tasks = [asyncio.create_task(s.run()) for s in streams]

    done = asyncio.Event()

    async def relay_loop():
        while not done.is_set():
            await relay.relay_outbox()
            await asyncio.sleep(0.02)
        await relay.relay_outbox()

    async def flaky():  # the third client drops its link every 150 ms
        while not done.is_set():
            await asyncio.sleep(0.15)
            await streams[2].drop_connection()

    rng = random.Random(7)

    async def shopper(h):
        for _ in range(6):
            pick = rng.sample(seats["A"], rng.randint(1, 2))
            r = await order(client, h, event_id, {"seat_ids": pick})
            if r.status_code == 201 and rng.random() < 0.5:
                await client.post(f"/api/v1/orders/{r.json()['id']}/cancel", headers=h)

    background = [asyncio.create_task(relay_loop()), asyncio.create_task(flaky())]
    for _ in range(500):  # every client has its snapshot before buying starts
        if all(s.view for s in streams):
            break
        await asyncio.sleep(0.01)
    await asyncio.gather(*(shopper(h) for h in buyers))
    done.set()
    await asyncio.gather(*background)

    last_seq = await db.fetchval("SELECT last_seq FROM events WHERE id = $1", event_id)
    truth = {r["id"]: r["status"] for r in await db.fetch(
        "SELECT id, status FROM seats WHERE event_id = $1", event_id)}  # fmt: skip
    for _ in range(300):
        if all(s.view.seq == last_seq for s in streams):
            break
        await asyncio.sleep(0.02)
    for t in tasks:
        t.cancel()
    for t in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await t

    assert last_seq > 30, "the scenario should produce plenty of changes"
    assert streams[2].stats["connects"] > 1, "the flaky client really reconnected"
    for s in streams:
        assert s.view.seq == last_seq
        assert s.view.status == truth
