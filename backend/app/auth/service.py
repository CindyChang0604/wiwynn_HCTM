"""Authentication and credential-validity logic.

Invalidation rules (F1-02, DQ-5.1):

* logout            -> the session row is revoked; only that token dies.
* deactivate user   -> users.token_version += 1; every token of the user dies.
* change role       -> users.token_version += 1; the user must log in again,
                       so no token ever carries stale permissions.
"""

import asyncio
import json
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import cache
from app.auth.cache import UserState
from app.auth.security import (
    TokenClaims,
    dummy_hash,
    encode_access_token,
    hash_password,
    token_expiry,
    verify_password,
)
from app.core.config import get_settings
from app.core.context import get_request_id
from app.core.db import db_now
from app.core.errors import AppError
from app.realtime.hub import announce_credentials_changed

USER_COLUMNS = "id, email, display_name, role, is_active, created_at"


@dataclass(frozen=True)
class Principal:
    """The authenticated caller of the current request."""

    id: int
    role: str
    session_id: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


async def register(session: AsyncSession, email: str, password: str, display_name: str):
    password_hash = await asyncio.to_thread(hash_password, password)
    row = (
        await session.execute(
            text(
                f"""INSERT INTO users (email, password_hash, display_name, role)
                    VALUES (:email, :ph, :name, 'user')
                    ON CONFLICT ((lower(email))) DO NOTHING
                    RETURNING {USER_COLUMNS}"""
            ),
            {"email": email, "ph": password_hash, "name": display_name},
        )
    ).first()
    if row is None:
        raise AppError(409, "EMAIL_TAKEN", "Email already registered")
    await session.commit()
    return row


async def login(session: AsyncSession, email: str, password: str, user_agent: str | None):
    user = (
        await session.execute(
            text(
                f"SELECT {USER_COLUMNS}, password_hash, token_version FROM users "
                "WHERE lower(email) = lower(:email)"
            ),
            {"email": email},
        )
    ).first()
    if user is None:
        dummy = await asyncio.to_thread(dummy_hash)
        await asyncio.to_thread(verify_password, dummy, password)
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password")
    if not await asyncio.to_thread(verify_password, user.password_hash, password):
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password")
    if not user.is_active:
        raise AppError(403, "USER_DISABLED", "This account has been disabled")

    sid = str(uuid.uuid4())
    expires_at = token_expiry(await db_now(session))
    await session.execute(
        text("""INSERT INTO sessions (id, user_id, expires_at, user_agent)
                VALUES (:sid, :uid, :exp, :ua)"""),
        {"sid": sid, "uid": user.id, "exp": expires_at, "ua": (user_agent or "")[:200]},
    )
    await session.commit()
    token = encode_access_token(user.id, sid, user.token_version, user.role, expires_at)
    return token, get_settings().access_token_ttl_seconds, user


async def logout(session: AsyncSession, principal: Principal) -> None:
    await session.execute(
        text("UPDATE sessions SET revoked_at = now() WHERE id = :sid AND revoked_at IS NULL"),
        {"sid": principal.session_id},
    )
    await session.commit()
    await cache.publish_session_revoked(principal.session_id)
    await announce_credentials_changed(sid=principal.session_id)


async def _load_state(session: AsyncSession, claims: TokenClaims) -> tuple[bool, UserState] | None:
    row = (
        await session.execute(
            text("""SELECT (s.revoked_at IS NULL AND s.expires_at > now()) AS session_ok,
                           u.token_version, u.role, u.is_active
                    FROM sessions s JOIN users u ON u.id = s.user_id
                    WHERE s.id = :sid AND s.user_id = :uid"""),
            {"sid": claims.session_id, "uid": claims.user_id},
        )
    ).first()
    if row is None:
        return None
    return bool(row.session_ok), UserState(row.token_version, row.role, row.is_active)


async def resolve_principal(session: AsyncSession, claims: TokenClaims) -> Principal | None:
    """Check a decoded token against current server-side state.

    Returns None if the session is revoked or expired, the user is disabled, or
    the user's token_version moved on (role change / deactivation).
    """
    sess_ok, user = await cache.read(claims.session_id, claims.user_id)
    if sess_ok is None or user is None:
        loaded = await _load_state(session, claims)
        if loaded is None:
            return None
        sess_ok, user = loaded
        await cache.fill(claims.session_id, claims.user_id, sess_ok, user)
    if not sess_ok or not user.is_active or user.token_version != claims.token_version:
        return None
    return Principal(claims.user_id, user.role, claims.session_id)


async def update_user(
    session: AsyncSession, actor: Principal, user_id: int, role: str | None, is_active: bool | None
):
    """Admin: change role and/or active flag. Either change bumps token_version.

    All user-role/active changes are serialised by one transaction-scoped
    advisory lock taken BEFORE any row lock. Two admins demoting each other at
    once therefore cannot both pass the "last admin" check, and cannot
    deadlock (taking the advisory lock after the target row lock deadlocks:
    the audit row's FK check needs a share lock on the other admin's row).
    """
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('user-roster'))"))

    # The actor was authorised before this transaction started. Re-check under
    # the lock: an admin demoted a moment ago must not finish an admin action
    # that was already in flight (time-of-check vs time-of-use).
    actor_ok = (
        await session.execute(
            text("SELECT role = 'admin' AND is_active FROM users WHERE id = :id"),
            {"id": actor.id},
        )
    ).scalar_one_or_none()
    if not actor_ok:
        raise AppError(403, "FORBIDDEN", "Forbidden", "Your admin rights were revoked.")

    current = (
        await session.execute(
            text("SELECT id, role, is_active FROM users WHERE id = :id FOR UPDATE"),
            {"id": user_id},
        )
    ).first()
    if current is None:
        raise AppError(404, "NOT_FOUND", "User not found")

    new_role = role if role is not None else current.role
    new_active = is_active if is_active is not None else current.is_active
    if (new_role, new_active) == (current.role, current.is_active):
        row = (
            await session.execute(
                text(f"SELECT {USER_COLUMNS} FROM users WHERE id = :id"), {"id": user_id}
            )
        ).first()
        await session.commit()
        return row

    # Never leave the system without an active admin (safe: serialised above).
    if current.role == "admin" and current.is_active and (new_role != "admin" or not new_active):
        active_admins = (
            await session.execute(
                text("SELECT count(*) FROM users WHERE role = 'admin' AND is_active")
            )
        ).scalar_one()
        if active_admins <= 1:
            raise AppError(409, "LAST_ADMIN", "Cannot demote or disable the last active admin")

    row = (
        await session.execute(
            text(f"""UPDATE users
                     SET role = :role, is_active = :active,
                         token_version = token_version + 1, updated_at = now()
                     WHERE id = :id
                     RETURNING {USER_COLUMNS}, token_version"""),
            {"role": new_role, "active": new_active, "id": user_id},
        )
    ).first()
    await session.execute(
        text("""INSERT INTO audit_logs (actor_id, action, target, details, request_id)
                VALUES (:actor, 'user.update', :target, CAST(:details AS jsonb), :rid)"""),
        {
            "actor": actor.id,
            "target": f"user:{user_id}",
            "details": json.dumps(
                {"role": [current.role, new_role], "is_active": [current.is_active, new_active]}
            ),
            "rid": get_request_id(),
        },
    )
    await session.commit()
    await cache.publish_user_state(user_id, UserState(row.token_version, new_role, new_active))
    await announce_credentials_changed(uid=user_id)
    return row
