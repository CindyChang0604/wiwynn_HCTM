"""Many concurrent requests on a small connection pool must not starve it (Phase 9).

Found by load-test scenario A: a request that held its own pooled
connection (opened by the auth check on a cache miss) while waiting for a
second one (the idempotency claim) deadlocked the pool as soon as more
requests than connections arrived at once: every connection belonged to a
request that was waiting for another. Nothing completed until the pool
timeout, then everything failed with 500.

The rule: a request never waits for a pooled connection while holding one.
"""

import asyncio
import uuid

import pytest

from app.core.config import get_settings
from app.core.db import dispose_engine
from tests.ordering import on_sale_event

POOL = 2
BUYERS = 8  # 4x the pool


@pytest.fixture
async def small_pool(monkeypatch):
    s = get_settings()
    await dispose_engine()
    monkeypatch.setattr(s, "db_null_pool", False)
    monkeypatch.setattr(s, "db_pool_size", POOL)
    monkeypatch.setattr(s, "db_max_overflow", 0)
    monkeypatch.setattr(s, "db_pool_timeout_seconds", 3.0)
    # Every request checks its token in the database (as on a cold cache,
    # e.g. the first request of thousands of freshly logged-in buyers).
    monkeypatch.setattr(s, "auth_cache_enabled", False)
    yield
    await dispose_engine()


async def test_concurrent_orders_on_a_small_pool_all_succeed(
    client, db, make_user, login, small_pool
):
    owner = await make_user("owner@x.com")
    event_id, _ = await on_sale_event(db, owner, {"A": (1000, 50)})
    headers = []
    for i in range(BUYERS):
        await make_user(f"b{i}@x.com")
        headers.append(await login(f"b{i}@x.com"))

    async def buy(h):
        return await client.post(
            f"/api/v1/events/{event_id}/orders",
            json={"zone_code": "A", "quantity": 1},
            headers={**h, "Idempotency-Key": str(uuid.uuid4())},
        )

    responses = await asyncio.wait_for(asyncio.gather(*(buy(h) for h in headers)), 20)
    assert [r.status_code for r in responses] == [201] * BUYERS
    assert await db.fetchval("SELECT count(*) FROM orders") == BUYERS
