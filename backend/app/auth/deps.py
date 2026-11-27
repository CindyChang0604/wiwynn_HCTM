"""Authorization dependencies.

Every protected route declares its rule through one of these dependencies
instead of ad-hoc checks inside handlers, so the authorization matrix test
(tests/test_authz_matrix.py) can verify every route systematically (DQ-5.3).
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import decode_access_token
from app.auth.service import Principal, resolve_principal
from app.core.db import get_session
from app.core.errors import AppError

_bearer = HTTPBearer(auto_error=False, description="Access token from POST /api/v1/auth/login")

_UNAUTHENTICATED = AppError(
    401,
    "UNAUTHENTICATED",
    "Authentication required",
    "Missing, expired or revoked access token.",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
) -> Principal:
    if creds is None or creds.scheme.lower() != "bearer":
        raise _UNAUTHENTICATED
    claims = decode_access_token(creds.credentials)
    if claims is None:
        raise _UNAUTHENTICATED
    principal = await resolve_principal(session, claims)
    # On a cache miss the check above ran on this request's session, which
    # keeps its pooled connection until the transaction ends. Hand it back
    # now: handlers may need another connection (e.g. the idempotency claim),
    # and a request that holds one connection while waiting for a second
    # deadlocks the pool under load (found by load test A; see
    # tests/test_pool_starvation.py). The handler checks out a connection
    # again on its first query.
    if session.in_transaction():
        await session.commit()
    if principal is None:
        raise _UNAUTHENTICATED
    request.state.user_id = principal.id
    return principal


def require_roles(*roles: str) -> Callable[..., Coroutine[Any, Any, Principal]]:
    """Allow only the given roles. Ownership rules are checked in the service
    layer with ``ensure_owner_or_admin`` because they need the resource."""
    allowed = frozenset(roles)

    async def _dep(principal: Principal = Depends(get_current_user)) -> Principal:
        if principal.role not in allowed:
            raise AppError(403, "FORBIDDEN", "Forbidden", "Your role cannot perform this action.")
        return principal

    _dep.allowed_roles = allowed  # introspected by the authorization matrix test
    return _dep


def ensure_owner_or_admin(principal: Principal, owner_id: int) -> None:
    if not (principal.is_admin or principal.id == owner_id):
        raise AppError(403, "FORBIDDEN", "Forbidden", "Only the owner or an admin may do this.")


# Convenience aliases used by routers.
CurrentUser = Depends(get_current_user)
AdminOnly = Depends(require_roles("admin"))
CanCreate = Depends(require_roles("admin", "user"))
