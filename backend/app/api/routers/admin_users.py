"""Admin: user roles and active state (F6-01)."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.auth.deps import AdminOnly
from app.auth.service import USER_COLUMNS, Principal
from app.core.db import get_session
from app.core.errors import AppError
from app.core.pagination import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    Page,
    decode_cursor,
    encode_cursor,
    fingerprint,
)
from app.schemas.users import Role, UserOut, UserPatchIn

router = APIRouter(prefix="/admin/users", tags=["admin"])


@router.get("", response_model=Page[UserOut], summary="List users (cursor pagination by id)")
async def list_users(
    role: Role | None = None,
    is_active: bool | None = None,
    q: str | None = Query(None, max_length=100, description="Substring of email or name"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, max_length=2048),
    _: Principal = AdminOnly,
    session: AsyncSession = Depends(get_session),
):
    fp = fingerprint(role=role, is_active=is_active, q=q)
    after = decode_cursor(cursor, fp)
    where = ["TRUE"]
    params: dict = {"limit": limit + 1}
    if role is not None:
        where.append("role = :role")
        params["role"] = role
    if is_active is not None:
        where.append("is_active = :active")
        params["active"] = is_active
    if q:
        where.append("(email ILIKE :q OR display_name ILIKE :q)")
        params["q"] = f"%{q}%"
    if after is not None:
        where.append("id > :after")
        try:
            params["after"] = int(after[0])
        except (ValueError, TypeError, IndexError, OverflowError) as exc:
            raise AppError(422, "INVALID_CURSOR", "Invalid cursor") from exc
    rows = (
        await session.execute(
            text(
                f"SELECT {USER_COLUMNS} FROM users WHERE {' AND '.join(where)} "
                "ORDER BY id LIMIT :limit"
            ),
            params,
        )
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor([rows[-1].id], fp) if has_more else None
    return Page[UserOut](
        items=[UserOut.model_validate(r) for r in rows], next_cursor=next_cursor, has_more=has_more
    )


@router.patch(
    "/{user_id}",
    response_model=UserOut,
    summary="Change a user's role or active state; their existing tokens stop working",
    responses={
        404: {"description": "User not found"},
        409: {"description": "Would remove the last active admin (`LAST_ADMIN`)"},
    },
)
async def patch_user(
    user_id: int,
    body: UserPatchIn,
    actor: Principal = AdminOnly,
    session: AsyncSession = Depends(get_session),
):
    row = await service.update_user(session, actor, user_id, body.role, body.is_active)
    return UserOut.model_validate(row)
