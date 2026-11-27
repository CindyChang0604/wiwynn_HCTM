"""WebSocket seat stream against real uvicorn servers (F2-17, DQ-4.x, DQ-5.1).

httpx cannot speak WebSocket, so each test starts real uvicorn servers inside
the test's event loop and connects with the ``websockets`` client. Two servers
stand in for two API replicas sharing one Redis.
"""

import asyncio
import contextlib
import json

import pytest
import uvicorn
from redis.asyncio import Redis
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from app.core.config import get_settings
from app.main import create_app
from app.realtime import relay
from app.realtime.hub import Connection, Hub
from tests.ordering import on_sale_event, order


@pytest.fixture
async def servers():
    """Start N real API replicas on free ports; returns their ws:// base URLs."""
    running: list[tuple[uvicorn.Server, asyncio.Task]] = []

    async def start(n: int = 1) -> list[str]:
        urls = []
        for _ in range(n):
            cfg = uvicorn.Config(create_app(), host="127.0.0.1", port=0, log_level="warning")
            server = uvicorn.Server(cfg)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            task = asyncio.create_task(server.serve())
            for _ in range(500):
                if server.started:
                    break
                await asyncio.sleep(0.01)
            running.append((server, task))
            urls.append(f"ws://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}")
        return urls

    yield start
    for server, _ in running:
        server.should_exit = True
    for _, task in running:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 10)


@pytest.fixture
def fast_heartbeat():
    s = get_settings()
    old = s.ws_heartbeat_seconds
    s.ws_heartbeat_seconds = 0.2
    yield
    s.ws_heartbeat_seconds = old


@pytest.fixture
async def shop(db, make_user, login):
    owner = await make_user("owner@x.com")
    await make_user("buyer@x.com")
    await make_user("viewer@x.com", role="viewer")
    event_id, seats = await on_sale_event(db, owner, {"A": (100, 20)})
    return {
        "event": event_id,
        "seats": seats["A"],
        "buyer": await login("buyer@x.com"),
        "viewer": await login("viewer@x.com"),
        "owner": await login("owner@x.com"),
    }


def tok(headers: dict) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


async def recv(ws, wait_s: float = 3.0) -> dict:
    return json.loads(await asyncio.wait_for(ws.recv(), wait_s))


