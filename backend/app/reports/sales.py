"""Sales report as an Excel workbook (F5-01 ... F5-04).

Three sheets: 摘要 (summary), 區域彙總 (per zone), 訂單明細 (one row per paid order).

Memory stays flat however many orders there are (F5-04):
* the database streams the detail rows through a server-side cursor
  (``session.stream``), ``FETCH_ROWS`` at a time -- never all 500,000 at once;
* XlsxWriter runs in ``constant_memory`` mode: each row is written to a
  temporary file as soon as the next one starts, instead of being kept for
  the whole sheet;
* the finished workbook is a temporary file that is streamed to the client
  and deleted afterwards.
Writing cells is CPU work, so it runs in a worker thread
(``asyncio.to_thread``): the event loop keeps serving other requests.

Totals and per-zone figures are SQL aggregates, not sums over the detail
rows in Python. Times are converted to the requested time zone by
PostgreSQL (``AT TIME ZONE``); every time column header names the zone.
Money is written as numbers with a number format, never as text (F5-03).

Only paid orders count as sales; pending, cancelled and expired orders are
not in the report (DESIGN.md A18).
"""

import asyncio
import os
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import xlsxwriter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import Principal
from app.core.errors import AppError
from app.events.service import get_event

FETCH_ROWS = 2000

DETAIL_SQL = """
SELECT o.id,
       (o.created_at AT TIME ZONE :tz) AS created_local,
       (o.paid_at AT TIME ZONE :tz) AS paid_local,
       CASE WHEN :include_emails THEN u.email ELSE '' END AS email,
       o.quantity,
       (SELECT string_agg(s.zone_code || ' ' || s.row_label || '-' || s.seat_number, ', '
                          ORDER BY s.zone_code, s.row_label, s.seat_number)
        FROM order_items i JOIN seats s ON s.id = i.seat_id
        WHERE i.order_id = o.id) AS seats,
       o.subtotal, o.service_fee, o.total
FROM orders o JOIN users u ON u.id = o.user_id
WHERE o.event_id = :e AND o.status = 'paid'
ORDER BY o.id
"""

SUMMARY_SQL = """
SELECT count(*) AS orders,
       coalesce(sum(quantity), 0) AS tickets,
       coalesce(sum(subtotal), 0) AS subtotal,
       coalesce(sum(service_fee), 0) AS service_fee,
       coalesce(sum(total), 0) AS total
FROM orders WHERE event_id = :e AND status = 'paid'
"""

ZONES_SQL = """
SELECT z.zone_code, z.name, z.price,
       count(s.id) AS seats,
       count(s.id) FILTER (WHERE s.status = 'sold') AS sold,
       count(s.id) FILTER (WHERE s.status = 'held') AS held,
       count(s.id) FILTER (WHERE s.status = 'available') AS available,
       coalesce((SELECT sum(i.unit_price) FROM order_items i JOIN orders o ON o.id = i.order_id
                 WHERE o.event_id = z.event_id AND o.status = 'paid'
                   AND i.zone_code = z.zone_code), 0) AS sold_amount
FROM zones z LEFT JOIN seats s ON s.zone_id = z.id
WHERE z.event_id = :e
GROUP BY z.id ORDER BY z.zone_code
"""

DETAIL_HEADERS = ["訂單編號", "下單時間（{tz}）", "付款時間（{tz}）",
                  "買家 Email（管理員／主辦人）", "張數", "座位",
                  "票價小計（元）", "服務費（元）", "總金額（元）"]  # fmt: skip


def parse_timezone(tz: str) -> str:
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise AppError(
            422, "INVALID_TIMEZONE", "Unknown time zone",
            f"'{tz}' is not an IANA time zone name such as Asia/Taipei or UTC.",
        ) from exc  # fmt: skip
    return tz


def ensure_can_read(principal: Principal, event: dict) -> None:
    """Admins and Viewers: every event. Users: only events they created."""
    if principal.role in ("admin", "viewer") or event["owner_id"] == principal.id:
        return
    raise AppError(403, "FORBIDDEN", "Forbidden", "Only the event's creator can see its report.")


async def authorize_sales_report(
    session: AsyncSession, principal: Principal, event_id: int
) -> None:
    """Check access before the router reserves the single export slot."""
    event = await get_event(session, principal, event_id)
    ensure_can_read(principal, event)


