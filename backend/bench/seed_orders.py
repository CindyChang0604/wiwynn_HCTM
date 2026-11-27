"""Seed one event with many orders, for the sales-report memory test (F5-04).

    docker compose exec api python -m bench.seed_orders --orders 500000

Everything is generated inside PostgreSQL with ``generate_series`` (a few
statements, no Python loop), so 500,000 orders take well under a minute.

Shape of the data (deterministic, by order number i):
* quantity 1-4 tickets (i % 4 + 1): 1.25 M seats for 500 k orders
* 90 % paid, 5 % pending payment, 5 % cancelled
* each order is a different buyer (the 4-tickets-per-user limit holds)
* four zones with different prices; service fee = 5 % rounded half up
* order times spread over the sale period
The seats of an event that has orders are consistent with them: paid ->
sold, pending -> held, cancelled -> available (and an inactive order item).
"""

import argparse
import asyncio
import time
import uuid

import asyncpg

ZONES = [("VIP", "搖滾區", 4800), ("A", "看台 A 區", 3200), ("B", "看台 B 區", 1800),
         ("C", "看台 C 區", 1200)]  # fmt: skip


async def seed_orders(conn: asyncpg.Connection, n: int, owner_id: int | None = None) -> int:
    """Create a published event with ``n`` orders; returns the event id."""
    tag = uuid.uuid4().hex[:6]
    if owner_id is None:
        owner_id = await conn.fetchval(
            "SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1"
        ) or await conn.fetchval(
            "INSERT INTO users (email, password_hash, role) VALUES ($1, 'x', 'admin') RETURNING id",
            f"seed-owner-{tag}@load.test",
        )  # fmt: skip
    async with conn.transaction():
        event_id = await conn.fetchval(
            """INSERT INTO events (owner_id, title, category, venue, sale_start_at, sale_end_at,
                                   status, published_at)
               VALUES ($1, $2, 'concert', '台北小巨蛋', now() - interval '30 days',
                       now() + interval '30 days', 'published', now()) RETURNING id""",
            owner_id, f"報表壓測活動（{n:,} 筆訂單）",
        )  # fmt: skip
        await conn.executemany(
            "INSERT INTO zones (event_id, zone_code, name, price) VALUES ($1, $2, $3, $4)",
            [(event_id, c, name, p) for c, name, p in ZONES],
        )
        # Order plan: quantity and the first seat number of every order.
        await conn.execute(
            """CREATE TEMP TABLE plan ON COMMIT DROP AS
               SELECT i, (i % 4) + 1 AS q,
                      sum((i % 4) + 1) OVER (ORDER BY i) - ((i % 4) + 1) AS off,
                      CASE WHEN i % 20 = 0 THEN 'cancelled'
                           WHEN i % 20 = 1 THEN 'pending_payment'
                           ELSE 'paid' END AS status
               FROM generate_series(1, $1::int) i""",
            n,
        )
        # Fresh statistics before every join on rows created a moment ago:
        # otherwise the planner believes the tables are empty and picks
        # nested loops (a 20 k-order seed took 170 s instead of 1 s).
        await conn.execute("ANALYZE plan")
        # Seat k (1..total) belongs to the order whose range (off, off+q] holds it.
        await conn.execute(
            """INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number, status)
               SELECT $1, z.id, z.zone_code, 'R' || ((k - 1) / 1000 + 1), ((k - 1) % 1000) + 1,
                      CASE p.status WHEN 'paid' THEN 'sold' WHEN 'pending_payment' THEN 'held'
                                    ELSE 'available' END
               FROM plan p
               CROSS JOIN LATERAL generate_series(p.off + 1, p.off + p.q) k
               JOIN zones z ON z.event_id = $1
                           AND z.zone_code = (ARRAY['VIP','A','B','C'])[(k % 4) + 1]""",
            event_id,
        )
        await conn.execute(
            """INSERT INTO users (email, password_hash, display_name)
               SELECT 'buyer-' || $1 || '-' || i || '@load.test', 'x', 'buyer ' || i
               FROM plan""",
            tag,
        )
        await conn.execute("ANALYZE users, seats")
        await conn.execute(
            """INSERT INTO orders (user_id, event_id, status, quantity, subtotal, service_fee,
                                   total, hold_expires_at, request_id, created_at, updated_at,
                                   paid_at, closed_at)
               SELECT u.id, $1, p.status, p.q, 0, 0, 0,
                      now() + interval '10 minutes', 'seed-' || p.i,
                      now() - interval '30 days' + p.i * interval '1 second',
                      now() - interval '30 days' + p.i * interval '1 second',
                      CASE WHEN p.status = 'paid'
                           THEN now() - interval '30 days' + p.i * interval '1 second'
                                + interval '20 seconds' END,
                      CASE WHEN p.status = 'cancelled' THEN now() END
               FROM plan p
               JOIN users u ON u.email = 'buyer-' || $2 || '-' || p.i || '@load.test'""",
            event_id, tag,
        )  # fmt: skip
        await conn.execute("ANALYZE orders")
        await conn.execute(
            """INSERT INTO order_items (order_id, event_id, seat_id, zone_code, unit_price,
                                        is_active)
               SELECT o.id, $1, s.id, s.zone_code, z.price, o.status <> 'cancelled'
               FROM plan p
               JOIN orders o ON o.event_id = $1 AND o.request_id = 'seed-' || p.i
               CROSS JOIN LATERAL generate_series(p.off + 1, p.off + p.q) k
               JOIN seats s ON s.event_id = $1
                           AND s.zone_code = (ARRAY['VIP','A','B','C'])[(k % 4) + 1]
                           AND s.row_label = 'R' || ((k - 1) / 1000 + 1)
                           AND s.seat_number = ((k - 1) % 1000) + 1
               JOIN zones z ON z.id = s.zone_id""",
            event_id,
        )
        await conn.execute(
            """UPDATE seats s SET order_id = i.order_id
               FROM order_items i WHERE i.seat_id = s.id AND i.is_active AND s.event_id = $1""",
            event_id,
        )
        await conn.execute(
            """UPDATE orders o SET subtotal = x.s, service_fee = floor(x.s * 0.05 + 0.5),
                                   total = x.s + floor(x.s * 0.05 + 0.5)
               FROM (SELECT order_id, sum(unit_price) AS s FROM order_items
                     WHERE event_id = $1 GROUP BY order_id) x
               WHERE o.id = x.order_id""",
            event_id,
        )
    await conn.execute("ANALYZE orders, order_items, seats")
    return event_id


async def _main() -> None:
    from app.core.config import get_settings

    p = argparse.ArgumentParser(description="Seed an event with many orders.")
    p.add_argument("--orders", type=int, default=500_000)
    args = p.parse_args()
    dsn = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        start = time.perf_counter()
        event_id = await seed_orders(conn, args.orders)
        took = time.perf_counter() - start
        paid = await conn.fetchval(
            "SELECT count(*) FROM orders WHERE event_id = $1 AND status = 'paid'", event_id
        )
    finally:
        await conn.close()
    print(f"event {event_id}: {args.orders:,} orders ({paid:,} paid) seeded in {took:.1f}s")


if __name__ == "__main__":
    asyncio.run(_main())
