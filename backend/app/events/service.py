"""Event and zone management (F2-01 ... F2-08).

Visibility: published events are visible to every authenticated user; drafts
only to their owner and admins (others get 404, so a draft's existence is not
leaked).
"""

import json
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import ensure_owner_or_admin
from app.auth.service import Principal
from app.core.config import get_settings
from app.core.db import plan_with_actual_values
from app.core.errors import AppError
from app.core.pagination import decode_cursor, encode_cursor, fingerprint
from app.events.richtext import sanitize_description
from app.schemas.events import EventCreate, EventPatch

_EVENT_SELECT = """
SELECT e.id, e.owner_id, e.title, e.description, e.cover_image_id, e.category, e.venue,
       e.sale_start_at, e.sale_end_at, e.status, e.version, e.published_at,
       e.created_at, e.updated_at,
       (SELECT count(*) FROM seats s WHERE s.event_id = e.id) AS seat_count,
       COALESCE((SELECT json_agg(json_build_object(
                    'zone_code', z.zone_code, 'name', z.name, 'price', z.price)
                    ORDER BY z.zone_code)
                 FROM zones z WHERE z.event_id = e.id), '[]'::json) AS zones
FROM events e
"""

_VISIBLE = "(e.status = 'published' OR e.owner_id = :me OR :is_admin)"

# One pass over the event's seats (index seats_alloc_idx leads with event_id).
_SEAT_STATS = """,
       (SELECT json_build_object(
                 'available', count(*) FILTER (WHERE s.status = 'available'),
                 'held', count(*) FILTER (WHERE s.status = 'held'),
                 'sold', count(*) FILTER (WHERE s.status = 'sold'))
        FROM seats s WHERE s.event_id = e.id) AS seat_stats"""

# sort key -> (column, direction)
_SORTS: dict[str, tuple[str, str]] = {
    "sale_start_at": ("sale_start_at", "ASC"),
    "-sale_start_at": ("sale_start_at", "DESC"),
    "created_at": ("created_at", "ASC"),
    "-created_at": ("created_at", "DESC"),
    "title": ("title", "ASC"),
    "-title": ("title", "DESC"),
}


def _row_to_dict(row) -> dict[str, Any]:
    d = dict(row._mapping)
    d["cover_image_url"] = f"/api/v1/events/{d['id']}/cover" if d.get("cover_image_id") else None
    if isinstance(d["zones"], str):
        d["zones"] = json.loads(d["zones"])
    if isinstance(d.get("seat_stats"), str):
        d["seat_stats"] = json.loads(d["seat_stats"])
    return d


async def get_event(session: AsyncSession, principal: Principal, event_id: int) -> dict:
    await plan_with_actual_values(session)  # seat count of one event (§8.13)
    row = (
        await session.execute(
            text(_EVENT_SELECT + f"WHERE e.id = :id AND {_VISIBLE}"),
            {"id": event_id, "me": principal.id, "is_admin": principal.is_admin},
        )
    ).first()
    if row is None:
        raise AppError(404, "NOT_FOUND", "Event not found")
    return _row_to_dict(row)


async def ensure_visible(session: AsyncSession, principal: Principal, event_id: int) -> None:
    """404 unless the event exists and this user may see it.

    For hot paths that need only the permission, not the event: a WebSocket
    connection, a gap fill, a seat-map snapshot. ``get_event`` also counts the
    event's seats, which 2,000 viewers connecting at once turned into 20 million
    row reads and a saturated database (load test B, LOADTEST.md §8).
    """
    found = (
        await session.execute(
            text(f"SELECT 1 FROM events e WHERE e.id = :id AND {_VISIBLE}"),
            {"id": event_id, "me": principal.id, "is_admin": principal.is_admin},
        )
    ).first()
    if found is None:
        raise AppError(404, "NOT_FOUND", "Event not found")


async def create_event(session: AsyncSession, principal: Principal, body: EventCreate) -> dict:
    event_id = (
        await session.execute(
            text("""INSERT INTO events (owner_id, title, description, category, venue,
                                        sale_start_at, sale_end_at)
                    VALUES (:owner, :title, :desc, :cat, :venue, :start, :end)
                    RETURNING id"""),
            {
                "owner": principal.id,
                "title": body.title,
                "desc": body.description,
                "cat": body.category,
                "venue": body.venue,
                "start": body.sale_start_at,
                "end": body.sale_end_at,
            },
        )
    ).scalar_one()
    await session.execute(
        text("UPDATE events SET description = :description WHERE id = :id"),
        {"id": event_id, "description": sanitize_description(body.description, event_id)},
    )
    await session.execute(
        text("INSERT INTO zones (event_id, zone_code, name, price) VALUES (:e, :c, :n, :p)"),
        [{"e": event_id, "c": z.zone_code, "n": z.name, "p": z.price} for z in body.zones],
    )
    await session.commit()
    return await get_event(session, principal, event_id)


