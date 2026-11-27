"""Sales report: three sheets, right numbers, time zone stated, money as
numbers, permissions, and memory that does not grow with the orders (F5-01 ... F5-04)."""

import asyncio
import io
import os
import tracemalloc
from datetime import timedelta

import openpyxl
import pytest

from tests.ordering import callback, on_sale_event, order


@pytest.fixture
def paid_provider(monkeypatch):
    from app.payments import provider

    async def accepted(*a):
        return "http://pay/x"

    monkeypatch.setattr(provider, "create_payment", accepted)


@pytest.fixture
async def sold(client, db, make_user, login, paid_provider):
    """Event with zones A (1000) x10 and B (2010) x10: 2 paid orders, 1 pending, 1 cancelled."""
    owner = await make_user("owner@x.com")
    event_id, seats = await on_sale_event(db, owner)
    buyers = []
    for i in range(4):
        await make_user(f"b{i}@x.com")
        buyers.append(await login(f"b{i}@x.com"))

    async def buy(h, body):
        o = (await order(client, h, event_id, body)).json()
        return o

    async def pay(h, o):
        p = (await client.post(f"/api/v1/orders/{o['id']}/payments", json={}, headers=h)).json()
        r = await callback(client, p["payment_id"], o["id"], "succeeded", o["total"])
        assert r.json()["result"] == "paid"

    o1 = await buy(buyers[0], {"seat_ids": seats["A"][:2]})  # 2000 + fee 100
    await pay(buyers[0], o1)
    o2 = await buy(buyers[1], {"seat_ids": [seats["B"][0]]})  # 2010 + fee 100.5 -> 101
    await pay(buyers[1], o2)
    await buy(buyers[2], {"seat_ids": [seats["A"][5]]})  # pending: not a sale
    o4 = await buy(buyers[3], {"seat_ids": [seats["B"][5]]})
    await client.post(f"/api/v1/orders/{o4['id']}/cancel", headers=buyers[3])
    return {"event": event_id, "owner": await login("owner@x.com"), "paid": [o1, o2],
            "buyer": buyers[0]}  # fmt: skip


@pytest.fixture
async def admin(make_user, login):
    await make_user("admin@x.com", role="admin")
    return await login("admin@x.com")


async def _download(client, headers, event_id, **params):
    r = await client.get(f"/api/v1/events/{event_id}/reports/sales.xlsx", params=params,
                         headers=headers)  # fmt: skip
    return r


def _open(r):
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return openpyxl.load_workbook(io.BytesIO(r.content))


def _kv(ws) -> dict:
    return {row[0].value: row[1] for row in ws.iter_rows(min_row=1)}


async def test_three_sheets_with_sql_totals(client, sold):
    wb = _open(await _download(client, sold["owner"], sold["event"]))
    assert wb.sheetnames == ["摘要", "區域彙總", "訂單明細"]
    s = _kv(wb["摘要"])
    assert s["已付款訂單數"].value == 2
    assert s["總售出張數"].value == 3
    assert s["票價總額（元）"].value == 4010
    assert s["服務費總額（元）"].value == 201  # 100 + 101 (100.5 rounded half up)
    assert s["總營收（元）"].value == 4211
    assert "Asia/Taipei" in s["時區"].value


async def test_money_cells_are_numbers_with_a_number_format(client, sold):
    wb = _open(await _download(client, sold["owner"], sold["event"]))
    s = _kv(wb["摘要"])
    for label in ("票價總額（元）", "服務費總額（元）", "總營收（元）"):
        cell = s[label]
        assert cell.data_type == "n" and isinstance(cell.value, int)
        assert cell.number_format == "#,##0"
    detail = wb["訂單明細"]
    for col in (7, 8, 9):  # 票價小計, 服務費, 總金額
        cell = detail.cell(row=2, column=col)
        assert cell.data_type == "n" and cell.number_format == "#,##0"


async def test_zone_sheet_counts_seats_and_sales(client, sold):
    wb = _open(await _download(client, sold["owner"], sold["event"]))
    rows = list(wb["區域彙總"].iter_rows(min_row=2, values_only=True))
    by_zone = {r[0]: r for r in rows}
    # code, name, price, seats, sold, held, available, sold amount, rate
    assert by_zone["A"][2:8] == (1000, 10, 2, 1, 7, 2000)
    assert by_zone["B"][2:8] == (2010, 10, 1, 0, 9, 2010)
    assert by_zone["A"][8] == pytest.approx(0.2)
    assert wb["區域彙總"].cell(row=2, column=9).number_format == "0.0%"


