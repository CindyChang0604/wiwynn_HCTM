"""Database engine and session management.

PostgreSQL is the single source of truth for orders and seat state (T-02).
Time-sensitive decisions (seat-hold expiry, sale window) use the database
clock ``now()`` rather than the application clock; see DESIGN.md Q2.3.
"""

from collections.abc import AsyncIterator
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    global _engine, _sessionmaker
    if _engine is None:
        s = get_settings()
        kwargs: dict = {"pool_pre_ping": True}
        if s.db_null_pool:
            kwargs["poolclass"] = NullPool
        else:
            kwargs.update(
                pool_size=s.db_pool_size,
                max_overflow=s.db_max_overflow,
                pool_timeout=s.db_pool_timeout_seconds,
            )
        _engine = create_async_engine(s.database_url, **kwargs)
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _sessionmaker is not None
    return _sessionmaker


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request."""
    async with get_sessionmaker()() as session:
        yield session


async def plan_with_actual_values(session: AsyncSession) -> None:
    """For the rest of this transaction, plan every statement with its actual
    parameter values instead of a cached generic plan.

    Only for statements whose best plan depends on *which* event they are for:
    seats are spread very unevenly over events (one can hold 1.25 M seats, most
    hold a few thousand), and the generic plan for "count seats of event $1" is
    a parallel scan of the whole seat table (LOADTEST.md §8.13).

    Not set for every connection: on the buying path the tables' statistics lag
    behind a sale that has just opened, and a custom plan then trusts them. The
    purchase-limit check picked the per-event index and scanned every order of
    the event, 0.25 ms -> 1.8 ms per order (LOADTEST.md §8.14)."""
    await session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


async def db_now(session: AsyncSession) -> datetime:
    """The database clock. Use this, not datetime.now(), for any rule that
    several processes must agree on."""
    return (await session.execute(text("SELECT now()"))).scalar_one()
