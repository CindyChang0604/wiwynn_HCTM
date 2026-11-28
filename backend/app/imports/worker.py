"""Background processing of seat-import jobs (F2-10 ... F2-16).

Claiming: one job at a time with ``FOR UPDATE SKIP LOCKED``; a job whose
heartbeat is older than JOB_HEARTBEAT_TIMEOUT_SECONDS (its worker crashed or
was killed) is reclaimed. Every claim gets a fresh token in ``locked_by``;
progress writes and the final commit only succeed while the token still
matches, so a slow worker whose job was reclaimed can never double-import.

Atomicity: all seat rows, the error report and the final job status are
written in ONE transaction. A crash at any point leaves either nothing or
everything (DESIGN.md Q2).

Speed (100,000 rows < 60 s): rows are validated in Python, bulk-loaded with
COPY into a temporary table, checked against existing seats with one join,
and inserted with one INSERT ... SELECT.
"""

import logging
import time
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context import use_request_id
from app.core.db import get_sessionmaker
from app.imports.parser import FileError, RowError, SeatRow, parse_rows
from app.realtime.relay import publish_transient

log = logging.getLogger("imports")

MAX_ATTEMPTS = 3
PROGRESS_EVERY = 10_000


class Abandoned(Exception):
    """Our claim was taken over by another worker; stop without writing."""


class Cancelled(Exception):
    """The job must stop (e.g. its creator was deactivated)."""


async def claim_next(token: str) -> dict | None:
    s = get_settings()
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                text("""UPDATE import_jobs j
                        SET status = 'running', locked_by = :token, heartbeat_at = now(),
                            started_at = COALESCE(j.started_at, now()), attempts = j.attempts + 1
                        WHERE j.id = (
                            SELECT id FROM import_jobs
                            WHERE status = 'queued'
                               OR (status = 'running'
                                   AND heartbeat_at < now() - make_interval(secs => :timeout))
                            ORDER BY created_at
                            FOR UPDATE SKIP LOCKED
                            LIMIT 1)
                        RETURNING j.id, j.event_id, j.created_by, j.mode, j.file_format,
                                  j.attempts, j.request_id"""),
                {"token": token, "timeout": s.job_heartbeat_timeout_seconds},
            )
        ).first()
        await session.commit()
        return dict(row._mapping) if row else None


async def _progress(
    job_id: int, token: str, processed: int, total: int | None = None, event_id: int | None = None
) -> None:
    """Separate short transaction so readers see progress during the import;
    also pushed to the event's live channel (best effort, F2-12)."""
    async with get_sessionmaker()() as session:
        updated = (
            await session.execute(
                text("""UPDATE import_jobs
                        SET processed_rows = :p, total_rows = COALESCE(:t, total_rows),
                            heartbeat_at = now()
                        WHERE id = :id AND locked_by = :token AND status = 'running'
                        RETURNING id"""),
                {"p": processed, "t": total, "id": job_id, "token": token},
            )
        ).first()
        await session.commit()
    if updated is None:
        raise Abandoned()
    if event_id is not None:
        await publish_transient(event_id, {"type": "import_progress", "job_id": job_id,
                                           "status": "running", "processed_rows": processed,
                                           "total_rows": total})  # fmt: skip


async def _finish(
    session: AsyncSession, job_id: int, token: str, status: str, *,
    processed: int, inserted: int, errors: int, message: str | None,
) -> None:  # fmt: skip
    done = (
        await session.execute(
            text("""UPDATE import_jobs
                    SET status = :status, processed_rows = :p, total_rows = :p,
                        inserted_rows = :i, error_rows = :e, error_message = :m,
                        finished_at = now(), locked_by = NULL
                    WHERE id = :id AND locked_by = :token AND status = 'running'
                    RETURNING id"""),
            {
                "status": status,
                "p": processed,
                "i": inserted,
                "e": errors,
                "m": message,
                "id": job_id,
                "token": token,
            },
        )  # fmt: skip
    ).first()
    if done is None:
        raise Abandoned()


async def _discard_file(session: AsyncSession, job_id: int) -> None:
    await session.execute(text("DELETE FROM import_files WHERE job_id = :id"), {"id": job_id})


