"""Sales report download (F5-01 ... F5-04)."""

import asyncio
import os

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.auth.deps import CurrentUser
from app.auth.service import Principal
from app.core.config import get_settings
from app.core.db import get_session
from app.core.errors import AppError
from app.reports.sales import authorize_sales_report, build_sales_report

router = APIRouter(prefix="/events", tags=["reports"])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# One export per API replica at a time: a 500k-order export uses a steady
# few tens of MB; several at once on a 512 MB replica would not be steady.
_exports = asyncio.Semaphore(1)


@router.get(
    "/{event_id}/reports/sales.xlsx",
    summary="Sales report (Excel): summary, per zone, every paid order",
    response_class=FileResponse,
    responses={
        200: {"content": {XLSX: {}}, "description": "The workbook"},
        403: {"description": "A User asking for someone else's event"},
        422: {"description": "Unknown time zone (INVALID_TIMEZONE)"},
        429: {"description": "Another export is running on this replica; retry shortly"},
    },
)
async def sales_report(
    event_id: int,
    tz: str | None = Query(
        None,
        max_length=64,
        description="IANA time zone for every time column; default REPORT_TIMEZONE",
    ),
    principal: Principal = CurrentUser,
    session: AsyncSession = Depends(get_session),
):
    """Admins and Viewers may export any event; Users only the events they
    created. Only paid orders count. Large exports stream from a temporary
    file, so memory does not grow with the number of orders."""
    await authorize_sales_report(session, principal, event_id)
    if _exports.locked():
        raise AppError(
            429, "EXPORT_BUSY", "Another export is running",
            "This server is producing another report; try again in a few seconds.",
            headers={"Retry-After": "5"},
        )  # fmt: skip
    async with _exports:
        path, name = await build_sales_report(
            session, principal, event_id, tz or get_settings().report_timezone
        )
    return FileResponse(path, media_type=XLSX, filename=name,
                        background=BackgroundTask(os.remove, path))  # fmt: skip
