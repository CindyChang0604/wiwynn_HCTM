"""Idempotency-Key handling for order creation (DESIGN.md Q3.1).

Flow for ``POST /events/{id}/orders`` with ``Idempotency-Key: K``:

1. ``begin`` (own short transaction, committed immediately so concurrent
   duplicates see it) inserts (user, K, request_hash, in_progress, owner
   token, locked_until). If the row already exists:
     * same hash, completed       -> replay the stored response
     * same hash, in progress     -> 409 IDEMPOTENCY_IN_PROGRESS + Retry-After
     * same hash, in progress but locked_until passed (the request crashed)
                                  -> take it over with a new owner token
     * different hash             -> 422 IDEMPOTENCY_KEY_REUSED
2. The order transaction calls ``complete_in_tx`` before committing: the
   stored response and the order commit atomically, and only while our
   owner token still holds the record (so a slow request whose record was
   taken over cannot also commit an order).
3. A business failure (4xx) is stored as the final answer in its own
   transaction, so a retry gets the same answer. An unexpected error (5xx)
   deletes the record so the client may simply retry.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.errors import AppError

IN_PROGRESS_LEASE_SECONDS = 30
RETRY_AFTER_SECONDS = 1


class Abandoned(Exception):
    """Our idempotency record was taken over; this request must not commit."""


@dataclass
class Claim:
    record_id: int
    token: str


@dataclass
class Replay:
    status: int
    body: Any


def request_hash(method: str, path: str, body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{method} {path}\n{canonical}".encode()).hexdigest()


def validate_key(key: str | None) -> str:
    if key is None:
        raise AppError(
            428, "PRECONDITION_REQUIRED", "Idempotency-Key header required",
            "Send a unique Idempotency-Key (e.g. a UUID) and reuse it when retrying.",
        )  # fmt: skip
    key = key.strip()
    if not 8 <= len(key) <= 100 or not key.isprintable():
        raise AppError(
            422, "VALIDATION_ERROR", "Idempotency-Key must be 8-100 printable characters"
        )
    return key


async def begin(user_id: int, key: str, req_hash: str) -> Claim | Replay:
    token = uuid.uuid4().hex
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                text("""INSERT INTO idempotency_keys
                            (user_id, key, request_hash, status, owner_token, locked_until)
                        VALUES (:u, :k, :h, 'in_progress', :t,
                                now() + make_interval(secs => :lease))
                        ON CONFLICT (user_id, key) DO NOTHING
                        RETURNING id"""),
                {
                    "u": user_id,
                    "k": key,
                    "h": req_hash,
                    "t": token,
                    "lease": IN_PROGRESS_LEASE_SECONDS,
                },
            )  # fmt: skip
        ).first()
        if row is not None:
            await session.commit()
            return Claim(row.id, token)

        existing = (
            await session.execute(
                text("""SELECT id, request_hash, status, response_status, response_body,
                               locked_until < now() AS lease_expired
                        FROM idempotency_keys WHERE user_id = :u AND key = :k"""),
                {"u": user_id, "k": key},
            )
        ).one()
        if existing.request_hash != req_hash:
            raise AppError(
                422, "IDEMPOTENCY_KEY_REUSED", "Idempotency-Key reused",
                "This key was already used for a different request. Use a new key.",
            )  # fmt: skip
        if existing.status == "completed":
            return Replay(existing.response_status, existing.response_body)
        if not existing.lease_expired:
            raise AppError(
                409, "IDEMPOTENCY_IN_PROGRESS", "Request still in progress",
                "The original request with this key is still being processed; retry shortly.",
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )  # fmt: skip
        # The original request died without finishing: take the record over.
        taken = (
            await session.execute(
                text("""UPDATE idempotency_keys
                        SET owner_token = :t, locked_until = now() + make_interval(secs => :lease)
                        WHERE id = :id AND status = 'in_progress' AND locked_until < now()
                        RETURNING id"""),
                {"t": token, "id": existing.id, "lease": IN_PROGRESS_LEASE_SECONDS},
            )
        ).first()
        await session.commit()
        if taken is None:  # someone else took it over a moment ago
            raise AppError(
                409, "IDEMPOTENCY_IN_PROGRESS", "Request still in progress",
                headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
            )  # fmt: skip
        return Claim(existing.id, token)


async def complete_in_tx(session: AsyncSession, claim: Claim, status: int, body: Any) -> None:
    """Store the response inside the caller's transaction (commit is theirs)."""
    done = (
        await session.execute(
            text("""UPDATE idempotency_keys
                    SET status = 'completed', response_status = :s,
                        response_body = CAST(:b AS jsonb)
                    WHERE id = :id AND owner_token = :t AND status = 'in_progress'
                    RETURNING id"""),
            {
                "s": status,
                "b": json.dumps(body, default=str),
                "id": claim.record_id,
                "t": claim.token,
            },
        )  # fmt: skip
    ).first()
    if done is None:
        raise Abandoned()


async def complete(claim: Claim, status: int, body: Any) -> None:
    async with get_sessionmaker()() as session:
        await complete_in_tx(session, claim, status, body)
        await session.commit()


async def release(claim: Claim) -> None:
    """Forget the record after an unexpected error so the client can retry."""
    async with get_sessionmaker()() as session:
        await session.execute(
            text(
                "DELETE FROM idempotency_keys WHERE id = :id AND owner_token = :t "
                "AND status = 'in_progress'"
            ),
            {"id": claim.record_id, "t": claim.token},
        )
        await session.commit()


async def purge_expired() -> int:
    """Worker task: drop records older than IDEMPOTENCY_TTL_HOURS."""
    async with get_sessionmaker()() as session:
        n = (
            await session.execute(
                text("""DELETE FROM idempotency_keys
                        WHERE created_at < now() - make_interval(hours => :h)"""),
                {"h": get_settings().idempotency_ttl_hours},
            )
        ).rowcount
        await session.commit()
        return n
