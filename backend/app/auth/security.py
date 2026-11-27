"""Password hashing (argon2id) and access-token encoding (JWT, HS256).

The JWT alone is never trusted for validity: it carries ``sid`` (server-side
session id) and ``ver`` (the user's token_version), and every request checks
both against the database (through a cache). That is what makes logout,
deactivation and role changes take effect immediately (F1-02, DQ-5.1).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import get_settings

_ALGORITHM = "HS256"


@lru_cache
def _hasher() -> PasswordHasher:
    s = get_settings()
    return PasswordHasher(
        time_cost=s.password_hash_time_cost,
        memory_cost=s.password_hash_memory_kib,
        parallelism=1,
    )


def hash_password(password: str) -> str:
    return _hasher().hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher().verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


# Verified against when the email does not exist, so a login attempt takes the
# same time whether or not the account exists.
@lru_cache
def dummy_hash() -> str:
    return hash_password("timing-equaliser")


@dataclass(frozen=True)
class TokenClaims:
    user_id: int
    session_id: str
    token_version: int
    role: str


def encode_access_token(
    user_id: int, session_id: str, token_version: int, role: str, expires_at: datetime
) -> str:
    payload = {
        "sub": str(user_id),
        "sid": session_id,
        "ver": token_version,
        "role": role,
        "iat": int(datetime.now(UTC).timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(payload, get_settings().jwt_secret, algorithm=_ALGORITHM)


def decode_access_token(token: str) -> TokenClaims | None:
    """Return the claims, or None if the signature or expiry is invalid."""
    try:
        p = jwt.decode(
            token,
            get_settings().jwt_secret,
            algorithms=[_ALGORITHM],
            options={"require": ["sub", "sid", "ver", "exp"]},
        )
        return TokenClaims(int(p["sub"]), str(p["sid"]), int(p["ver"]), str(p.get("role", "")))
    except (jwt.PyJWTError, ValueError, KeyError):
        return None


def token_expiry(now: datetime) -> datetime:
    return now + timedelta(seconds=get_settings().access_token_ttl_seconds)
