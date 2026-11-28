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
        # force_custom_plan: plan every statement with its actual parameters.
        # asyncpg prepares statements; after five runs PostgreSQL may switch to
        # a generic plan that ignores the values. Seats are very unevenly
        # spread over events (one event can hold 1.25 M seats, most hold a few
        # thousand), and the generic plan for "count seats of event $1" is a
        # parallel scan of the whole table (LOADTEST.md §8.13). Planning these
        # short queries costs well under a millisecond.
        kwargs: dict = {
            "pool_pre_ping": True,
            "connect_args": {"server_settings": {"plan_cache_mode": "force_custom_plan"}},
        }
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


async def db_now(session: AsyncSession) -> datetime:
    """The database clock. Use this, not datetime.now(), for any rule that
    several processes must agree on."""
    return (await session.execute(text("SELECT now()"))).scalar_one()
