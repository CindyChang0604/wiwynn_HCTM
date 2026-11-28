"""Events, zones and the seat map (F2-01 ... F2-08)."""

from datetime import datetime

from fastapi import APIRouter, Depends, File, Header, Query, Response, UploadFile
from fastapi.responses import Response as RawResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CanCreate, CurrentUser, ensure_owner_or_admin
from app.auth.service import Principal
from app.core.config import get_settings
from app.core.db import get_session
from app.core.errors import AppError
from app.core.etag import etag, parse_if_match
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, Page
from app.events import service
from app.realtime.replay import MAX_REPLAY
from app.schemas.events import (
    EventCreate,
    EventOut,
    EventPatch,
    EventStatus,
    SeatChangesOut,
    SeatMapOut,
    SortKey,
)

router = APIRouter(prefix="/events", tags=["events"])
_IMAGE_LIMIT = 5 * 1024 * 1024


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


_IF_MATCH = Header(
    None,
    alias="If-Match",
    description='The ETag from your last GET of this event, e.g. `"3"`.',
)


@router.get("", response_model=Page[EventOut], summary="List events")
async def list_events(
    sort: SortKey = Query("sale_start_at", description="Prefix with `-` for descending."),
    category: str | None = None,
    venue: str | None = None,
    status: EventStatus | None = None,
    mine: bool = Query(False, description="Only events I created."),
    seat_stats: bool = Query(
        False, description="Include available / held / sold seat counts (management page)."
    ),
    q: str | None = Query(None, max_length=100, description="Search title and description."),
    sale_from: datetime | None = Query(None, description="sale_start_at >= this time"),
    sale_to: datetime | None = Query(None, description="sale_start_at < this time"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, max_length=2048),
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """Published events, plus your own drafts (admins see every draft).

    Cursor pagination: pages never repeat or skip rows while events are being
    created, because each page continues strictly after the previous page's
    last (sort value, id)."""
    rows, next_cursor = await service.list_events(
        session, principal, limit=limit, cursor=cursor, sort=sort, category=category,
        venue=venue, status=status, mine=mine, q=q, sale_from=sale_from, sale_to=sale_to,
        seat_stats=seat_stats,
    )  # fmt: skip
    return Page[EventOut](items=rows, next_cursor=next_cursor, has_more=next_cursor is not None)


@router.post(
    "",
    status_code=201,
    response_model=EventOut,
    summary="Create an event (draft) with its zones and prices",
)
async def create_event(
    body: EventCreate,
    response: Response,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    event = await service.create_event(session, principal, body)
    response.headers["ETag"] = etag(event["version"])
    response.headers["Location"] = f"/api/v1/events/{event['id']}"
    return event


@router.get("/{event_id}", response_model=EventOut, summary="Get an event (returns ETag)")
async def get_event(
    event_id: int,
    response: Response,
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    event = await service.get_event(session, principal, event_id)
    response.headers["ETag"] = etag(event["version"])
    return event


@router.patch(
    "/{event_id}",
    response_model=EventOut,
    summary="Update an event (owner or admin; requires If-Match)",
    responses={
        412: {"description": "Someone else changed the event first (`VERSION_MISMATCH`)"},
        428: {"description": "If-Match header missing"},
    },
)
async def update_event(
    event_id: int,
    body: EventPatch,
    response: Response,
    if_match: str | None = _IF_MATCH,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    expected = parse_if_match(if_match)
    event = await service.update_event(session, principal, event_id, body, expected)
    response.headers["ETag"] = etag(event["version"])
    return event


@router.post("/{event_id}/images", summary="Upload a description or cover image")
async def upload_event_image(
    event_id: int,
    response: Response,
    file: UploadFile = File(...),
    kind: str = Query("inline", pattern="^(inline|cover)$"),
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    row = (
        await session.execute(
            text("SELECT id, owner_id FROM events WHERE id = :id FOR UPDATE"),
            {"id": event_id},
        )
    ).first()
    if row is None:
        raise AppError(404, "NOT_FOUND", "Event not found")
    ensure_owner_or_admin(principal, row.owner_id)
    data = await file.read(_IMAGE_LIMIT + 1)
    if len(data) > _IMAGE_LIMIT:
        raise AppError(413, "IMAGE_TOO_LARGE", "Image is too large", "Maximum image size is 5 MB.")
    mime_type = _image_type(data)
    if mime_type is None:
        raise AppError(422, "INVALID_IMAGE", "Unsupported image", "Use JPEG, PNG, GIF, or WebP.")
    await session.execute(
        text("""SELECT pg_advisory_xact_lock(
                    hashtextextended(concat('event-media:', CAST(:owner AS text)), 0))"""),
        {"owner": str(row.owner_id)},
    )
    usage = (
        await session.execute(
            text("""SELECT count(*) FILTER (WHERE i.event_id = :event_id) AS event_count,
                           COALESCE(sum(octet_length(i.data)), 0) AS owner_bytes
                    FROM event_images i JOIN events e ON e.id = i.event_id
                    WHERE e.owner_id = :owner"""),
            {"event_id": event_id, "owner": row.owner_id},
        )
    ).one()
    settings = get_settings()
    if usage.event_count >= settings.max_images_per_event:
        raise AppError(
            413,
            "IMAGE_QUOTA_EXCEEDED",
            "Image quota exceeded",
            "This event has reached its image limit.",
        )
    if usage.owner_bytes + len(data) > settings.max_image_storage_per_user_bytes:
        raise AppError(
            413,
            "IMAGE_QUOTA_EXCEEDED",
            "Image quota exceeded",
            "The event owner has reached the image storage limit.",
        )
    image_id = (
        await session.execute(
            text("""INSERT INTO event_images (event_id, mime_type, data)
                       VALUES (:event_id, :mime, :data) RETURNING id"""),
            {"event_id": event_id, "mime": mime_type, "data": data},
        )
    ).scalar_one()
    if kind == "cover":
        version = (
            await session.execute(
                text("""UPDATE events SET cover_image_id = :image_id,
                           version = version + 1, updated_at = now()
                       WHERE id = :id RETURNING version"""),
                {"id": event_id, "image_id": image_id},
            )
        ).scalar_one()
        response.headers["ETag"] = etag(version)
    await session.commit()
    return {
        "id": image_id,
        "url": f"/api/v1/events/{event_id}/images/{image_id}",
        "cover_image_url": f"/api/v1/events/{event_id}/cover" if kind == "cover" else None,
    }


@router.get("/{event_id}/images/{image_id}", include_in_schema=False)
async def get_event_image(
    event_id: int,
    image_id: int,
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    await service.ensure_visible(session, principal, event_id)
    image = (
        await session.execute(
            text("""SELECT mime_type, data FROM event_images
                       WHERE id = :image_id AND event_id = :event_id"""),
            {"image_id": image_id, "event_id": event_id},
        )
    ).first()
    if image is None:
        raise AppError(404, "NOT_FOUND", "Image not found")
    return RawResponse(
        bytes(image.data),
        media_type=image.mime_type,
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/{event_id}/cover", include_in_schema=False)
async def get_event_cover(
    event_id: int,
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    await service.ensure_visible(session, principal, event_id)
    image = (
        await session.execute(
            text("""SELECT i.mime_type, i.data FROM events e
                       JOIN event_images i ON i.id = e.cover_image_id
                       WHERE e.id = :event_id AND i.event_id = e.id"""),
            {"event_id": event_id},
        )
    ).first()
    if image is None:
        raise AppError(404, "NOT_FOUND", "Image not found")
    return RawResponse(
        bytes(image.data),
        media_type=image.mime_type,
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


@router.delete(
    "/{event_id}",
    status_code=204,
    summary="Delete an event (owner or admin; requires If-Match; refused if it has orders)",
    responses={409: {"description": "The event has orders (`EVENT_HAS_ORDERS`)"}},
)
async def delete_event(
    event_id: int,
    if_match: str | None = _IF_MATCH,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
) -> Response:
    await service.delete_event(session, principal, event_id, parse_if_match(if_match))
    return Response(status_code=204)


@router.post(
    "/{event_id}/publish",
    response_model=EventOut,
    summary="Publish a draft; tickets go on sale during its sale window",
    responses={409: {"description": "Already published, no seats, or an import is running"}},
)
async def publish_event(
    event_id: int,
    response: Response,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    event = await service.publish_event(session, principal, event_id)
    response.headers["ETag"] = etag(event["version"])
    return event


@router.get(
    "/{event_id}/seats",
    response_model=SeatMapOut,
    summary="Seat map snapshot with the sequence number to resume live updates from",
)
async def seat_map(
    event_id: int,
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    return await service.seat_map(session, principal, event_id)


@router.get(
    "/{event_id}/seat-changes",
    response_model=SeatChangesOut,
    summary="Seat changes after a seq (fill a gap in the live stream)",
    responses={422: {"description": "since_seq is ahead of the event (SEQ_AHEAD)"}},
)
async def seat_changes(
    event_id: int,
    since_seq: int = Query(..., ge=0, description="The last seq you applied."),
    limit: int = Query(MAX_REPLAY, ge=1, le=MAX_REPLAY),
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    return await service.seat_changes(session, principal, event_id, since_seq, limit)
