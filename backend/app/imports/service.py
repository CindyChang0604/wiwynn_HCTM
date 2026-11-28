"""Seat-import jobs: creation (API side) and reads (F2-09 ... F2-15)."""

import csv
import hashlib
import io
from collections.abc import AsyncIterator

from fastapi import UploadFile
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import ensure_owner_or_admin
from app.auth.service import Principal
from app.core.config import get_settings
from app.core.context import get_request_id
from app.core.db import get_sessionmaker
from app.core.errors import AppError
from app.imports.parser import detect_format, estimate_rows

JOB_COLUMNS = """id, event_id, status, mode, file_name, file_format, total_rows,
    processed_rows, inserted_rows, error_rows, error_message, created_at,
    started_at, finished_at"""

_CHUNK = 1024 * 1024


def _csv_safe(value: object) -> str:
    text_value = str(value or "")
    if text_value.lstrip(" \t\r\n")[:1] in {"=", "+", "-", "@"}:
        return "'" + text_value
    return text_value


def job_out(row) -> dict:
    d = dict(row._mapping)
    if d["status"] in ("succeeded", "failed", "cancelled"):
        d["progress"] = 1.0
    elif d["total_rows"]:
        d["progress"] = round(min(d["processed_rows"] / d["total_rows"], 0.99), 4)
    else:
        d["progress"] = 0.0
    return d


async def read_upload(upload: UploadFile) -> bytes:
    """Read in chunks and stop as soon as the size limit is exceeded."""
    limit = get_settings().import_max_bytes
    buf = bytearray()
    while chunk := await upload.read(_CHUNK):
        buf.extend(chunk)
        if len(buf) > limit:
            raise AppError(
                413, "PAYLOAD_TOO_LARGE", "File too large",
                f"Seat files are limited to {limit // (1024 * 1024)} MB.",
            )  # fmt: skip
    if not buf:
        raise AppError(400, "BAD_REQUEST", "Empty file")
    return bytes(buf)


async def _event_for_import(session: AsyncSession, principal: Principal, event_id: int):
    row = (
        await session.execute(
            text("SELECT id, owner_id, status FROM events WHERE id = :id FOR UPDATE"),
            {"id": event_id},
        )
    ).first()
    if row is None or (
        row.status != "published" and row.owner_id != principal.id and not principal.is_admin
    ):
        raise AppError(404, "NOT_FOUND", "Event not found")
    ensure_owner_or_admin(principal, row.owner_id)
    if row.status != "draft":
        raise AppError(
            409, "INVALID_STATE", "Event is published",
            "Seats can only be imported while the event is a draft.",
        )  # fmt: skip
    return row


