"""Micro-benchmark: what the immediate-invalidation check costs per request (DQ-5.1).

Measures, for one valid token:
  jwt-only   - decode and verify the JWT signature (what a stateless design pays)
  cache-hit  - JWT + Redis MGET of session/user state (normal path)
  db         - JWT + one indexed PK join on sessions/users (cache miss or disabled)

Usage (with the stack running):
  docker compose exec api python -m bench.bench_auth
"""

import asyncio
import statistics
import time
import uuid

from sqlalchemy import text

from app.auth import cache
from app.auth.security import decode_access_token, encode_access_token, hash_password, token_expiry
from app.auth.service import _load_state, resolve_principal
from app.core.config import get_settings
from app.core.db import db_now, dispose_engine, get_sessionmaker
from app.core.redis import close_redis

N = 2000


def _summary(name: str, samples: list[float]) -> str:
    s = sorted(samples)
    p = lambda q: s[min(len(s) - 1, int(q * len(s)))] * 1e6  # noqa: E731
    mean = statistics.mean(s) * 1e6
    return (
        f"{name:<10} p50={p(0.50):7.1f}µs  p95={p(0.95):7.1f}µs  "
        f"p99={p(0.99):7.1f}µs  mean={mean:7.1f}µs"
    )


async def main() -> None:
    sm = get_sessionmaker()
    async with sm() as session:
        uid = (
            await session.execute(
                text("INSERT INTO users (email, password_hash) VALUES (:e, :h) RETURNING id"),
                {"e": f"bench-{uuid.uuid4().hex[:8]}@x.com", "h": hash_password("x" * 8)},
            )
        ).scalar_one()
        sid = str(uuid.uuid4())
        exp = token_expiry(await db_now(session))
        await session.execute(
            text("INSERT INTO sessions (id, user_id, expires_at) VALUES (:s, :u, :e)"),
            {"s": sid, "u": uid, "e": exp},
        )
        await session.commit()
    token = encode_access_token(uid, sid, 0, "user", exp)

    results = {}
    t = []
    for _ in range(N):
        t0 = time.perf_counter()
        decode_access_token(token)
        t.append(time.perf_counter() - t0)
    results["jwt-only"] = t

    async with sm() as session:
        claims = decode_access_token(token)
        await resolve_principal(session, claims)  # warm the cache
        t = []
        for _ in range(N):
            t0 = time.perf_counter()
            await resolve_principal(session, decode_access_token(token))
            t.append(time.perf_counter() - t0)
        results["cache-hit"] = t

        t = []
        for _ in range(N):
            t0 = time.perf_counter()
            await _load_state(session, decode_access_token(token))
            t.append(time.perf_counter() - t0)
        results["db"] = t

        await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": uid})
        await session.commit()

    s = get_settings()
    print(f"N={N} per path; cache_enabled={cache.enabled()}; ttl={s.auth_cache_ttl_seconds}s")
    for name, samples in results.items():
        print(_summary(name, samples))
    await close_redis()
    await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
