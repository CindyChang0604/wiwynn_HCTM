"""Helpers shared by the WebSocket tests."""

import asyncio
import json

import pytest
from websockets.exceptions import ConnectionClosed

from tests.ordering import on_sale_event


async def make_shop(db, make_user, login) -> dict:
    """A published, on-sale event with a buyer, a viewer and the owner logged in."""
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
