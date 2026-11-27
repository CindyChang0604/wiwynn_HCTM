"""ETag / If-Match helpers for optimistic concurrency (F2-05)."""

from app.core.errors import AppError


def etag(version: int) -> str:
    return f'"{version}"'


def parse_if_match(value: str | None) -> int:
    """Return the version the client last saw. Missing header -> 428."""
    if value is None:
        raise AppError(
            428,
            "PRECONDITION_REQUIRED",
            "If-Match header required",
            "Send the ETag from your last GET in If-Match so concurrent edits cannot overwrite "
            "each other.",
        )
    raw = value.strip()
    if raw.startswith("W/"):
        raw = raw[2:]
    raw = raw.strip('"')
    try:
        return int(raw)
    except ValueError as exc:
        raise AppError(422, "VALIDATION_ERROR", "Invalid If-Match header") from exc