async def create_job(
    session: AsyncSession,
    principal: Principal,
    event_id: int,
    filename: str,
    content_type: str | None,
    content: bytes,
    mode: str,
) -> tuple[dict, bool]:
    """Return (job, created). The same file for the same event returns the
    existing job instead of importing twice (F2-15), even under concurrent
    uploads: the unique (event_id, file_sha256) constraint decides."""
    event = await _event_for_import(session, principal, event_id)
    await session.execute(
        # concat() takes "any": the parameter needs an explicit type, or
        # PostgreSQL cannot plan the statement and every upload fails.
        text("""SELECT pg_advisory_xact_lock(
                    hashtextextended(concat('import-storage:', CAST(:owner AS text)), 0))"""),
        {"owner": str(event.owner_id)},
    )
    fmt = detect_format(filename, content_type, content[:64])
    total = estimate_rows(content, fmt)
    limit = get_settings().import_max_rows
    # CSV rows can be counted cheaply here, so reject at upload time (F2-10).
    # JSON would have to be fully parsed in the API process (several times the
    # file size in memory inside a 512 MB container), so the worker checks it.
    if total is not None and total > limit:
        raise AppError(
            422, "TOO_MANY_ROWS", "Too many rows",
            f"The file has {total} data rows; the limit is {limit}.",
        )  # fmt: skip
    sha = hashlib.sha256(content).hexdigest()
    existing = (
        await session.execute(
            text(
                f"SELECT {JOB_COLUMNS} FROM import_jobs WHERE event_id = :e AND file_sha256 = :sha"
            ),
            {"e": event_id, "sha": sha},
        )
    ).first()
    if existing is not None:
        await session.commit()
        return job_out(existing), False
    stored_bytes = (
        await session.execute(
            text("""SELECT COALESCE(sum(octet_length(f.content)), 0)
                    FROM import_files f
                    JOIN import_jobs j ON j.id = f.job_id
                    JOIN events e ON e.id = j.event_id
                    WHERE e.owner_id = :owner"""),
            {"owner": event.owner_id},
        )
    ).scalar_one()
    limit_bytes = get_settings().max_import_storage_per_user_bytes
    if stored_bytes + len(content) > limit_bytes:
        raise AppError(
            413,
            "IMPORT_STORAGE_QUOTA_EXCEEDED",
            "Import storage quota exceeded",
            f"Pending and running import files are limited to "
            f"{limit_bytes // (1024 * 1024)} MB per owner.",
        )
    row = (
        await session.execute(
            text(f"""INSERT INTO import_jobs
                       (event_id, created_by, file_sha256, file_name, file_format, mode, total_rows,
                        request_id)
                     VALUES (:e, :u, :sha, :name, :fmt, :mode, :total, :rid)
                     ON CONFLICT (event_id, file_sha256) DO NOTHING
                     RETURNING {JOB_COLUMNS}"""),
            {
                "e": event_id,
                "u": principal.id,
                "rid": get_request_id(),
                "sha": sha,
                "name": filename[:200],
                "fmt": fmt,
                "mode": mode,
                "total": estimate_rows(content, fmt),
            },
        )  # fmt: skip
    ).first()
    if row is None:
        await session.rollback()
        existing = (
            await session.execute(
                text(
                    f"SELECT {JOB_COLUMNS} FROM import_jobs "
                    "WHERE event_id = :e AND file_sha256 = :sha"
                ),
                {"e": event_id, "sha": sha},
            )
        ).one()
        return job_out(existing), False
    await session.execute(
        text("INSERT INTO import_files (job_id, content) VALUES (:id, :c)"),
        {"id": row.id, "c": content},
    )
    await session.commit()
    return job_out(row), True


async def _job_for_reader(session: AsyncSession, principal: Principal, job_id: int):
    """Job readers must own the job's EVENT (or be admin). Checking only "is
    logged in" here would leak other users' seat data via the error report."""
    row = (
        await session.execute(
            text(f"""SELECT {", ".join("j." + c.strip() for c in JOB_COLUMNS.split(","))},
                            e.owner_id
                     FROM import_jobs j JOIN events e ON e.id = j.event_id
                     WHERE j.id = :id"""),
            {"id": job_id},
        )
    ).first()
    if row is None or not (principal.is_admin or row.owner_id == principal.id):
        raise AppError(404, "NOT_FOUND", "Import job not found")
    return row


async def get_job(session: AsyncSession, principal: Principal, job_id: int) -> dict:
    row = await _job_for_reader(session, principal, job_id)
    d = job_out(row)
    d.pop("owner_id", None)
    return d


async def stream_errors_csv(job_id: int) -> AsyncIterator[str]:
    """Yield the whole error report as CSV, a batch at a time, from a
    server-side cursor: memory stays flat however many rows failed.

    Opens its own session because the request's session is closed before a
    streaming body is sent. Authorisation is checked by the caller first.
    """
    yield "\ufeffrow_number,reason,raw\n"  # BOM so Excel reads UTF-8 correctly
    async with get_sessionmaker()() as session:
        result = await session.stream(
            text(
                "SELECT row_number, reason, raw FROM import_errors WHERE job_id = :id ORDER BY id"
            ),
            {"id": job_id},
        )
        async for batch in result.partitions(1000):
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerows((r.row_number, _csv_safe(r.reason), _csv_safe(r.raw)) for r in batch)
            yield buf.getvalue()


async def list_errors(
    session: AsyncSession, principal: Principal, job_id: int, limit: int, after_row: int | None
) -> tuple[list[dict], int | None]:
    await _job_for_reader(session, principal, job_id)
    rows = (
        await session.execute(
            text("""SELECT id, row_number, reason, raw FROM import_errors
                    WHERE job_id = :id AND (CAST(:after AS bigint) IS NULL OR id > :after)
                    ORDER BY id LIMIT :limit"""),
            {"id": job_id, "after": after_row, "limit": limit + 1},
        )
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return [dict(r._mapping) for r in rows], (rows[-1].id if has_more else None)
