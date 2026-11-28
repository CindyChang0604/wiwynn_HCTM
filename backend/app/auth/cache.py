"""Redis cache in front of the per-request credential check (DQ-5.1).

Two keys per request:

* ``auth:sess:{sid}``  -> "valid|{uid}" | "revoked|{uid}"
* ``auth:user:{uid}``  -> "{token_version}|{role}|{is_active}"

Consistency rules (the database is always written first):

* Readers fill a missing key with ``SET NX``. Writers overwrite with plain
  ``SET`` right after their transaction commits. A reader that loaded the old
  state from the database just before the commit therefore cannot overwrite
  the newer value: either its NX write lands first and the writer replaces
  it, or the writer lands first and the NX write is a no-op.
* Normal staleness window: the gap between the DB commit and the Redis SET
  (well under a millisecond on one host).
* If Redis is unreachable, readers fall back to the database (always
  correct). The only path to a longer stale window is Redis rejecting the
  writer's SET while still serving reads; it is bounded by
  ``AUTH_CACHE_TTL_SECONDS``.
"""

import logging
from dataclasses import dataclass

from app.core.config import get_settings
from app.core.redis import get_redis

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class UserState:
    token_version: int
    role: str
    is_active: bool

    def encode(self) -> str:
        return f"{self.token_version}|{self.role}|{int(self.is_active)}"

    @staticmethod
    def decode(raw: str) -> "UserState":
        ver, role, active = raw.split("|")
        return UserState(int(ver), role, active == "1")


def _sess_key(sid: str) -> str:
    return f"auth:sess:{sid}"


def _user_key(uid: int) -> str:
    return f"auth:user:{uid}"


def enabled() -> bool:
    return get_settings().auth_cache_enabled


async def read(sid: str, uid: int) -> tuple[bool | None, UserState | None]:
    """Return (session_valid, user_state); None for whatever is not cached."""
    if not enabled():
        return None, None
    try:
        sess_raw, user_raw = await get_redis().mget(_sess_key(sid), _user_key(uid))
    except Exception:
        log.warning("auth cache read failed; falling back to database")
        return None, None
    sess = None
    if sess_raw is not None:
        try:
            state, cached_uid = sess_raw.split("|", 1)
            sess = state == "valid" and cached_uid == str(uid)
        except ValueError:
            # Ignore entries from an older format and let the database verify
            # that this session belongs to the token's user.
            sess = None
    user = None if user_raw is None else UserState.decode(user_raw)
    return sess, user


async def fill(sid: str, uid: int, session_valid: bool, user: UserState) -> None:
    """Reader path: populate only keys that are still absent (SET NX)."""
    if not enabled():
        return
    ttl = get_settings().auth_cache_ttl_seconds
    try:
        pipe = get_redis().pipeline(transaction=False)
        state = "valid" if session_valid else "revoked"
        pipe.set(_sess_key(sid), f"{state}|{uid}", ex=ttl, nx=True)
        pipe.set(_user_key(uid), user.encode(), ex=ttl, nx=True)
        await pipe.execute()
    except Exception:
        log.warning("auth cache fill failed")


async def publish_session_revoked(sid: str) -> None:
    """Writer path: call after the revoking transaction has committed."""
    if not enabled():
        return
    try:
        # A revoked entry must deny any uid paired with this session id.
        await get_redis().set(_sess_key(sid), "revoked|0", ex=get_settings().auth_cache_ttl_seconds)
    except Exception:
        log.error("auth cache write failed for session %s; stale for at most the TTL", sid)


async def publish_user_state(uid: int, user: UserState) -> None:
    """Writer path: call after the user change has committed."""
    if not enabled():
        return
    try:
        await get_redis().set(
            _user_key(uid), user.encode(), ex=get_settings().auth_cache_ttl_seconds
        )
    except Exception:
        log.error("auth cache write failed for user %s; stale for at most the TTL", uid)
