"""Real-time seat stream: ``WS /ws/events/{event_id}`` (F2-17, DQ-4.x).

Protocol (server -> client, JSON text frames):

* ``hello``      ``{"type":"hello","event_id":1,"seq":42,"heartbeat_seconds":5}``
                 The stream starts after seq 42. Load the seat map
                 (``GET /api/v1/events/{id}/seats``, which carries its own seq)
                 and apply only changes with a higher seq.
* ``seats``      ``{"type":"seats","seq":43,"status":"held","seat_ids":[...],...}``;
                 ``changed_at_ms`` is when the change was written (DB clock), for latency
                 Exactly one per committed change, in seq order. Delivery is
                 at-least-once: drop a seq you already applied.
* ``heartbeat``  ``{"type":"heartbeat","seq":43}`` the newest seq sent so far.
                 If it is higher than yours, you missed a change: resync.
* ``import_progress`` progress of a seat import into this event (no seq).
* ``resync_required`` you fell behind (slow connection) or the server's
                 stream was interrupted: reload the seat map.

Reconnecting: pass ``?since_seq=<last seq you applied>``. After ``hello`` the
server first sends every change you missed (up to 1000; beyond that, or for a
seq the server never issued, it sends ``resync_required``), then goes live.
``GET /api/v1/events/{id}/seat-changes?since_seq=`` does the same over HTTP,
for a gap noticed mid-stream.

Authentication: browsers cannot set headers on a WebSocket, so the access
token is sent as ``?token=`` (an ``Authorization: Bearer`` header also works).
The connection is accepted first and then closed with an application code,
so clients can tell the reasons apart:

* 4401 missing / invalid / revoked token (also mid-stream, e.g. after logout)
* 4404 event not found or not visible to this user (drafts)
* 1001 server shutting down: reconnect
"""

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.requests import HTTPConnection

from app.auth.security import TokenClaims, decode_access_token
from app.auth.service import Principal, resolve_principal
from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.errors import AppError
from app.events.service import ensure_visible
from app.realtime import replay
from app.realtime.hub import (
    CLOSE_NOT_FOUND,
    CLOSE_UNAUTHENTICATED,
    Close,
    Connection,
    Hub,
    dumps,
)

router = APIRouter(tags=["realtime"])


def get_hub(conn: HTTPConnection) -> Hub:
    """This replica's hub (one per process), for a WebSocket or an HTTP request."""
    hub = getattr(conn.app.state, "hub", None)
    if hub is None:
        hub = conn.app.state.hub = Hub()
    return hub


def _token(ws: WebSocket) -> str | None:
    token = ws.query_params.get("token")
    if token:
        return token
    auth = ws.headers.get("authorization", "")
    scheme, _, value = auth.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


async def _authenticate(token: str | None) -> tuple[TokenClaims, Principal] | None:
    """The same check as every HTTP request (signature, expiry, session, token_version)."""
    claims = decode_access_token(token) if token else None
    if claims is None:
        return None
    async with get_sessionmaker()() as session:
        principal = await resolve_principal(session, claims)
    return (claims, principal) if principal is not None else None


@router.websocket("/ws/events/{event_id}")
async def event_stream(ws: WebSocket, event_id: int) -> None:
    await ws.accept()
    token = _token(ws)
    auth = await _authenticate(token)
    if auth is None:
        await ws.close(CLOSE_UNAUTHENTICATED, "authentication required")
        return
    claims, principal = auth
    try:
        async with get_sessionmaker()() as session:  # released before streaming
            await ensure_visible(session, principal, event_id)
    except AppError:
        await ws.close(CLOSE_NOT_FOUND, "event not found")
        return

    settings = get_settings()
    hub = get_hub(ws)
    await hub.start()
    conn = Connection(event_id, token or "", claims, settings.ws_send_queue_size)
    # Register BEFORE reading the current seq: any change committed after the
    # read is then already on its way into this connection's queue.
    hub.register(conn)
    try:
        async with get_sessionmaker()() as session:
            conn.hello_seq = await replay.last_seq(session, event_id)
        await ws.send_text(
            dumps({"type": "hello", "event_id": event_id, "seq": conn.hello_seq,
                    "heartbeat_seconds": settings.ws_heartbeat_seconds})
        )  # fmt: skip
        if "since_seq" in ws.query_params:
            await _replay(ws, conn, ws.query_params["since_seq"])
        await _run(ws, hub, conn, settings.ws_heartbeat_seconds)
    finally:
        hub.unregister(conn)


async def _replay(ws: WebSocket, conn: Connection, raw: str) -> None:
    """Resume after a reconnect: send what the client missed, then go live.

    Replayed messages are sent before the live queue is drained; a live
    message for a seq that was also replayed is a duplicate the client drops.
    """
    try:
        since = int(raw)
    except ValueError:
        since = -1
    if since < 0 or since > conn.hello_seq:
        await ws.send_text(dumps({"type": "resync_required", "reason": "invalid_since_seq"}))
        return
    if conn.hello_seq - since > replay.MAX_REPLAY:
        await ws.send_text(dumps({"type": "resync_required", "reason": "too_far_behind"}))
        return
    async with get_sessionmaker()() as session:
        changes = await replay.changes_since(session, conn.event_id, since, conn.hello_seq)
    for change in changes:
        await ws.send_text(dumps(change))


async def _run(ws: WebSocket, hub: Hub, conn: Connection, heartbeat_s: float) -> None:
    tasks = [
        asyncio.create_task(_send(ws, conn)),
        asyncio.create_task(_receive(ws)),
        asyncio.create_task(_heartbeat(hub, conn, heartbeat_s)),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


async def _send(ws: WebSocket, conn: Connection) -> None:
    while True:
        item = await conn.queue.get()
        if isinstance(item, Close):
            with contextlib.suppress(Exception):
                await ws.close(item.code, item.reason)
            return
        try:
            await ws.send_text(item)
        except Exception:  # client went away
            return


async def _receive(ws: WebSocket) -> None:
    """Client frames are ignored; reading is how a disconnect is noticed."""
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return


async def _heartbeat(hub: Hub, conn: Connection, interval: float) -> None:
    """Send heartbeats and re-validate the token on each one, or immediately
    when the hub hears that this user's credentials changed."""
    while True:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(conn.recheck.wait(), timeout=interval)
        rechecked = conn.recheck.is_set()
        conn.recheck.clear()
        if await _authenticate(conn.token) is None:
            conn.close(CLOSE_UNAUTHENTICATED, "credentials revoked")
            return
        if not rechecked:
            hub.heartbeat(conn)