async def recv_type(ws, kind: str, wait_s: float = 3.0) -> dict:
    """Next message of one type (skips heartbeats etc.)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while True:
        msg = await recv(ws, max(0.01, deadline - loop.time()))
        if msg["type"] == kind:
            return msg


async def close_code(ws, wait_s: float = 3.0) -> int:
    with pytest.raises(ConnectionClosed) as exc:
        while True:
            await asyncio.wait_for(ws.recv(), wait_s)
    return exc.value.rcvd.code


# ------------------------------------------------------------------ handshake
async def test_missing_or_bad_token_is_closed_4401(servers, shop):
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{shop['event']}") as ws:
        assert await close_code(ws) == 4401
    async with connect(f"{base}/ws/events/{shop['event']}?token=garbage") as ws:
        assert await close_code(ws) == 4401


async def test_invisible_event_is_closed_4404(servers, shop, client):
    from tests.test_events import payload

    (base,) = await servers()
    draft = (await client.post("/api/v1/events", json=payload(), headers=shop["owner"])).json()
    async with connect(f"{base}/ws/events/{draft['id']}?token={tok(shop['buyer'])}") as ws:
        assert await close_code(ws) == 4404  # someone else's draft: existence not leaked
    async with connect(f"{base}/ws/events/999999?token={tok(shop['buyer'])}") as ws:
        assert await close_code(ws) == 4404
    async with connect(f"{base}/ws/events/{draft['id']}?token={tok(shop['owner'])}") as ws:
        assert (await recv(ws))["type"] == "hello"  # the owner may watch their draft


async def test_header_token_works_too(servers, shop):
    (base,) = await servers()
    async with connect(
        f"{base}/ws/events/{shop['event']}", additional_headers=shop["viewer"]
    ) as ws:
        assert (await recv(ws))["type"] == "hello"


# -------------------------------------------------------------------- stream
async def test_viewer_sees_changes_live_in_seq_order(servers, shop, client):
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}") as ws:
        hello = await recv(ws)
        assert hello == {"type": "hello", "event_id": shop["event"], "seq": 0,
                         "heartbeat_seconds": get_settings().ws_heartbeat_seconds}  # fmt: skip
        o = await order(client, shop["buyer"], shop["event"], {"seat_ids": shop["seats"][:2]})
        await client.post(f"/api/v1/orders/{o.json()['id']}/cancel", headers=shop["buyer"])
        await relay.relay_once()
        first, second = await recv_type(ws, "seats"), await recv_type(ws, "seats")
    assert (first["seq"], first["status"], first["seat_ids"]) == (1, "held", shop["seats"][:2])
    assert (second["seq"], second["status"]) == (2, "available")


async def test_hello_seq_matches_existing_changes(servers, shop, client):
    await order(client, shop["buyer"], shop["event"], {"seat_ids": shop["seats"][:1]})
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}") as ws:
        assert (await recv(ws))["seq"] == 1  # stream resumes after the seat map's seq


async def test_every_replica_delivers_every_change(servers, shop, client):
    """Clients on different API replicas see the same changes, in the same order."""
    a, b = await servers(2)
    url = f"/ws/events/{shop['event']}?token={tok(shop['viewer'])}"
    async with connect(a + url) as wa, connect(b + url) as wb:
        await recv(wa), await recv(wb)
        for seat in shop["seats"][:3]:
            await order(client, shop["buyer"], shop["event"], {"seat_ids": [seat]})
        await relay.relay_once()
        got_a = [(await recv_type(wa, "seats"))["seq"] for _ in range(3)]
        got_b = [(await recv_type(wb, "seats"))["seq"] for _ in range(3)]
    assert got_a == got_b == [1, 2, 3]


async def test_one_redis_subscription_per_replica(servers, shop):
    (base,) = await servers()
    url = f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}"
    r = Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        async with connect(url) as w1, connect(url) as w2, connect(url) as w3:
            for w in (w1, w2, w3):
                await recv(w)
            assert await r.pubsub_numpat() == 1  # not one per client
    finally:
        await r.aclose()


async def test_heartbeat_carries_latest_seq(servers, shop, client, fast_heartbeat):
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}") as ws:
        await recv(ws)
        assert (await recv_type(ws, "heartbeat"))["seq"] == 0
        await order(client, shop["buyer"], shop["event"], {"seat_ids": shop["seats"][:1]})
        await relay.relay_once()
        await recv_type(ws, "seats")
        assert (await recv_type(ws, "heartbeat"))["seq"] == 1


async def test_import_progress_reaches_the_owner(servers, client, make_user, login):
    from app.imports import worker
    from tests.test_events import payload

    await make_user("o@x.com")
    h = await login("o@x.com")
    eid = (await client.post("/api/v1/events", json=payload(), headers=h)).json()["id"]
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{eid}?token={tok(h)}") as ws:
        await recv(ws)
        await client.post(f"/api/v1/events/{eid}/seat-imports",
                          files={"file": ("s.csv", b"zone_code,row_label,seat_number\nA,1,1\n")},
                          headers=h)  # fmt: skip
        await worker.run_import_jobs()
        msg = await recv_type(ws, "import_progress")
        while msg.get("status") != "succeeded":
            msg = await recv_type(ws, "import_progress")
    assert msg["inserted_rows"] == 1


# ---------------------------------------------------- credential revocation
async def test_logout_closes_the_stream_immediately(servers, shop, client):
    """Closed well before the 5 s heartbeat: the hub hears the revocation."""
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{shop['event']}?token={tok(shop['buyer'])}") as ws:
        await recv(ws)
        await client.post("/api/v1/auth/logout", headers=shop["buyer"])
        assert await close_code(ws, wait_s=2) == 4401


async def test_deactivation_closes_all_of_the_users_streams(
    servers, shop, client, make_user, login
):
    await make_user("admin@x.com", role="admin")
    admin = await login("admin@x.com")
    other_session = await login("buyer@x.com")
    me = (await client.get("/api/v1/auth/me", headers=shop["buyer"])).json()
    a, b = await servers(2)
    url = f"/ws/events/{shop['event']}?token="
    async with (
        connect(a + url + tok(shop["buyer"])) as w1,
        connect(b + url + tok(other_session)) as w2,
        connect(a + url + tok(shop["viewer"])) as bystander,
    ):
        for w in (w1, w2, bystander):
            await recv(w)
        r = await client.patch(f"/api/v1/admin/users/{me['id']}", json={"is_active": False},
                               headers=admin)  # fmt: skip
        assert r.status_code == 200, r.text
        assert await close_code(w1, 2) == 4401
        assert await close_code(w2, 2) == 4401
        await bystander.ping()  # other users are untouched


async def test_revocation_is_caught_by_heartbeat_even_without_the_announcement(
    servers, shop, db, fast_heartbeat
):
    """Safety net: if the pub/sub notice is lost, the next heartbeat check closes it."""
    (base,) = await servers()
    async with connect(f"{base}/ws/events/{shop['event']}?token={tok(shop['buyer'])}") as ws:
        await recv(ws)
        await db.execute("UPDATE sessions SET revoked_at = now()")
        await Redis.from_url(get_settings().redis_url).flushdb()  # no cached "valid"
        assert await close_code(ws, 3) == 4401


# ------------------------------------------------------------ back-pressure
def test_slow_consumer_gets_resync_instead_of_unbounded_backlog():
    async def go():
        conn = Connection(1, "t", None, queue_size=3)  # type: ignore[arg-type]
        for i in range(10):
            conn.offer(json.dumps({"seq": i}))
        items = [json.loads(conn.queue.get_nowait()) for _ in range(conn.queue.qsize())]
        return conn, items

    conn, items = asyncio.run(go())
    assert conn.queue.maxsize == 3 and len(items) <= 3
    assert {"type": "resync_required", "reason": "slow_consumer"} in items
    assert conn.resyncs >= 1


async def test_redis_reconnect_asks_clients_to_resync(servers, shop):
    (base,) = await servers()
    r = Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        async with connect(f"{base}/ws/events/{shop['event']}?token={tok(shop['viewer'])}") as ws:
            await recv(ws)
            await r.client_kill_filter(_type="pubsub")  # simulate a Redis blip
            msg = await recv_type(ws, "resync_required", wait_s=5)
            assert msg["reason"] == "stream_interrupted"
    finally:
        await r.aclose()


async def test_server_shutdown_closes_with_1001(shop):
    app = create_app()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(cfg)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve())
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    url = f"ws://127.0.0.1:{port}/ws/events/{shop['event']}?token={tok(shop['viewer'])}"
    async with connect(url) as ws:
        await recv(ws)
        hub: Hub = app.state.hub
        assert hub.stats()["ws_connections"] == 1
        await hub.stop()
        assert await close_code(ws) == 1001
    server.should_exit = True
    await asyncio.wait_for(task, 10)