async def list_events(
    session: AsyncSession,
    principal: Principal,
    *,
    limit: int,
    cursor: str | None,
    sort: str,
    category: str | None,
    venue: str | None,
    status: str | None,
    mine: bool,
    q: str | None,
    sale_from: datetime | None,
    sale_to: datetime | None,
    seat_stats: bool = False,
) -> tuple[list[dict], str | None]:
    """Keyset pagination: rows strictly after the cursor's (sort value, id).

    ``seat_stats`` adds available / held / sold counts per event for the
    management page. Off by default: the public list does not pay for it."""
    fp = fingerprint(
        sort=sort, category=category, venue=venue, status=status, mine=mine, q=q,
        sale_from=sale_from, sale_to=sale_to,
    )  # fmt: skip
    after = decode_cursor(cursor, fp)
    col, direction = _SORTS[sort]
    params: dict[str, Any] = {
        "me": principal.id,
        "is_admin": principal.is_admin,
        "limit": limit + 1,
    }
    where = [_VISIBLE]
    if category:
        where.append("e.category = :category")
        params["category"] = category
    if venue:
        where.append("e.venue = :venue")
        params["venue"] = venue
    if status:
        where.append("e.status = :status")
        params["status"] = status
    if mine:
        where.append("e.owner_id = :me")
    if q:
        where.append("(e.title ILIKE :q OR e.description ILIKE :q)")
        params["q"] = f"%{q}%"
    if sale_from:
        where.append("e.sale_start_at >= :sale_from")
        params["sale_from"] = sale_from
    if sale_to:
        where.append("e.sale_start_at < :sale_to")
        params["sale_to"] = sale_to
    if after is not None:
        op = ">" if direction == "ASC" else "<"
        where.append(f"(e.{col}, e.id) {op} (:after_v, :after_id)")
        try:
            params["after_v"] = after[0] if col == "title" else datetime.fromisoformat(after[0])
            params["after_id"] = int(after[1])
        except (ValueError, TypeError, IndexError) as exc:
            raise AppError(422, "INVALID_CURSOR", "Invalid cursor") from exc

    select = _EVENT_SELECT
    if seat_stats:
        await plan_with_actual_values(session)  # seat counts per event (§8.13)
        select = select.replace("\nFROM events e\n", _SEAT_STATS + "\nFROM events e\n")
    sql = (
        select
        + "WHERE "
        + " AND ".join(where)
        + f" ORDER BY e.{col} {direction}, e.id {direction} LIMIT :limit"
    )
    rows = [_row_to_dict(r) for r in (await session.execute(text(sql), params)).all()]
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more:
        last = rows[-1]
        value = last[col].isoformat() if isinstance(last[col], datetime) else last[col]
        next_cursor = encode_cursor([value, last["id"]], fp)
    return rows, next_cursor


async def _lock_for_change(session: AsyncSession, principal: Principal, event_id: int):
    """Lock the event row, then check visibility and ownership."""
    row = (
        await session.execute(
            text("SELECT id, owner_id, status, version FROM events WHERE id = :id FOR UPDATE"),
            {"id": event_id},
        )
    ).first()
    if row is None or (
        row.status != "published" and row.owner_id != principal.id and not principal.is_admin
    ):
        raise AppError(404, "NOT_FOUND", "Event not found")
    ensure_owner_or_admin(principal, row.owner_id)
    return row


def _check_version(current: int, expected: int) -> None:
    if current != expected:
        raise AppError(
            412,
            "VERSION_MISMATCH",
            "Event was modified by someone else",
            f"You edited version {expected}, but the current version is {current}. "
            "Reload and apply your change again.",
        )


async def update_event(
    session: AsyncSession, principal: Principal, event_id: int, body: EventPatch, if_match: int
) -> dict:
    current = await _lock_for_change(session, principal, event_id)
    _check_version(current.version, if_match)

    fields = body.model_dump(exclude_unset=True, exclude={"zones"})
    if "description" in fields and fields["description"] is not None:
        fields["description"] = sanitize_description(fields["description"], event_id)
    if body.zones is not None and current.status != "draft":
        raise AppError(
            409, "INVALID_STATE", "Zones are locked",
            "Zones and prices cannot change after the event is published.",
        )  # fmt: skip

    sets = [f"{k} = :{k}" for k in fields]
    params = {**fields, "id": event_id}
    try:
        await session.execute(
            text(
                "UPDATE events SET "
                + ", ".join([*sets, "version = version + 1", "updated_at = now()"])
                + " WHERE id = :id"
            ),
            params,
        )
        if body.zones:
            await session.execute(
                text("""INSERT INTO zones (event_id, zone_code, name, price)
                        VALUES (:e, :c, :n, :p)
                        ON CONFLICT (event_id, zone_code)
                        DO UPDATE SET name = EXCLUDED.name, price = EXCLUDED.price"""),
                [{"e": event_id, "c": z.zone_code, "n": z.name, "p": z.price} for z in body.zones],
            )
        await session.commit()
    except IntegrityError as exc:  # sale_end_at <= sale_start_at after a partial update
        await session.rollback()
        raise AppError(
            422, "VALIDATION_ERROR", "Invalid sale window",
            "sale_end_at must be later than sale_start_at.",
        ) from exc  # fmt: skip
    return await get_event(session, principal, event_id)


