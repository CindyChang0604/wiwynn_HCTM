"""Bulk seat import (F2-09 ... F2-16)."""

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CanCreate
from app.auth.service import Principal
from app.core.db import get_session
from app.core.errors import AppError
from app.core.pagination import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    Page,
    decode_cursor,
    encode_cursor,
    fingerprint,
)
from app.imports import service
from app.schemas.imports import ImportErrorOut, ImportJobOut, ImportMode

router = APIRouter(tags=["seat imports"])


@router.post(
    "/events/{event_id}/seat-imports",
    response_model=ImportJobOut,
    status_code=202,
    summary="Upload a seat file (CSV or JSON); the import runs in the background",
    responses={
        200: {"description": "This exact file was already uploaded for this event; "
                             "the existing job is returned and nothing is imported again"},
        202: {"description": "New import job queued"},
        409: {"description": "Event is already published"},
        413: {"description": "File larger than 20 MB"},
        422: {"description": "CSV with more than 100,000 data rows (`TOO_MANY_ROWS`)"},
    },
)  # fmt: skip
async def upload_seats(
    event_id: int,
    response: Response,
    file: UploadFile = File(..., description="Columns: zone_code,row_label,seat_number"),
    mode: ImportMode = Form("all_or_nothing"),
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    """`all_or_nothing` (default): any invalid row fails the whole import.
    `skip_invalid`: valid rows are imported, invalid rows are reported.

    Limits: 20 MB and 100,000 rows. A CSV over the row limit is rejected here
    (422); a JSON file over it is rejected by the background job, which then
    fails with an explanatory `error_message`.

    Rows that repeat within the file, or match an existing seat (same zone,
    row and number), are errors. Poll `GET /seat-imports/{id}` for progress
    (real-time push arrives in Phase 5)."""
    content = await service.read_upload(file)
    job, created = await service.create_job(
        session, principal, event_id, file.filename or "", file.content_type, content, mode
    )
    response.headers["Location"] = f"/api/v1/seat-imports/{job['id']}"
    if not created:
        response.status_code = 200
    return job


@router.get(
    "/seat-imports/{job_id}",
    response_model=ImportJobOut,
    summary="Import job status and progress (event owner or admin)",
)
async def get_import(
    job_id: int,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    return await service.get_job(session, principal, job_id)


@router.get(
    "/seat-imports/{job_id}/errors",
    response_model=Page[ImportErrorOut],
    summary="Error report: original row number and reason for each rejected row",
)
async def get_import_errors(
    job_id: int,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, max_length=2048),
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    fp = fingerprint(job_id=job_id)
    after = decode_cursor(cursor, fp)
    try:
        after_id = int(after[0]) if after else None
    except (ValueError, TypeError, IndexError, OverflowError) as exc:
        raise AppError(422, "INVALID_CURSOR", "Invalid cursor") from exc
    rows, last_id = await service.list_errors(session, principal, job_id, limit, after_id)
    return Page[ImportErrorOut](
        items=rows,
        next_cursor=encode_cursor([last_id], fp) if last_id else None,
        has_more=last_id is not None,
    )


@router.get(
    "/seat-imports/{job_id}/errors.csv",
    summary="Download the full error report as CSV",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}}, "description": "row_number,reason,raw"}},
)
async def download_import_errors(
    job_id: int,
    principal: Principal = CanCreate,
    session: AsyncSession = Depends(get_session),
):
    await service.get_job(session, principal, job_id)  # 404 unless owner or admin
    return StreamingResponse(
        service.stream_errors_csv(job_id),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="import-{job_id}-errors.csv"'},
    )
