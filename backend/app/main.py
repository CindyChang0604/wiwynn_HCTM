"""FastAPI application entry point."""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routers import (
    admin_users,
    auth,
    events,
    health,
    imports,
    monitoring,
    orders,
    realtime,
    reports,
)
from app.core.config import get_settings
from app.core.db import dispose_engine, get_engine
from app.core.errors import install_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import RequestContextMiddleware
from app.core.redis import close_redis
from app.monitoring import runtime
from app.monitoring.alerts import evaluate_alerts
from app.payments.provider import close_client

API_PREFIX = "/api/v1"

DESCRIPTION = """
High-concurrency ticketing platform with real-time monitoring.

* Errors use RFC 9457 Problem Details (`application/problem+json`) with a stable `code`.
* Every response carries `X-Request-ID`; pass your own to correlate logs.
* List endpoints use cursor pagination (`limit`, `cursor`).

Conventions: see `docs/API_CONVENTIONS.md` in the repository.
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging("api")
    runtime.install("api")
    runtime.metrics().register_gauge("ws_connections", lambda: _ws_connections(app))
    get_engine()
    stop = asyncio.Event()
    monitor = asyncio.create_task(runtime.run(stop), name="monitoring")
    # API replicas evaluate alerts too, so "worker silent" fires even when the
    # worker is the thing that died; one evaluator wins each round.
    alerting = asyncio.create_task(_alert_loop(stop), name="alerts")
    yield
    stop.set()
    await monitor
    await alerting
    hub = getattr(app.state, "hub", None)
    if hub is not None:
        await hub.stop()
    live = getattr(app.state, "live_metrics", None)
    if live is not None:
        await live.stop()
    await close_redis()
    await close_client()
    await dispose_engine()


async def _alert_loop(stop: asyncio.Event) -> None:
    interval = get_settings().alert_eval_interval_seconds
    while not stop.is_set():
        try:
            await evaluate_alerts()
        except Exception:
            logging.getLogger("alerts").exception("alert evaluation failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


def _ws_connections(app: FastAPI) -> int:
    hub = getattr(app.state, "hub", None)
    return hub.connection_count if hub is not None else 0


def create_app() -> FastAPI:
    app = FastAPI(
        title="HCTM Ticketing API",
        version="0.1.0",
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=f"{API_PREFIX}/redoc",
        openapi_url=f"{API_PREFIX}/openapi.json",
    )
    install_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health.router)
    app.include_router(auth.router, prefix=API_PREFIX)
    app.include_router(admin_users.router, prefix=API_PREFIX)
    app.include_router(events.router, prefix=API_PREFIX)
    app.include_router(imports.router, prefix=API_PREFIX)
    app.include_router(orders.router, prefix=API_PREFIX)
    app.include_router(reports.router, prefix=API_PREFIX)
    app.include_router(realtime.router)  # WS /ws/events/{id}; nginx routes /ws/
    app.include_router(monitoring.router)  # /api/v1/admin/metrics, WS /ws/admin/monitor
    return app


app = create_app()
