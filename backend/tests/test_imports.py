"""Seat import end to end: upload API + background worker (F2-09 ... F2-16, DQ-5.2)."""

import asyncio
import json
import time

import httpx
import pytest

from app.core.config import get_settings
from app.imports import worker
from tests.test_events import payload

HEADER = "zone_code,row_label,seat_number\n"


def csv_bytes(rows: list[tuple]) -> bytes:
    return (HEADER + "".join(f"{z},{r},{n}\n" for z, r, n in rows)).encode()


@pytest.fixture
async def owner(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    r = await client.post("/api/v1/events", json=payload(), headers=h)
    return {"h": h, "event_id": r.json()["id"]}


async def upload(client, owner, content: bytes, name="seats.csv", mode=None, headers=None):
    data = {"mode": mode} if mode else {}
    return await client.post(
        f"/api/v1/events/{owner['event_id']}/seat-imports",
        files={"file": (name, content, "text/csv")},
        data=data,
        headers=headers or owner["h"],
    )


async def run_worker():
    await worker.run_import_jobs()


async def job(client, owner, job_id):
    return (await client.get(f"/api/v1/seat-imports/{job_id}", headers=owner["h"])).json()


async def errors(client, owner, job_id):
    r = await client.get(f"/api/v1/seat-imports/{job_id}/errors", headers=owner["h"])
    return [(e["row_number"], e["reason"]) for e in r.json()["items"]]


# --------------------------------------------------------------- happy path
async def test_csv_import_runs_in_background_and_reports_progress(client, owner, db):
    r = await upload(client, owner, csv_bytes([("A", "1", i) for i in range(1, 6)]))
    assert r.status_code == 202
    j = r.json()
    assert j["status"] == "queued" and j["total_rows"] == 5 and j["progress"] == 0.0
    assert r.headers["location"] == f"/api/v1/seat-imports/{j['id']}"

    await run_worker()
    j = await job(client, owner, j["id"])
    assert j["status"] == "succeeded"
    assert (j["inserted_rows"], j["error_rows"], j["progress"]) == (5, 0, 1.0)
    assert await db.fetchval("SELECT count(*) FROM seats WHERE event_id=$1", owner["event_id"]) == 5


async def test_json_import(client, owner, db):
    doc = {"seats": [{"zone_code": "B", "row_label": "R1", "seat_number": n} for n in (1, 2)]}
    r = await upload(client, owner, json.dumps(doc).encode(), name="seats.json")
    await run_worker()
    assert (await job(client, owner, r.json()["id"]))["inserted_rows"] == 2


# ------------------------------------------------------------- invalid rows
BAD_FILE = csv_bytes([("A", "1", 1), ("Z", "1", 2), ("A", "1", "x"), ("A", "1", 1), ("A", "1", 3)])


async def test_all_or_nothing_imports_nothing_when_any_row_is_invalid(client, owner, db):
    r = await upload(client, owner, BAD_FILE)  # default mode
    await run_worker()
    j = await job(client, owner, r.json()["id"])
    assert j["status"] == "failed" and j["inserted_rows"] == 0 and j["error_rows"] == 3
    assert "all_or_nothing" in j["error_message"]
    assert await db.fetchval("SELECT count(*) FROM seats") == 0
    assert await errors(client, owner, j["id"]) == [
        (3, "unknown zone_code 'Z'"),
        (4, "seat_number must be a positive integer"),
        (5, "duplicate of row 2 in this file"),
    ]


async def test_skip_invalid_imports_valid_rows_and_reports_the_rest(client, owner, db):
    r = await upload(client, owner, BAD_FILE, mode="skip_invalid")
    await run_worker()
    j = await job(client, owner, r.json()["id"])
    assert (j["status"], j["inserted_rows"], j["error_rows"]) == ("succeeded", 2, 3)
    assert await db.fetchval("SELECT count(*) FROM seats") == 2


async def test_rows_matching_existing_seats_are_errors(client, owner, db):
    await upload(client, owner, csv_bytes([("A", "1", 1), ("A", "1", 2)]))
    await run_worker()
    r = await upload(client, owner, csv_bytes([("A", "1", 2), ("A", "1", 3)]), mode="skip_invalid")
    await run_worker()
    j = await job(client, owner, r.json()["id"])
    assert (j["inserted_rows"], j["error_rows"]) == (1, 1)
    assert await errors(client, owner, j["id"]) == [(2, "seat already exists in this event")]


async def test_error_report_is_paginated(client, owner):
    content = csv_bytes([("Z", "1", i) for i in range(1, 26)])
    r = await upload(client, owner, content)
    await run_worker()
    url = f"/api/v1/seat-imports/{r.json()['id']}/errors"
    page1 = (await client.get(url, params={"limit": 20}, headers=owner["h"])).json()
    page2 = (
        await client.get(
            url, params={"limit": 20, "cursor": page1["next_cursor"]}, headers=owner["h"]
        )
    ).json()
    rows = [e["row_number"] for e in page1["items"] + page2["items"]]
    assert rows == list(range(2, 27)) and page2["has_more"] is False


async def test_error_report_downloads_as_csv(client, owner):
    content = csv_bytes([("A", "1", 1), ("Z", "1", 2), ("A", "1", "x")])
    r = await upload(client, owner, content, mode="skip_invalid")
    await run_worker()
    r = await client.get(f"/api/v1/seat-imports/{r.json()['id']}/errors.csv", headers=owner["h"])
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    assert r.text.splitlines() == [
        "\ufeffrow_number,reason,raw",
        "3,unknown zone_code 'Z',\"Z,1,2\"",
        '4,seat_number must be a positive integer,"A,1,x"',
    ]


async def test_error_csv_streams_large_reports(client, owner):
    content = csv_bytes([("Z", "1", i) for i in range(1, 2501)])
    r = await upload(client, owner, content, mode="skip_invalid")
    await run_worker()
    r = await client.get(f"/api/v1/seat-imports/{r.json()['id']}/errors.csv", headers=owner["h"])
    lines = r.text.splitlines()
    assert len(lines) == 2501  # header + every error, across several 1,000-row batches
    assert lines[-1].startswith("2501,")


# ------------------------------------------------------------ deduplication
async def test_same_file_again_returns_the_existing_job(client, owner, db):
    content = csv_bytes([("A", "1", 1)])
    first = await upload(client, owner, content)
    again = await upload(client, owner, content, name="renamed.csv", mode="skip_invalid")
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    await run_worker()
    assert await db.fetchval("SELECT count(*) FROM import_jobs") == 1
    assert await db.fetchval("SELECT count(*) FROM seats") == 1


@pytest.mark.concurrency
async def test_concurrent_uploads_of_the_same_file_create_one_job(app, make_user, db):
    await make_user("o@x.com")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/v1/auth/login", json={"email": "o@x.com", "password": "password123"})
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        eid = (await c.post("/api/v1/events", json=payload(), headers=h)).json()["id"]
        content = csv_bytes([("A", "1", 1)])
        results = await asyncio.gather(
            *(
                c.post(f"/api/v1/events/{eid}/seat-imports",
                       files={"file": ("s.csv", content, "text/csv")}, headers=h)
                for _ in range(8)
            )
        )  # fmt: skip
    assert sorted(r.status_code for r in results) == [200] * 7 + [202]
    assert len({r.json()["id"] for r in results}) == 1


# ------------------------------------------------------------------ limits
async def test_file_over_size_limit_is_413(client, owner, monkeypatch):
    monkeypatch.setattr(get_settings(), "import_max_bytes", 100)
    r = await upload(client, owner, csv_bytes([("A", "1", i) for i in range(1, 50)]))
    assert r.status_code == 413 and r.json()["code"] == "PAYLOAD_TOO_LARGE"


async def test_csv_over_row_limit_is_rejected_at_upload(client, owner, monkeypatch, db):
    monkeypatch.setattr(get_settings(), "import_max_rows", 3)
    r = await upload(client, owner, csv_bytes([("A", "1", i) for i in range(1, 5)]))
    assert r.status_code == 422
    assert r.json()["code"] == "TOO_MANY_ROWS"
    assert "4 data rows" in r.json()["detail"]
    assert await db.fetchval("SELECT count(*) FROM import_jobs") == 0


async def test_csv_at_exactly_the_row_limit_is_accepted(client, owner, monkeypatch):
    monkeypatch.setattr(get_settings(), "import_max_rows", 3)
    content = HEADER.encode() + b"\nA,1,1\n\nA,1,2\nA,1,3\n\n"  # blank lines do not count
    r = await upload(client, owner, content)
    assert r.status_code == 202 and r.json()["total_rows"] == 3


async def test_json_over_row_limit_fails_the_job(client, owner, monkeypatch, db):
    """JSON is not parsed in the API process (memory), so the worker enforces it."""
    monkeypatch.setattr(get_settings(), "import_max_rows", 3)
    doc = [{"zone_code": "A", "row_label": "1", "seat_number": i} for i in range(1, 5)]
    r = await upload(client, owner, json.dumps(doc).encode(), name="s.json")
    assert r.status_code == 202
    await run_worker()
    j = await job(client, owner, r.json()["id"])
    assert j["status"] == "failed" and "more than 3 rows" in j["error_message"]
    assert await db.fetchval("SELECT count(*) FROM seats") == 0


async def test_missing_column_fails_the_job_with_a_clear_message(client, owner):
    r = await upload(client, owner, b"zone_code,seat_number\nA,1\n")
    await run_worker()
    j = await job(client, owner, r.json()["id"])
    assert j["status"] == "failed" and "row_label" in j["error_message"]


async def test_cannot_import_into_a_published_event(client, owner, db):
    await upload(client, owner, csv_bytes([("A", "1", 1)]))
    await run_worker()
    await client.post(f"/api/v1/events/{owner['event_id']}/publish", headers=owner["h"])
    r = await upload(client, owner, csv_bytes([("A", "1", 2)]))
    assert r.status_code == 409


async def test_publish_waits_for_a_pending_import(client, owner):
    await upload(client, owner, csv_bytes([("A", "1", 1)]))
    r = await client.post(f"/api/v1/events/{owner['event_id']}/publish", headers=owner["h"])
    assert r.status_code == 409  # import still queued
    await run_worker()
    r = await client.post(f"/api/v1/events/{owner['event_id']}/publish", headers=owner["h"])
    assert r.status_code == 200


# ------------------------------------------------------------- permissions
async def test_job_and_error_report_are_hidden_from_other_users(client, owner, make_user, login):
    r = await upload(client, owner, csv_bytes([("Z", "1", 1)]))
    await run_worker()
    await make_user("x@x.com")
    other = await login("x@x.com")
    jid = r.json()["id"]
    for path in ("", "/errors", "/errors.csv"):
        r = await client.get(f"/api/v1/seat-imports/{jid}{path}", headers=other)
        assert r.status_code == 404, path


async def test_deactivated_creator_job_is_cancelled_and_imports_nothing(client, owner, db):
    """DQ-5.2: the job runs with the creator's current rights."""
    r = await upload(client, owner, csv_bytes([("A", "1", i) for i in range(1, 4)]))
    await db.execute("UPDATE users SET is_active = false WHERE email = 'o@x.com'")
    await run_worker()
    status, msg = await db.fetchrow(
        "SELECT status, error_message FROM import_jobs WHERE id=$1", r.json()["id"]
    )
    assert status == "cancelled" and "deactivated" in msg
    assert await db.fetchval("SELECT count(*) FROM seats") == 0


# -------------------------------------------------------- worker robustness
@pytest.mark.concurrency
async def test_two_workers_never_claim_the_same_job(client, owner, db):
    await upload(client, owner, csv_bytes([("A", "1", 1)]))
    claims = await asyncio.gather(*(worker.claim_next(f"w{i}") for i in range(5)))
    assert sum(c is not None for c in claims) == 1


async def test_crashed_workers_job_is_reclaimed_and_finished(client, owner, db):
    r = await upload(client, owner, csv_bytes([("A", "1", 1), ("A", "1", 2)]))
    jid = r.json()["id"]
    assert await worker.claim_next("crashed") is not None  # then "kill -9": no further progress
    assert await worker.claim_next("other") is None  # heartbeat still fresh
    await db.execute(
        "UPDATE import_jobs SET heartbeat_at = now() - interval '1 hour' WHERE id=$1", jid
    )
    await run_worker()
    j = await job(client, owner, jid)
    assert j["status"] == "succeeded" and j["inserted_rows"] == 2


async def test_a_slow_worker_whose_job_was_reclaimed_cannot_double_import(client, owner, db):
    r = await upload(client, owner, csv_bytes([("A", "1", 1), ("A", "1", 2)]))
    jid = r.json()["id"]
    slow = await worker.claim_next("slow")
    await db.execute(
        "UPDATE import_jobs SET heartbeat_at = now() - interval '1 hour' WHERE id=$1", jid
    )
    fast = await worker.claim_next("fast")
    assert await worker.process(fast, "fast") == "succeeded"
    assert await worker.process(slow, "slow") == "abandoned"
    assert await db.fetchval("SELECT count(*) FROM seats") == 2


# ------------------------------------------------------------- performance
@pytest.mark.slow
async def test_100k_rows_import_within_60_seconds(client, owner, db):
    """F2-11. Prints the measured time; LOADTEST.md records it."""
    rows = [(z, f"R{r}", n) for z in ("A", "B") for r in range(1, 251) for n in range(1, 201)]
    assert len(rows) == 100_000
    content = csv_bytes(rows)
    assert len(content) < 20 * 1024 * 1024

    t0 = time.perf_counter()
    r = await upload(client, owner, content)
    upload_s = time.perf_counter() - t0
    await run_worker()
    total_s = time.perf_counter() - t0

    j = await job(client, owner, r.json()["id"])
    assert j["status"] == "succeeded" and j["inserted_rows"] == 100_000
    print(f"\n100k-row import: upload {upload_s:.2f}s, total {total_s:.2f}s")
    assert total_s < 60
