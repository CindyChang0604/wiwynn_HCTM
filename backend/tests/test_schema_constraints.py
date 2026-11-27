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
