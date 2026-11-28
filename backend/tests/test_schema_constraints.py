"""The database constraints that later phases rely on for correctness.

These run against the schema produced by the real migrations.
"""

import asyncpg
import pytest


async def _event_with_seat(db) -> tuple[int, int, int]:
    user_id = await db.fetchval(
        "INSERT INTO users (email, password_hash) VALUES ('u@x', 'h') RETURNING id"
    )
    event_id = await db.fetchval(
        """INSERT INTO events (owner_id, title, category, venue, sale_start_at, sale_end_at)
           VALUES ($1, 'Show', 'concert', 'Arena', now(), now() + interval '1 day')
           RETURNING id""",
        user_id,
    )
    zone_id = await db.fetchval(
        "INSERT INTO zones (event_id, zone_code, price) VALUES ($1, 'A', 1000) RETURNING id",
        event_id,
    )
    seat_id = await db.fetchval(
        """INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number)
           VALUES ($1, $2, 'A', '1', 1) RETURNING id""",
        event_id,
        zone_id,
    )
    return user_id, event_id, seat_id


async def _order(db, user_id: int, event_id: int) -> int:
    return await db.fetchval(
        """INSERT INTO orders (user_id, event_id, status, quantity, subtotal, service_fee,
                               total, hold_expires_at)
           VALUES ($1, $2, 'pending_payment', 1, 1000, 50, 1050, now())
           RETURNING id""",
        user_id,
        event_id,
    )


async def _item(db, order_id: int, event_id: int, seat_id: int, active: bool = True) -> None:
    await db.execute(
        """INSERT INTO order_items (order_id, event_id, seat_id, zone_code, unit_price, is_active)
           VALUES ($1, $2, $3, 'A', 1000, $4)""",
        order_id,
        event_id,
        seat_id,
        active,
    )


async def test_seat_position_is_unique_per_event(db):
    _, event_id, _ = await _event_with_seat(db)
    zone_id = await db.fetchval("SELECT id FROM zones WHERE event_id = $1", event_id)
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute(
            """INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number)
               VALUES ($1, $2, 'A', '1', 1)""",
            event_id,
            zone_id,
        )


async def test_a_seat_cannot_be_in_two_active_orders(db):
    user_id, event_id, seat_id = await _event_with_seat(db)
    await _item(db, await _order(db, user_id, event_id), event_id, seat_id)
    with pytest.raises(asyncpg.UniqueViolationError) as exc:
        await _item(db, await _order(db, user_id, event_id), event_id, seat_id)
    assert exc.value.constraint_name == "order_items_active_seat_uq"


async def test_a_released_seat_can_be_sold_again(db):
    user_id, event_id, seat_id = await _event_with_seat(db)
    await _item(db, await _order(db, user_id, event_id), event_id, seat_id, active=False)
    await _item(db, await _order(db, user_id, event_id), event_id, seat_id)  # no error


async def test_order_quantity_must_be_between_1_and_4(db):
    user_id, event_id, _ = await _event_with_seat(db)
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            """INSERT INTO orders (user_id, event_id, status, quantity, subtotal, service_fee,
                                   total, hold_expires_at)
               VALUES ($1, $2, 'pending_payment', 5, 0, 0, 0, now())""",
            user_id,
            event_id,
        )


async def test_event_with_orders_cannot_be_deleted(db):
    user_id, event_id, _ = await _event_with_seat(db)
    await _order(db, user_id, event_id)
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db.execute("DELETE FROM events WHERE id = $1", event_id)


async def test_event_sale_window_must_be_positive(db):
    user_id = await db.fetchval(
        "INSERT INTO users (email, password_hash) VALUES ('v@x', 'h') RETURNING id"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await db.execute(
            """INSERT INTO events (owner_id, title, category, venue, sale_start_at, sale_end_at)
               VALUES ($1, 'Bad', 'c', 'v', now(), now() - interval '1 hour')""",
            user_id,
        )


async def test_same_file_cannot_create_two_import_jobs_for_one_event(db):
    user_id, event_id, _ = await _event_with_seat(db)
    sql = """INSERT INTO import_jobs (event_id, created_by, file_sha256, file_format)
             VALUES ($1, $2, 'abc', 'csv')"""
    await db.execute(sql, event_id, user_id)
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute(sql, event_id, user_id)


async def test_email_is_unique_case_insensitively(db):
    await db.execute("INSERT INTO users (email, password_hash) VALUES ('A@x.com', 'h')")
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute("INSERT INTO users (email, password_hash) VALUES ('a@X.com', 'h')")


async def test_every_foreign_key_has_a_usable_index(db):
    """Deleting a referenced row checks the referencing table; without a full
    (non-partial) index whose first column is the FK column, that check scans
    the whole table once per deleted row. order_items(seat_id) lacked one, and
    deleting a 10,000-seat event next to 1.25 M order lines hung (LOADTEST.md §8.6).
    Tables whose FK columns only ever point at a handful of rows are exempt."""
    exempt = {("alerts", "acked_by"), ("audit_logs", "actor_id"),
              ("import_jobs", "created_by")}  # fmt: skip
    rows = await db.fetch(
        """SELECT c.conrelid::regclass::text AS tbl, a.attname AS col
           FROM pg_constraint c
           JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
           WHERE c.contype = 'f' AND array_length(c.conkey, 1) = 1
             AND NOT EXISTS (
                 SELECT 1 FROM pg_index i
                 WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]
                   AND i.indpred IS NULL)"""
    )
    missing = {(r["tbl"], r["col"]) for r in rows} - exempt
    assert missing == set()


@pytest.mark.parametrize(
    ("table", "column"),
    [
        # payment callback / cancel / expiry find an order's seats by order_id
        ("seats", "order_id"),
        # "which processes are alive": monitoring page and instance_silent alert
        ("metrics_per_second", "db_received_at"),
        # pending refunds: monitoring page every second, payments_need_refund alert
        ("payments", "updated_at"),
    ],
)
async def test_hot_lookups_have_an_index(db, table, column):
    """Lookups that load test A found scanning whole tables (LOADTEST.md §8.8):
    the column must lead some index."""
    found = await db.fetchval(
        """SELECT count(*) FROM pg_index i
           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
           WHERE i.indrelid = $1::regclass AND a.attname = $2""",
        table,
        column,
    )
    assert found >= 1, f"{table}({column}) has no index"


async def test_event_reads_plan_with_actual_parameters_for_that_transaction_only():
    """Generic plans ignore parameter values; with seats spread very unevenly
    over events, "count seats of event $1" became a full parallel scan
    (LOADTEST.md §8.13). Event reads plan per call, but only inside their own
    transaction: on the buying path a custom plan trusted stale statistics and
    scanned every order of a just-opened sale (§8.14)."""
    from sqlalchemy import text

    from app.core.db import get_sessionmaker, plan_with_actual_values

    show = text("SHOW plan_cache_mode")
    async with get_sessionmaker()() as session:
        assert (await session.execute(show)).scalar_one() == "auto"
        await plan_with_actual_values(session)
        assert (await session.execute(show)).scalar_one() == "force_custom_plan"
        await session.commit()
        assert (await session.execute(show)).scalar_one() == "auto"
