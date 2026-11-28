"""Event CRUD, visibility, optimistic locking and keyset pagination (F2-01 ... F2-08)."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx

EVENTS = "/api/v1/events"


def payload(title="Concert", start_offset_h=24, zones=None, **extra):
    start = datetime(2027, 1, 1, tzinfo=UTC) + timedelta(hours=start_offset_h)
    return {
        "title": title,
        "description": "desc",
        "category": "concert",
        "venue": "Taipei Arena",
        "sale_start_at": start.isoformat(),
        "sale_end_at": (start + timedelta(days=7)).isoformat(),
        "zones": zones or [{"zone_code": "A", "name": "VIP", "price": 3200},
                           {"zone_code": "B", "name": "Floor", "price": 1800}],
        **extra,
    }  # fmt: skip


async def _create(client, headers, **kw):
    r = await client.post(EVENTS, json=payload(**kw), headers=headers)
    assert r.status_code == 201, r.text
    return r.json(), r.headers["etag"]


async def _add_seat(db, event_id, zone="A", row="1", number=1):
    zone_id = await db.fetchval(
        "SELECT id FROM zones WHERE event_id=$1 AND zone_code=$2", event_id, zone
    )
    await db.execute(
        "INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number) VALUES ($1,$2,$3,$4,$5)",
        event_id, zone_id, zone, row, number,
    )  # fmt: skip


async def test_create_returns_draft_with_zones_etag_and_location(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    r = await client.post(EVENTS, json=payload(), headers=h)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "draft" and body["version"] == 1 and body["seat_count"] == 0
    assert [z["zone_code"] for z in body["zones"]] == ["A", "B"]
    assert r.headers["etag"] == '"1"'
    assert r.headers["location"] == f"/api/v1/events/{body['id']}"


async def test_create_validates_sale_window_zones_and_timezone(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    bad_window = payload()
    bad_window["sale_end_at"] = bad_window["sale_start_at"]
    dup_zone = payload(zones=[{"zone_code": "A", "price": 1}, {"zone_code": "A", "price": 2}])
    naive = payload()
    naive["sale_start_at"] = "2027-01-01T00:00:00"
    for body in (bad_window, dup_zone, naive):
        r = await client.post(EVENTS, json=body, headers=h)
        assert r.status_code == 422, body


async def test_drafts_are_hidden_from_other_users(client, make_user, login):
    await make_user("o@x.com")
    await make_user("x@x.com")
    await make_user("admin@x.com", role="admin")
    owner, other, admin = await login("o@x.com"), await login("x@x.com"), await login("admin@x.com")
    event, _ = await _create(client, owner)

    assert (await client.get(f"{EVENTS}/{event['id']}", headers=other)).status_code == 404
    assert (await client.get(EVENTS, headers=other)).json()["items"] == []
    assert (await client.get(f"{EVENTS}/{event['id']}", headers=owner)).status_code == 200
    assert (await client.get(f"{EVENTS}/{event['id']}", headers=admin)).status_code == 200


async def test_update_requires_if_match_and_bumps_version(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    event, tag = await _create(client, h)
    url = f"{EVENTS}/{event['id']}"

    r = await client.patch(url, json={"title": "New"}, headers=h)
    assert r.status_code == 428

    r = await client.patch(url, json={"title": "New"}, headers={**h, "If-Match": tag})
    assert r.status_code == 200
    assert r.json()["title"] == "New" and r.json()["version"] == 2
    assert r.headers["etag"] == '"2"'

    stale = await client.patch(url, json={"title": "Old"}, headers={**h, "If-Match": tag})
    assert stale.status_code == 412
    assert stale.json()["code"] == "VERSION_MISMATCH"


async def test_concurrent_edits_with_same_version_cannot_overwrite_each_other(app, make_user, db):
    await make_user("o@x.com")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/v1/auth/login", json={"email": "o@x.com", "password": "password123"})
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        r = await c.post(EVENTS, json=payload(), headers=h)
        eid, tag = r.json()["id"], r.headers["etag"]
        results = await asyncio.gather(
            *(
                c.patch(f"{EVENTS}/{eid}", json={"title": f"T{i}"}, headers={**h, "If-Match": tag})
                for i in range(5)
            )
        )
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 412, 412, 412, 412]
    winner = next(r for r in results if r.status_code == 200).json()["title"]
    assert await db.fetchval("SELECT title FROM events WHERE id=$1", eid) == winner


async def test_sale_window_is_validated_after_partial_update(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    event, tag = await _create(client, h)
    r = await client.patch(
        f"{EVENTS}/{event['id']}",
        json={"sale_end_at": "2020-01-01T00:00:00Z"},
        headers={**h, "If-Match": tag},
    )
    assert r.status_code == 422


async def test_zones_can_be_upserted_in_draft_but_not_after_publish(client, make_user, login, db):
    await make_user("o@x.com")
    h = await login("o@x.com")
    event, tag = await _create(client, h)
    url = f"{EVENTS}/{event['id']}"
    r = await client.patch(
        url,
        json={"zones": [{"zone_code": "A", "price": 5000}, {"zone_code": "C", "price": 800}]},
        headers={**h, "If-Match": tag},
    )
    prices = {z["zone_code"]: z["price"] for z in r.json()["zones"]}
    assert prices == {"A": 5000, "B": 1800, "C": 800}

    await _add_seat(db, event["id"])
    r = await client.post(f"{url}/publish", headers=h)
    r = await client.patch(
        url, json={"zones": [{"zone_code": "A", "price": 1}]},
        headers={**h, "If-Match": r.headers["etag"]},
    )  # fmt: skip
    assert r.status_code == 409


async def test_publish_requires_seats_and_happens_once(client, make_user, login, db):
    await make_user("o@x.com")
    h = await login("o@x.com")
    event, _ = await _create(client, h)
    url = f"{EVENTS}/{event['id']}/publish"
    assert (await client.post(url, headers=h)).status_code == 409  # no seats
    await _add_seat(db, event["id"])
    r = await client.post(url, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "published"
    assert (await client.post(url, headers=h)).status_code == 409


async def test_published_events_are_visible_to_viewers(client, make_user, login, db):
    await make_user("o@x.com")
    await make_user("v@x.com", role="viewer")
    owner, viewer = await login("o@x.com"), await login("v@x.com")
    event, _ = await _create(client, owner)
    await _add_seat(db, event["id"])
    await client.post(f"{EVENTS}/{event['id']}/publish", headers=owner)
    assert (await client.get(f"{EVENTS}/{event['id']}", headers=viewer)).status_code == 200
    seats = (await client.get(f"{EVENTS}/{event['id']}/seats", headers=viewer)).json()
    assert seats["seq"] == 0
    assert seats["seats"][0]["status"] == "available"


async def test_delete_requires_if_match_and_is_refused_when_orders_exist(
    client, make_user, login, db
):
    uid = await make_user("o@x.com")
    h = await login("o@x.com")
    event, tag = await _create(client, h)
    url = f"{EVENTS}/{event['id']}"

    await db.execute(
        """INSERT INTO orders (user_id, event_id, status, quantity, subtotal, service_fee,
                               total, hold_expires_at)
           VALUES ($1, $2, 'cancelled', 1, 0, 0, 0, now())""",
        uid, event["id"],
    )  # fmt: skip
    assert (await client.delete(url, headers=h)).status_code == 428
    r = await client.delete(url, headers={**h, "If-Match": tag})
    assert r.status_code == 409 and r.json()["code"] == "EVENT_HAS_ORDERS"

    await db.execute("DELETE FROM orders")
    assert (await client.delete(url, headers={**h, "If-Match": tag})).status_code == 204
    assert (await client.get(url, headers=h)).status_code == 404


async def test_only_owner_or_admin_can_change_an_event(client, make_user, login, db):
    await make_user("o@x.com")
    await make_user("x@x.com")
    owner, other = await login("o@x.com"), await login("x@x.com")
    event, tag = await _create(client, owner)
    await _add_seat(db, event["id"])
    await client.post(f"{EVENTS}/{event['id']}/publish", headers=owner)  # now visible to other
    r = await client.patch(
        f"{EVENTS}/{event['id']}", json={"title": "hijack"}, headers={**other, "If-Match": '"2"'}
    )
    assert r.status_code == 403


# ------------------------------------------------------------ pagination
async def test_list_filters_and_sorts(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    await _create(client, h, title="B show", start_offset_h=2, category="concert")
    await _create(client, h, title="A show", start_offset_h=3, category="sports")
    await _create(client, h, title="C show", start_offset_h=1, category="concert")

    titles = lambda r: [e["title"] for e in r.json()["items"]]  # noqa: E731
    assert titles(await client.get(EVENTS, headers=h)) == ["C show", "B show", "A show"]
    assert titles(await client.get(EVENTS, params={"sort": "-title"}, headers=h)) == [
        "C show", "B show", "A show",
    ]  # fmt: skip
    assert titles(await client.get(EVENTS, params={"sort": "title"}, headers=h)) == [
        "A show", "B show", "C show",
    ]  # fmt: skip
    assert titles(await client.get(EVENTS, params={"category": "sports"}, headers=h)) == ["A show"]
    assert titles(await client.get(EVENTS, params={"q": "B sh"}, headers=h)) == ["B show"]


async def test_management_list_counts_seats_by_status_only_when_asked(client, make_user, login, db):
    await make_user("o@x.com")
    h = await login("o@x.com")
    event, _ = await _create(client, h)
    for n in range(1, 5):
        await _add_seat(db, event["id"], number=n)
    await db.execute("UPDATE seats SET status = 'held' WHERE seat_number = 2")
    await db.execute("UPDATE seats SET status = 'sold' WHERE seat_number IN (3, 4)")

    (plain,) = (await client.get(EVENTS, params={"mine": True}, headers=h)).json()["items"]
    assert plain["seat_stats"] is None  # the public list does not pay for the counts
    r = await client.get(EVENTS, params={"mine": True, "seat_stats": True}, headers=h)
    (item,) = r.json()["items"]
    assert item["seat_count"] == 4
    assert item["seat_stats"] == {"available": 1, "held": 1, "sold": 2}


async def test_paging_while_events_are_created_has_no_duplicates_or_gaps(client, make_user, login):
    """F2-03: new rows inserted mid-pagination (anywhere in the sort order) never
    cause a row to be returned twice, and every row that existed when paging
    started is returned exactly once."""
    await make_user("o@x.com")
    h = await login("o@x.com")
    original = []
    for i in range(10):
        e, _ = await _create(client, h, title=f"E{i:02d}", start_offset_h=i * 10)
        original.append(e["id"])

    seen, cursor, n = [], None, 0
    for sort in ("sale_start_at", "-created_at"):
        seen, cursor = [], None
        while True:
            params = {"limit": 3, "sort": sort} | ({"cursor": cursor} if cursor else {})
            page = (await client.get(EVENTS, params=params, headers=h)).json()
            seen += [e["id"] for e in page["items"]]
            # Insert one event sorting before, and one after, the current position.
            n += 1
            await _create(client, h, title=f"new{n}a", start_offset_h=-n)
            await _create(client, h, title=f"new{n}b", start_offset_h=1000 + n)
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        assert len(seen) == len(set(seen)), f"duplicates with sort={sort}"
        assert set(original) <= set(seen), f"gaps with sort={sort}"


async def test_bad_cursor_is_422(client, make_user, login):
    await make_user("o@x.com")
    h = await login("o@x.com")
    r = await client.get(EVENTS, params={"cursor": "not-a-cursor"}, headers=h)
    assert r.status_code == 422 and r.json()["code"] == "INVALID_CURSOR"