class _Book:
    """Thin wrapper so every XlsxWriter call happens in the worker thread."""

    def __init__(self, path: str) -> None:
        self.wb = xlsxwriter.Workbook(
            path,
            {
                "constant_memory": True,
                "in_memory": False,
                "tmpdir": os.path.dirname(path),
                "strings_to_formulas": False,
                "strings_to_urls": False,
            },
        )
        self.bold = self.wb.add_format({"bold": True})
        self.money = self.wb.add_format({"num_format": "#,##0"})
        self.int = self.wb.add_format({"num_format": "0"})
        self.pct = self.wb.add_format({"num_format": "0.0%"})
        self.when = self.wb.add_format({"num_format": "yyyy-mm-dd hh:mm:ss"})
        self.detail = None
        self.next_row = 1

    def summary(self, event: dict, totals, tz: str, exported_local: datetime) -> None:
        ws = self.wb.add_worksheet("摘要")
        ws.set_column(0, 0, 22)
        ws.set_column(1, 1, 40)
        rows = [
            ("活動名稱", event["title"], None),
            ("場地", event["venue"], None),
            ("活動編號", event["id"], self.int),
            (f"開賣時間（{tz}）", event["sale_start_local"], self.when),
            (f"截止時間（{tz}）", event["sale_end_local"], self.when),
            ("已付款訂單數", totals.orders, self.int),
            ("總售出張數", totals.tickets, self.int),
            ("票價總額（元）", totals.subtotal, self.money),
            ("服務費總額（元）", totals.service_fee, self.money),
            ("總營收（元）", totals.total, self.money),
            (f"匯出時間（{tz}）", exported_local, self.when),
            ("時區", f"本報表所有時間皆為 {tz}", None),
            ("計入範圍", "僅已付款訂單；待付款、已取消、已過期不計", None),
        ]
        for r, (label, value, fmt) in enumerate(rows):
            ws.write(r, 0, label, self.bold)
            if value is None:
                ws.write_blank(r, 1, None)
            elif fmt is None:
                ws.write_string(r, 1, str(value))
            else:
                ws.write(r, 1, value, fmt)

    def zones(self, zones) -> None:
        ws = self.wb.add_worksheet("區域彙總")
        headers = ["區域代碼", "區域名稱", "票價（元）", "座位數", "已售", "保留中", "可售",
                   "售出金額（元）", "售出率"]  # fmt: skip
        ws.write_row(0, 0, headers, self.bold)
        ws.set_column(0, 8, 14)
        for r, z in enumerate(zones, start=1):
            ws.write(r, 0, z.zone_code)
            ws.write_string(r, 1, z.name or "")
            ws.write_number(r, 2, z.price, self.money)
            ws.write_number(r, 3, z.seats, self.int)
            ws.write_number(r, 4, z.sold, self.int)
            ws.write_number(r, 5, z.held, self.int)
            ws.write_number(r, 6, z.available, self.int)
            ws.write_number(r, 7, z.sold_amount, self.money)
            ws.write_number(r, 8, (z.sold / z.seats) if z.seats else 0, self.pct)

    def start_detail(self, tz: str) -> None:
        ws = self.detail = self.wb.add_worksheet("訂單明細")
        ws.write_row(0, 0, [h.format(tz=tz) for h in DETAIL_HEADERS], self.bold)
        ws.set_column(0, 0, 10)
        ws.set_column(1, 2, 20)
        ws.set_column(3, 3, 28)
        ws.set_column(5, 5, 30)
        ws.set_column(6, 8, 14)
        ws.freeze_panes(1, 0)

    def detail_rows(self, rows) -> None:
        ws, r = self.detail, self.next_row
        for o in rows:
            ws.write_number(r, 0, o.id, self.int)
            ws.write_datetime(r, 1, o.created_local, self.when)
            if o.paid_local is not None:
                ws.write_datetime(r, 2, o.paid_local, self.when)
            ws.write_string(r, 3, o.email)
            ws.write_number(r, 4, o.quantity, self.int)
            ws.write_string(r, 5, o.seats or "")
            ws.write_number(r, 6, o.subtotal, self.money)
            ws.write_number(r, 7, o.service_fee, self.money)
            ws.write_number(r, 8, o.total, self.money)
            r += 1
        self.next_row = r

    def close(self) -> None:
        self.wb.close()


async def build_sales_report(
    session: AsyncSession, principal: Principal, event_id: int, tz: str
) -> tuple[str, str]:
    """Write the workbook to a temporary file. Returns (path, download name);
    the caller streams the file and deletes it."""
    tz = parse_timezone(tz)
    event = await get_event(session, principal, event_id)  # 404 if not visible
    ensure_can_read(principal, event)
    times = (
        await session.execute(
            text("""SELECT sale_start_at AT TIME ZONE :tz AS s, sale_end_at AT TIME ZONE :tz AS e,
                           now() AT TIME ZONE :tz AS now FROM events WHERE id = :e"""),
            {"tz": tz, "e": event_id},
        )
    ).one()
    totals = (await session.execute(text(SUMMARY_SQL), {"e": event_id})).one()
    zones = (await session.execute(text(ZONES_SQL), {"e": event_id})).all()
    event = {**event, "sale_start_local": times.s, "sale_end_local": times.e}

    fd, path = tempfile.mkstemp(prefix=f"sales-{event_id}-", suffix=".xlsx")
    os.close(fd)
    book = None
    try:
        book = await asyncio.to_thread(_Book, path)
        await asyncio.to_thread(book.summary, event, totals, tz, times.now)
        await asyncio.to_thread(book.zones, zones)
        await asyncio.to_thread(book.start_detail, tz)
        result = await session.stream(
            text(DETAIL_SQL),
            {"e": event_id, "tz": tz, "include_emails": principal.role != "viewer"},
        )
        async for batch in result.partitions(FETCH_ROWS):
            await asyncio.to_thread(book.detail_rows, batch)
        await asyncio.to_thread(book.close)
    except BaseException:
        if book is not None:
            try:
                book.close()
            except Exception:
                pass
        os.remove(path)
        raise
    finally:
        await session.rollback()  # end the read-only transaction holding the cursor
    stamp = times.now.strftime("%Y%m%d-%H%M")
    return path, f"sales-event-{event_id}-{stamp}.xlsx"
