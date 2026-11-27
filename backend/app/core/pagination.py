"""Cursor (keyset) pagination helpers (F2-02, F2-03).

A cursor encodes the sort-key values of the last row returned plus a
fingerprint of the sort and filters it was issued for. The next page asks for
rows strictly after that key, so rows inserted while a client is paging never
cause duplicates or skips (unlike OFFSET). A cursor reused with different
filters or sort is rejected with 422.
"""

import base64
import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

from app.core.errors import AppError

DEFAULT_LIMIT = 20
MAX_LIMIT = 100


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = Field(
        None, description="Pass as `cursor` to fetch the next page; null on the last page."
    )
    has_more: bool


def fingerprint(**params: Any) -> str:
    raw = json.dumps(params, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def encode_cursor(key: list[Any], fp: str) -> str:
    raw = json.dumps({"k": key, "f": fp}, default=str, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None, fp: str) -> list[Any] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        key, cursor_fp = data["k"], data["f"]
        if not isinstance(key, list):
            raise ValueError
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise AppError(422, "INVALID_CURSOR", "Invalid cursor") from exc
    if cursor_fp != fp:
        raise AppError(
            422,
            "INVALID_CURSOR",
            "Invalid cursor",
            "The cursor was issued for a different sort or filter; start from the first page.",
        )
    return key
