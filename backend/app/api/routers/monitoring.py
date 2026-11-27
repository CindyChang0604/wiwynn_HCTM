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
from typing import Literal

from fastapi import APIRouter, Depends, Query, WebSocket
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.realtime import _authenticate, _receive, _token, get_hub
from app.auth.deps import AdminOnly
from app.auth.service import Principal
from app.core.context import get_request_id
from app.core.db import get_session, get_sessionmaker
from app.core.errors import AppError
from app.monitoring.query import system_metrics
from app.realtime.hub import CLOSE_UNAUTHENTICATED
from app.schemas.monitoring import AlertOut, LogEntry, SystemMetrics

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
    """Metrics every second, plus ``{"type":"alert","event":"fired"|"resolved"}``
    the moment any evaluator records one, plus the open alerts on connect."""
    await ws.accept()
    token = _token(ws)
    auth = await _authenticate(token)
    if auth is None:
        await ws.close(CLOSE_UNAUTHENTICATED, "authentication required")
        return
    if auth[1].role != "admin":
        await ws.close(CLOSE_FORBIDDEN, "admins only")
        return
    hub = get_hub(ws)
    await hub.start()
    alerts_q = hub.listen_alerts()  # before reading open alerts: nothing slips between
    live = get_live(ws)
    metrics_q = live.subscribe()
    receiver = asyncio.create_task(_receive(ws))
    m = a = None
    try:
        async with get_sessionmaker()() as session:
            await ws.send_text(_dumps(await system_metrics(session, 60)))
            open_now = await list_alerts(session, "open", 100)
        await ws.send_text(json.dumps({"type": "alerts", "open": open_now}, default=str))
        sent = 0
        m = asyncio.create_task(metrics_q.get())
        a = asyncio.create_task(alerts_q.get())
        while True:
            done, _ = await asyncio.wait({m, a, receiver}, return_when=asyncio.FIRST_COMPLETED)
            if receiver in done:
                break
            if a in done:
                await ws.send_text(a.result())
                a = asyncio.create_task(alerts_q.get())
            if m in done:
                await ws.send_text(m.result())
                m = asyncio.create_task(metrics_q.get())
                sent += 1
                if sent % REAUTH_EVERY == 0 and await _authenticate(token) is None:
                    await ws.close(CLOSE_UNAUTHENTICATED, "credentials revoked")
                    break
    except Exception:  # client went away mid-send
        pass
    finally:
        live.unsubscribe(metrics_q)
        hub.stop_listening_alerts(alerts_q)
        for t in (m, a, receiver):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t


# ------------------------------------------------------------------ alerts
_ALERT_COLUMNS = """id, rule, severity, message, details, dedupe_key, fired_at, last_seen_at,
                    resolved_at, acked_at, acked_by, occurrences"""


async def list_alerts(session: AsyncSession, state: str, limit: int) -> list[dict]:
    where = {"open": "WHERE resolved_at IS NULL", "resolved": "WHERE resolved_at IS NOT NULL",
             "all": ""}[state]  # fmt: skip
    rows = (
        await session.execute(
            text(f"SELECT {_ALERT_COLUMNS} FROM alerts {where} ORDER BY fired_at DESC, id DESC "
                 "LIMIT :n"),
            {"n": limit},
        )
    ).all()  # fmt: skip
    return [dict(r._mapping) for r in rows]


@router.get(
    "/api/v1/admin/alerts",
    response_model=list[AlertOut],
    summary="Alerts, newest first (open ones: still happening)",
)
async def get_alerts(
    state: Literal["open", "resolved", "all"] = "open",
    limit: int = Query(50, ge=1, le=500),
    _: Principal = AdminOnly,
    session: AsyncSession = Depends(get_session),
):
    return await list_alerts(session, state, limit)


@router.post(
    "/api/v1/admin/alerts/{alert_id}/ack",
    response_model=AlertOut,
    summary="Acknowledge an alert (someone is on it); it still resolves by itself",
)
async def ack_alert(
    alert_id: int,
    principal: Principal = AdminOnly,
    session: AsyncSession = Depends(get_session),
):
    """Idempotent: acknowledging twice keeps the first admin and time. Every
    first acknowledgement is written to the audit log, like every admin action."""
    already = (
        await session.execute(
            text("SELECT acked_at IS NOT NULL FROM alerts WHERE id = :id FOR UPDATE"),
            {"id": alert_id},
        )
    ).scalar_one_or_none()
    if already is None:
        raise AppError(404, "NOT_FOUND", "Alert not found")
    row = (
        await session.execute(
            text(f"""UPDATE alerts SET acked_at = coalesce(acked_at, now()),
                                       acked_by = coalesce(acked_by, :me)
                     WHERE id = :id RETURNING {_ALERT_COLUMNS}"""),
            {"id": alert_id, "me": principal.id},
        )
    ).one()
    if not already:
        await session.execute(
            text("""INSERT INTO audit_logs (actor_id, action, target, details, request_id)
                    VALUES (:me, 'alert.ack', :target, CAST(:d AS jsonb), :rid)"""),
            {"me": principal.id, "target": f"alert:{alert_id}",
             "d": json.dumps({"rule": row.rule, "message": row.message}),
             "rid": get_request_id()},
        )  # fmt: skip
    await session.commit()
    return dict(row._mapping)


# -------------------------------------------------------------------- logs
@router.get(
    "/api/v1/admin/logs",
    response_model=list[LogEntry],
    summary="Log lines of every service; with request_id: one request end to end",
)
async def get_logs(
    request_id: str | None = Query(
        None, max_length=64, description="All lines of this request, oldest first"
    ),
    service: Literal["api", "worker", "payment-mock"] | None = None,
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = Query(
        None, description="Only this level and above"
    ),
    limit: int = Query(200, ge=1, le=1000),
    _: Principal = AdminOnly,
    session: AsyncSession = Depends(get_session),
):
    """With ``request_id``: every line any service wrote for that request (API,
    the background jobs it caused, the payment provider and its callback), in
    time order. Without: the newest lines, optionally filtered."""
    where, params = [], {"n": limit}
    if request_id:
        where.append("request_id = :rid")
        params["rid"] = request_id
    if service:
        where.append("service = :svc")
        params["svc"] = service
    if level:
        where.append("level = ANY(:levels)")
        params["levels"] = _LEVELS[_LEVELS.index(level) :]
    sql = f"""SELECT id, ts, request_id, service, instance_id, level, method, path, status,
                     duration_ms, user_id, message, extra
              FROM access_logs {"WHERE " + " AND ".join(where) if where else ""}
              ORDER BY {"ts, id" if request_id else "id DESC"} LIMIT :n"""
    rows = (await session.execute(text(sql), params)).all()
    out = []
    for r in rows:
        d = dict(r._mapping)
        d["extra"] = json.loads(d["extra"]) if isinstance(d["extra"], str) else (d["extra"] or {})
        out.append(d)
    return out


_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
