"""Prepare a load test: one on-sale event and many logged-in buyers (LT-01, LT-02).

    docker compose exec -T api python -m bench.loadtest_prep --seats 10000 --users 3000 \
        > loadtest/work/fixture.json

Prints one JSON document (the fixture) on stdout; progress goes to stderr.

* The event is published and on sale now, with four priced zones and
  ``--seats`` seats in rows of 50.
* Every buyer gets a real server-side session and a signed access token, made
  here directly instead of through ``POST /auth/login``: 3,000 logins would
  spend minutes in argon2 and make login, not ticketing, the thing measured
  (the plan calls for tokens prepared in advance). The tokens are checked by
  the API exactly like any other (signature, session, token_version).
* Accounts are tagged ``lt-<tag>-<n>@load.test`` so runs never collide and
  ``--cleanup`` can remove everything from earlier runs.
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg

from app.auth.security import encode_access_token, hash_password
from app.core.config import get_settings

ZONES = [("VIP", "搖滾區", 4800, 0.10), ("A", "看台 A 區", 3200, 0.30),
         ("B", "看台 B 區", 1800, 0.30), ("C", "看台 C 區", 1200, 0.30)]  # fmt: skip
ROW_SIZE = 50


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


async def make_event(conn: asyncpg.Connection, owner_id: int, seats: int, title: str) -> dict:
    counts = [int(seats * share) for *_, share in ZONES]
    counts[-1] += seats - sum(counts)
    async with conn.transaction():
        event_id = await conn.fetchval(
            """INSERT INTO events (owner_id, title, description, category, venue,
                                   sale_start_at, sale_end_at, status, published_at)
               VALUES ($1, $2, 'load test', 'concert', '台北小巨蛋',
                       now() - interval '1 minute', now() + interval '1 day',
                       'published', now()) RETURNING id""",
            owner_id, title,
        )  # fmt: skip
        for (code, name, price, _), n in zip(ZONES, counts, strict=True):
            zone_id = await conn.fetchval(
                "INSERT INTO zones (event_id, zone_code, name, price) VALUES ($1,$2,$3,$4) "
                "RETURNING id",
                event_id, code, name, price,
            )  # fmt: skip
            await conn.execute(
                """INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number)
                   SELECT $1, $2, $3, 'R' || ((k - 1) / $5 + 1), ((k - 1) % $5) + 1
                   FROM generate_series(1, $4::int) k""",
                event_id, zone_id, code, n, ROW_SIZE,
            )  # fmt: skip
    await conn.execute("ANALYZE seats")
    rows = await conn.fetch(
        "SELECT id, zone_code FROM seats WHERE event_id = $1 ORDER BY id", event_id
    )
    return {
        "event_id": event_id,
        "seats": len(rows),
        "zones": {code: price for code, _, price, _ in ZONES},
        "seat_ids": [r["id"] for r in rows],
    }


async def make_buyers(conn: asyncpg.Connection, n: int, tag: str) -> list[str]:
    s = get_settings()
    pw_hash = hash_password(uuid.uuid4().hex)  # one hash for all: nobody logs in with it
    expires_at = datetime.now(UTC) + timedelta(seconds=s.access_token_ttl_seconds)
    ids = await conn.fetch(
        """INSERT INTO users (email, password_hash, display_name, role)
           SELECT 'lt-' || $1 || '-' || i || '@load.test', $2, 'load ' || i, 'user'
           FROM generate_series(1, $3::int) i
           RETURNING id, token_version""",
        tag, pw_hash, n,
    )  # fmt: skip
    sessions = [(str(uuid.uuid4()), r["id"], r["token_version"]) for r in ids]
    await conn.executemany(
        "INSERT INTO sessions (id, user_id, expires_at, user_agent) "
        "VALUES ($1, $2, $3, 'loadtest')",
        [(sid, uid, expires_at) for sid, uid, _ in sessions],
    )
    return [encode_access_token(uid, sid, ver, "user", expires_at) for sid, uid, ver in sessions]


async def cleanup(conn: asyncpg.Connection) -> None:
    """Remove the events and accounts of earlier load tests."""
    users = "SELECT id FROM users WHERE email LIKE 'lt-%@load.test'"
    events = "SELECT id FROM events WHERE description = 'load test'"
    orders = f"SELECT id FROM orders WHERE event_id IN ({events})"
    async with conn.transaction():
        for sql in (
            f"DELETE FROM payments WHERE order_id IN ({orders})",
            f"DELETE FROM order_items WHERE event_id IN ({events})",
            f"DELETE FROM orders WHERE event_id IN ({events}) OR user_id IN ({users})",
            f"DELETE FROM seat_events WHERE event_id IN ({events})",
            f"DELETE FROM outbox WHERE event_id IN ({events})",
            f"DELETE FROM events WHERE id IN ({events})",
            f"DELETE FROM idempotency_keys WHERE user_id IN ({users})",
            f"DELETE FROM sessions WHERE user_id IN ({users})",
            f"DELETE FROM users WHERE id IN ({users})",
        ):  # fmt: skip
            await conn.execute(sql)


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--seats", type=int, default=10_000)
    p.add_argument("--users", type=int, default=3_000)
    p.add_argument("--title", default="壓測活動")
    p.add_argument("--cleanup", action="store_true", help="first delete earlier load-test data")
    args = p.parse_args()

    dsn = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        if args.cleanup:
            await cleanup(conn)
            log("removed earlier load-test data")
        owner_id = await conn.fetchval(
            "SELECT id FROM users WHERE role = 'admin' AND is_active ORDER BY id LIMIT 1"
        )
        t0 = time.perf_counter()
        event = await make_event(conn, owner_id, args.seats, args.title)
        tag = uuid.uuid4().hex[:6]
        tokens = await make_buyers(conn, args.users, tag)
        log(f"event {event['event_id']}: {event['seats']:,} seats; {len(tokens):,} buyers "
            f"({time.perf_counter() - t0:.1f}s)")  # fmt: skip
    finally:
        await conn.close()
    s = get_settings()
    json.dump(
        {**event, "tokens": tokens, "seat_hold_seconds": s.seat_hold_seconds,
         "max_tickets_per_user": s.max_tickets_per_user_per_event,
         "created_at": datetime.now(UTC).isoformat()},
        sys.stdout,
    )  # fmt: skip


if __name__ == "__main__":
    asyncio.run(main())