async def _ensure_claim(session: AsyncSession, job_id: int, token: str) -> None:
    """Stop a reclaimed worker before it reads job data or changes the event."""
    current = (
        await session.execute(
            text(
                "SELECT 1 FROM import_jobs WHERE id = :id AND locked_by = :token "
                "AND status = 'running'"
            ),
            {"id": job_id, "token": token},
        )
    ).scalar_one_or_none()
    if current is None:
        raise Abandoned()


async def _creator_may_import(session: AsyncSession, user_id: int) -> bool:
    """DQ-5.2: a job runs with its creator's CURRENT rights, not those at
    upload time. A deactivated (or demoted to viewer) creator's job stops."""
    ok = (
        await session.execute(
            text("SELECT is_active AND role IN ('admin', 'user') FROM users WHERE id = :id"),
            {"id": user_id},
        )
    ).scalar_one_or_none()
    return bool(ok)


async def _copy(session: AsyncSession, table: str, columns: list[str], records: list[tuple]):
    conn = await session.connection()
    raw = await conn.get_raw_connection()
    await raw.driver_connection.copy_records_to_table(table, records=records, columns=columns)


async def process(job: dict, token: str) -> str:
    job_id, event_id = job["id"], job["event_id"]
    started = time.perf_counter()
    async with get_sessionmaker()() as session:
        try:
            await _ensure_claim(session, job_id, token)
            # Serialise imports per event and block publish/zone edits meanwhile.
            event = (
                await session.execute(
                    text("SELECT status FROM events WHERE id = :id FOR UPDATE"), {"id": event_id}
                )
            ).first()
            # The claim can be reclaimed while this worker waits for the event
            # row lock. Check again before touching the file or job state.
            await _ensure_claim(session, job_id, token)
            if event is None or event.status != "draft":
                await _finish(session, job_id, token, "failed", processed=0, inserted=0,
                              errors=0, message="event is no longer a draft")  # fmt: skip
                await _discard_file(session, job_id)
                await session.commit()
                return "failed"
            if not await _creator_may_import(session, job["created_by"]):
                raise Cancelled("creator was deactivated or lost import rights")

            content = (
                await session.execute(
                    text("SELECT content FROM import_files WHERE job_id = :id"), {"id": job_id}
                )
            ).scalar_one()
            zones = dict(
                (
                    await session.execute(
                        text("SELECT zone_code, id FROM zones WHERE event_id = :id"),
                        {"id": event_id},
                    )
                ).all()
            )

            valid: list[SeatRow] = []
            errors: list[RowError] = []
            n = 0
            try:
                for item in parse_rows(
                    content, job["file_format"], set(zones), get_settings().import_max_rows
                ):
                    n += 1
                    (valid if isinstance(item, SeatRow) else errors).append(item)
                    if n % PROGRESS_EVERY == 0:
                        await _progress(job_id, token, n, event_id=event_id)
            except FileError as exc:
                await _finish(session, job_id, token, "failed", processed=n, inserted=0,
                              errors=0, message=str(exc))  # fmt: skip
                await _discard_file(session, job_id)
                await session.commit()
                return "failed"
            await _progress(job_id, token, n, n, event_id=event_id)

            # Cancellation point just before writing anything.
            if not await _creator_may_import(session, job["created_by"]):
                raise Cancelled("creator was deactivated or lost import rights")

            # Stage valid rows and find clashes with seats that already exist.
            await session.execute(
                text("""CREATE TEMP TABLE import_stage (
                            row_number int, zone_code text, row_label text,
                            seat_number int) ON COMMIT DROP""")
            )
            await _copy(
                session, "import_stage",
                ["row_number", "zone_code", "row_label", "seat_number"],
                [(r.row_number, r.zone_code, r.row_label, r.seat_number) for r in valid],
            )  # fmt: skip
            clashes = (
                (
                    await session.execute(
                        text("""SELECT s.row_number FROM import_stage s
                            JOIN seats t ON t.event_id = :e AND t.zone_code = s.zone_code
                                        AND t.row_label = s.row_label
                                        AND t.seat_number = s.seat_number"""),
                        {"e": event_id},
                    )
                )
                .scalars()
                .all()
            )
            if clashes:
                clash_set = set(clashes)
                by_row = {r.row_number: r for r in valid}
                for rn in clash_set:
                    r = by_row[rn]
                    errors.append(RowError(
                        rn, "seat already exists in this event",
                        f"{r.zone_code},{r.row_label},{r.seat_number}",
                    ))  # fmt: skip
                await session.execute(
                    text("DELETE FROM import_stage WHERE row_number = ANY(:rows)"),
                    {"rows": list(clash_set)},
                )
            errors.sort(key=lambda e: e.row_number)

            current_count = (
                await session.execute(
                    text("SELECT count(*) FROM seats WHERE event_id = :event_id"),
                    {"event_id": event_id},
                )
            ).scalar_one()
            staged_count = (
                await session.execute(text("SELECT count(*) FROM import_stage"))
            ).scalar_one()
            seat_limit = get_settings().max_seats_per_event
            if current_count + staged_count > seat_limit:
                message = (
                    f"This event is limited to {seat_limit:,} seats; "
                    "no seats from this file were imported."
                )
                await _finish(session, job_id, token, "failed", processed=n, inserted=0,
                              errors=len(errors), message=message)  # fmt: skip
                await _discard_file(session, job_id)
                await session.commit()
                return "failed"

            inserted = 0
            if errors and job["mode"] == "all_or_nothing":
                status = "failed"
                message = f"{len(errors)} invalid row(s); nothing imported (all_or_nothing)"
            else:
                result = await session.execute(
                    text("""INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number)
                            SELECT :e, z.id, s.zone_code, s.row_label, s.seat_number
                            FROM import_stage s
                            JOIN zones z ON z.event_id = :e AND z.zone_code = s.zone_code
                            ORDER BY s.row_number"""),
                    {"e": event_id},
                )
                inserted = result.rowcount
                status = "succeeded"
                message = f"{len(errors)} invalid row(s) skipped" if errors else None

            if errors:
                await _copy(
                    session, "import_errors", ["job_id", "row_number", "reason", "raw"],
                    [(job_id, e.row_number, e.reason, e.raw) for e in errors],
                )  # fmt: skip
            await _finish(session, job_id, token, status, processed=n, inserted=inserted,
                          errors=len(errors), message=message)  # fmt: skip
            await _discard_file(session, job_id)
            await session.commit()
            await publish_transient(event_id, {"type": "import_progress", "job_id": job_id,
                                               "status": status, "processed_rows": n,
                                               "total_rows": n, "inserted_rows": inserted,
                                               "error_rows": len(errors)})  # fmt: skip
            log.info(
                "import job %s %s: %s rows, %s inserted, %s errors in %.2fs",
                job_id, status, n, inserted, len(errors), time.perf_counter() - started,
            )  # fmt: skip
            return status

        except Cancelled as exc:
            await session.rollback()
            await _finish(session, job_id, token, "cancelled", processed=0, inserted=0,
                          errors=0, message=str(exc))  # fmt: skip
            await _discard_file(session, job_id)
            await session.commit()
            log.warning("import job %s cancelled: %s", job_id, exc)
            return "cancelled"
        except Abandoned:
            await session.rollback()
            log.warning("import job %s was reclaimed by another worker; abandoning", job_id)
            return "abandoned"


async def _fail_exhausted(job: dict, token: str, reason: str) -> None:
    async with get_sessionmaker()() as session:
        await _finish(session, job["id"], token, "failed", processed=0, inserted=0, errors=0,
                      message=reason)  # fmt: skip
        await _discard_file(session, job["id"])
        await session.commit()


async def run_import_jobs() -> None:
    """Worker task: drain the queue, one job at a time."""
    instance = get_settings().instance_id
    while True:
        token = f"{instance}:{uuid.uuid4().hex[:8]}"
        job = await claim_next(token)
        if job is None:
            return
        if job["attempts"] > MAX_ATTEMPTS:
            await _fail_exhausted(job, token, f"gave up after {MAX_ATTEMPTS} attempts")
            continue
        with use_request_id(job["request_id"]):  # the uploader's request id
            try:
                await process(job, token)
            except Exception:
                log.exception("import job %s crashed", job["id"])
                try:
                    await _fail_exhausted(job, token, "internal error during import")
                except Exception:
                    log.exception("could not mark job %s failed; it will be reclaimed", job["id"])
