"""Test fixtures.

Integration tests run against a real PostgreSQL of the same major version as
production (QA-02) — never SQLite — because the guarantees under test
(row locks, partial unique indexes, SKIP LOCKED) are PostgreSQL behaviour.
"""

import asyncio
import os
import subprocess
from pathlib import Path

# Configure before the app (and its cached settings) is imported.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://hctm:hctm@localhost:5432/hctm_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ["DB_NULL_POOL"] = "true"
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("JWT_SECRET", "test-secret")
# Cheap password hashing in tests only: every test logs users in, and
# production-strength argon2 would dominate the run time.
os.environ.setdefault("PASSWORD_HASH_MEMORY_KIB", "1024")
os.environ.setdefault("PASSWORD_HASH_TIME_COST", "1")

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402
from redis.asyncio import Redis  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _raw_dsn() -> str:
    return get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")


async def _drop_schema() -> None:
    conn = await asyncpg.connect(_raw_dsn())
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()


async def _list_tables() -> list[str]:
    conn = await asyncpg.connect(_raw_dsn())
    try:
        rows = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' "
            "AND tablename <> 'alembic_version'"
        )
    finally:
        await conn.close()
    return [r["tablename"] for r in rows]


@pytest.fixture(scope="session")
def tables() -> list[str]:
    """Rebuild the schema from the real migrations once per test run."""
    asyncio.run(_drop_schema())
    subprocess.run(["alembic", "upgrade", "head"], cwd=BACKEND_DIR, check=True, capture_output=True)
    return asyncio.run(_list_tables())


@pytest.fixture(autouse=True)
async def clean_db(tables: list[str]):
    conn = await asyncpg.connect(_raw_dsn())
    try:
        await conn.execute(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")
    finally:
        await conn.close()
    redis = Redis.from_url(get_settings().redis_url)
    await redis.flushdb()
    await redis.aclose()
    yield
    # Each test runs in its own event loop: drop the app's loop-bound clients.
    from app.core.db import dispose_engine
    from app.core.redis import close_redis

    await close_redis()
    await dispose_engine()
    from app.monitoring import runtime

    runtime.reset()  # metrics/log singletons hold loop-bound state


@pytest.fixture
async def db():
    """A raw asyncpg connection for arranging data and asserting on state."""
    conn = await asyncpg.connect(_raw_dsn())
    try:
        yield conn
    finally:
        await conn.close()


@pytest.fixture
def app():
    return create_app()


@pytest.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------- auth helpers
PASSWORD = "password123"


@pytest.fixture
def make_user(db):
    """Insert a user directly and return its id."""
    from app.auth.security import hash_password

    hashed = hash_password(PASSWORD)  # one hash per test is enough

    async def _make(email: str, role: str = "user", active: bool = True) -> int:
        return await db.fetchval(
            """INSERT INTO users (email, password_hash, display_name, role, is_active)
               VALUES ($1, $2, $1, $3, $4) RETURNING id""",
            email,
            hashed,
            role,
            active,
        )

    return _make


@pytest.fixture
def login(client):
    """Log in through the API and return an Authorization header."""

    async def _login(email: str, password: str = PASSWORD) -> dict[str, str]:
        r = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return _login


# ----------------------------------------------------------- real servers (WS)
@pytest.fixture
async def servers():
    """Start N real uvicorn API replicas in this event loop; returns ws:// base URLs.

    httpx cannot speak WebSocket, so WebSocket tests talk to real servers.
    """
    import contextlib

    import uvicorn

    running: list = []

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