async def test_only_paid_orders_are_listed_in_order(client, sold):
    wb = _open(await _download(client, sold["owner"], sold["event"]))
    rows = list(wb["訂單明細"].iter_rows(min_row=2, values_only=True))
    assert [r[0] for r in rows] == [o["id"] for o in sold["paid"]]
    first = rows[0]
    assert first[3] == "b0@x.com" and first[4] == 2
    assert first[5] == "A R1-1, A R1-2"
    assert first[6:9] == (2000, 100, 2100)


async def test_times_are_in_the_requested_zone_and_say_so(client, sold, db):
    created = await db.fetchval("SELECT created_at FROM orders WHERE id = $1",
                                sold["paid"][0]["id"])  # fmt: skip
    taipei = _open(await _download(client, sold["owner"], sold["event"], tz="Asia/Taipei"))
    utc = _open(await _download(client, sold["owner"], sold["event"], tz="UTC"))
    t_hdr = [c.value for c in taipei["訂單明細"][1]]
    u_hdr = [c.value for c in utc["訂單明細"][1]]
    assert t_hdr[1] == "下單時間（Asia/Taipei）" and u_hdr[1] == "下單時間（UTC）"
    t = taipei["訂單明細"].cell(row=2, column=2).value
    u = utc["訂單明細"].cell(row=2, column=2).value
    assert t - u == timedelta(hours=8)
    assert abs(u - created.replace(tzinfo=None)) < timedelta(seconds=1)
    assert taipei["訂單明細"].cell(row=2, column=2).number_format == "yyyy-mm-dd hh:mm:ss"


async def test_default_zone_comes_from_settings(client, sold):
    wb = _open(await _download(client, sold["owner"], sold["event"]))
    assert wb["訂單明細"].cell(row=1, column=2).value == "下單時間（Asia/Taipei）"


async def test_unknown_time_zone_is_422(client, sold):
    r = await _download(client, sold["owner"], sold["event"], tz="Mars/Olympus")
    assert r.status_code == 422 and r.json()["code"] == "INVALID_TIMEZONE"


async def test_who_may_export(client, sold, admin, make_user, login):
    await make_user("v@x.com", role="viewer")
    viewer = await login("v@x.com")
    assert (await _download(client, admin, sold["event"])).status_code == 200
    assert (await _download(client, viewer, sold["event"])).status_code == 200
    r = await _download(client, sold["buyer"], sold["event"])  # a User, not the creator
    assert r.status_code == 403
    assert (await _download(client, sold["owner"], 999999)).status_code == 404


async def test_one_export_at_a_time_per_replica(client, sold):
    from app.api.routers import reports

    async with reports._exports:  # an export is running
        r = await _download(client, sold["owner"], sold["event"])
    assert r.status_code == 429 and r.headers["retry-after"] == "5"
    assert r.json()["code"] == "EXPORT_BUSY"


async def test_the_temporary_file_is_removed(client, sold, monkeypatch):
    import tempfile

    made = []
    real = tempfile.mkstemp

    def spy(*a, **kw):
        fd, path = real(*a, **kw)
        made.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", spy)
    _open(await _download(client, sold["owner"], sold["event"]))
    await asyncio.sleep(0)
    assert made and not os.path.exists(made[0])


# ------------------------------------------------------------- memory (F5-04)
async def _peak_bytes(client, admin, event_id) -> tuple[int, int]:
    tracemalloc.start()
    try:
        r = await _download(client, admin, event_id)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert r.status_code == 200
    rows = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True)["訂單明細"].max_row
    return peak, rows - 1


@pytest.mark.slow
async def test_memory_does_not_grow_with_the_number_of_orders(client, db, admin):
    """10x the orders, about the same peak: rows stream from a cursor into a
    constant-memory writer, a batch at a time."""
    from bench.seed_orders import seed_orders

    small = await seed_orders(db, 2_000)
    large = await seed_orders(db, 20_000)
    peak_small, n_small = await _peak_bytes(client, admin, small)
    peak_large, n_large = await _peak_bytes(client, admin, large)
    assert (n_small, n_large) == (1_800, 18_000)  # 90 % paid
    # Measured: ~2.3 MB for 1,800 rows, ~2.7 MB for 18,000 (the difference is
    # mostly the larger response body the test client keeps in memory).
    assert peak_large < peak_small * 1.5, (peak_small, peak_large)
