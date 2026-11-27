"""Admin monitoring: system-wide metrics over HTTP and pushed live (F4-01).

* ``GET /api/v1/admin/metrics?seconds=60``: the last N seconds, all replicas
  combined, plus a 10-second summary and every process's liveness and clock
  skew.
* ``WS /ws/admin/monitor?token=``: the same, pushed every second. On connect
  the full 60-second window; then each second the newest few seconds (the
  client merges by ``ts``, so a ``partial`` point is replaced once complete).
  Admin only: other roles are closed with 4403.

Each replica computes the snapshot ONCE per second for all its admin
connections, so the database cost does not grow with the number of viewers.
"""

import asyncio
import contextlib
import json
from datetime import datetime

from fastapi import APIRouter, Depends, Query, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.realtime import _authenticate, _receive, _token
from app.auth.deps import AdminOnly
from app.auth.service import Principal
from app.core.db import get_session, get_sessionmaker
from app.monitoring.query import system_metrics
from app.realtime.hub import CLOSE_UNAUTHENTICATED
from app.schemas.monitoring import SystemMetrics

router = APIRouter(tags=["monitoring"])

CLOSE_FORBIDDEN = 4403
LIVE_WINDOW_SECONDS = 5  # each push re-sends the newest seconds (they may have been partial)
REAUTH_EVERY = 5  # pushes between credential checks


@router.get(
    "/api/v1/admin/metrics",
    response_model=SystemMetrics,
    summary="System-wide metrics per second (all replicas combined)",
)
async def get_metrics(
    seconds: int = Query(60, ge=10, le=3600, description="How many seconds back"),
    _: Principal = AdminOnly,
    session: AsyncSession = Depends(get_session),
):
    return await system_metrics(session, seconds)


def _dumps(snapshot: dict) -> str:
    def default(v):
        if isinstance(v, datetime):
            return v.isoformat()
        raise TypeError(type(v))

    return json.dumps({"type": "metrics", **snapshot}, default=default, separators=(",", ":"))


class LiveMetrics:
    """One snapshot per second per replica, fanned out to its admin sockets."""

    def __init__(self) -> None:
        self._queues: set[asyncio.Queue] = set()
        self._task: asyncio.Task | None = None

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        self._queues.add(q)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="live-metrics")
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._queues.discard(q)

    async def _loop(self) -> None:
        while self._queues:
            try:
                async with get_sessionmaker()() as session:
                    snap = _dumps(await system_metrics(session, LIVE_WINDOW_SECONDS))
            except Exception:  # database hiccup: skip this second
                snap = None
            for q in list(self._queues):
                if snap is None:
                    continue
                if q.full():  # a slow viewer only ever misses old snapshots
                    q.get_nowait()
                q.put_nowait(snap)
            await asyncio.sleep(1.0)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


def get_live(ws: WebSocket) -> LiveMetrics:
    live = getattr(ws.app.state, "live_metrics", None)
    if live is None:
        live = ws.app.state.live_metrics = LiveMetrics()
    return live


@router.websocket("/ws/admin/monitor")
async def monitor_stream(ws: WebSocket) -> None:
    await ws.accept()
    token = _token(ws)
    auth = await _authenticate(token)
    if auth is None:
        await ws.close(CLOSE_UNAUTHENTICATED, "authentication required")
        return
    if auth[1].role != "admin":
        await ws.close(CLOSE_FORBIDDEN, "admins only")
        return
    async with get_sessionmaker()() as session:
        await ws.send_text(_dumps(await system_metrics(session, 60)))
    live = get_live(ws)
    queue = live.subscribe()
    receiver = asyncio.create_task(_receive(ws))
    try:
        sent = 0
        while not receiver.done():
            getter = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({getter, receiver}, return_when=asyncio.FIRST_COMPLETED)
            if getter not in done:
                getter.cancel()
                break
            await ws.send_text(getter.result())
            sent += 1
            if sent % REAUTH_EVERY == 0 and await _authenticate(token) is None:
                await ws.close(CLOSE_UNAUTHENTICATED, "credentials revoked")
                break
    except Exception:  # client went away mid-send
        pass
    finally:
        live.unsubscribe(queue)
        receiver.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await receiver