async def delete_event(
    session: AsyncSession, principal: Principal, event_id: int, if_match: int
) -> None:
    current = await _lock_for_change(session, principal, event_id)
    _check_version(current.version, if_match)
    # The FK orders.event_id ON DELETE RESTRICT is the real guarantee: even an
    # order committed between our check and the delete makes the delete fail.
    has_orders = (
        await session.execute(
            text("SELECT EXISTS (SELECT 1 FROM orders WHERE event_id = :id)"), {"id": event_id}
        )
    ).scalar_one()
    if has_orders:
        raise AppError(409, "EVENT_HAS_ORDERS", "Event has orders and cannot be deleted")
    try:
        await session.execute(text("DELETE FROM events WHERE id = :id"), {"id": event_id})
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(409, "EVENT_HAS_ORDERS", "Event has orders and cannot be deleted") from exc


async def publish_event(session: AsyncSession, principal: Principal, event_id: int) -> dict:
    current = await _lock_for_change(session, principal, event_id)
    if current.status != "draft":
        raise AppError(409, "INVALID_STATE", "Event is already published")
    await plan_with_actual_values(session)  # seat count of one event (§8.13)
    blockers = (
        await session.execute(
            text("""SELECT
                      (SELECT count(*) FROM seats WHERE event_id = :id) AS seats,
                      (SELECT count(*) FROM import_jobs
                        WHERE event_id = :id AND status IN ('queued', 'running')) AS imports"""),
            {"id": event_id},
        )
    ).one()
    if blockers.seats == 0:
        raise AppError(409, "INVALID_STATE", "Cannot publish", "Import seats before publishing.")
    if blockers.imports > 0:
        raise AppError(
            409, "INVALID_STATE", "Cannot publish", "Wait for the running seat import to finish."
        )
    await session.execute(
        text("""UPDATE events SET status = 'published', published_at = now(),
                                  version = version + 1, updated_at = now()
                WHERE id = :id"""),
        {"id": event_id},
    )
    await session.commit()
    return await get_event(session, principal, event_id)


async def seat_map(session: AsyncSession, principal: Principal, event_id: int) -> dict:
    event = await get_event(session, principal, event_id)
    map_limit = get_settings().seat_map_max_seats
    if event["seat_count"] > map_limit:
        raise AppError(
            413,
            "SEAT_MAP_TOO_LARGE",
            "Seat map is too large",
            f"This event has more than {map_limit:,} seats; use zone-based booking.",
        )
    await session.commit()
    # Read seq and seats in one snapshot so the seq matches the seat states
    # (the client resumes real-time updates from exactly this seq; Q4.2).
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    seq = (
        await session.execute(text("SELECT last_seq FROM events WHERE id = :id"), {"id": event_id})
    ).scalar_one()
    seats = (
        await session.execute(
            text("""SELECT id, zone_code, row_label, seat_number, status FROM seats
                    WHERE event_id = :id ORDER BY zone_code, row_label, seat_number
                    LIMIT :limit"""),
            {"id": event_id, "limit": map_limit + 1},
        )
    ).all()
    await session.commit()
    return {
        "event_id": event_id,
        "seq": seq,
        "zones": event["zones"],
        "seats": [dict(r._mapping) for r in seats],
    }


async def seat_changes(
    session: AsyncSession, principal: Principal, event_id: int, since_seq: int, limit: int
) -> dict:
    """Missed seat changes after ``since_seq`` (gap fill, DESIGN.md Q4.2)."""
    from app.realtime import replay

    await ensure_visible(session, principal, event_id)
    newest = await replay.last_seq(session, event_id)
    if since_seq > newest:
        raise AppError(
            422,
            "SEQ_AHEAD",
            "since_seq is ahead of the event",
            f"The newest seq of this event is {newest}; reload the seat map.",
        )
    changes = await replay.changes_since(session, event_id, since_seq, newest, limit)
    await session.commit()
    last_returned = changes[-1]["seq"] if changes else since_seq
    return {
        "event_id": event_id,
        "since_seq": since_seq,
        "last_seq": newest,
        "changes": changes,
        "has_more": last_returned < newest,
    }
