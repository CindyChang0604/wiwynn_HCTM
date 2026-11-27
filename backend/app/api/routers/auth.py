"""Registration, login, logout and the current user (F1-01, F1-02)."""

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.auth.deps import CurrentUser
from app.auth.service import USER_COLUMNS, Principal
from app.core.db import get_session
from app.schemas.users import LoginIn, RegisterIn, TokenOut, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    status_code=201,
    response_model=UserOut,
    summary="Register a new account (role: user)",
    responses={409: {"description": "Email already registered (`EMAIL_TAKEN`)"}},
)
async def register(body: RegisterIn, session: AsyncSession = Depends(get_session)):
    return await service.register(session, body.email, body.password, body.display_name)


@router.post(
    "/login",
    response_model=TokenOut,
    summary="Log in and receive an access token",
    responses={
        401: {"description": "Wrong email or password (`INVALID_CREDENTIALS`)"},
        403: {"description": "Account disabled (`USER_DISABLED`)"},
    },
)
async def login(body: LoginIn, request: Request, session: AsyncSession = Depends(get_session)):
    token, expires_in, user = await service.login(
        session, body.email, body.password, request.headers.get("user-agent")
    )
    return TokenOut(access_token=token, expires_in=expires_in, user=UserOut.model_validate(user))


@router.post(
    "/logout",
    status_code=204,
    summary="Log out: the current token stops working immediately",
)
async def logout(
    principal: Principal = CurrentUser, session: AsyncSession = Depends(get_session)
) -> Response:
    await service.logout(session, principal)
    return Response(status_code=204)


@router.get("/me", response_model=UserOut, summary="The current user")
async def me(principal: Principal = CurrentUser, session: AsyncSession = Depends(get_session)):
    return (
        await session.execute(
            text(f"SELECT {USER_COLUMNS} FROM users WHERE id = :id"), {"id": principal.id}
        )
    ).one()
