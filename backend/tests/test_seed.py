"""The test accounts are created automatically and seeding is idempotent (D-07)."""

import pytest

from app.core.config import get_settings
from app.seed import seed


async def test_seed_creates_one_account_per_role_and_is_idempotent(client, db):
    await seed()
    await seed()  # running twice must not fail or duplicate
    rows = await db.fetch("SELECT email, role FROM users ORDER BY role")
    assert [(r["email"], r["role"]) for r in rows] == [
        ("admin@hctm.local", "admin"),
        ("user@hctm.local", "user"),
        ("viewer@hctm.local", "viewer"),
    ]


async def test_seed_accounts_can_log_in_with_configured_passwords(client):
    await seed()
    s = get_settings()
    for email, password in [
        (s.seed_admin_email, s.seed_admin_password),
        (s.seed_user_email, s.seed_user_password),
        (s.seed_viewer_email, s.seed_viewer_password),
    ]:
        r = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert r.status_code == 200, (email, r.text)


async def test_demo_events_are_created_once_on_an_empty_database(db):
    await seed()
    await seed()  # a restart must not add them again
    rows = await db.fetch(
        """SELECT e.status, e.category, u.email AS owner,
                  e.sale_start_at <= now() AND now() < e.sale_end_at AS on_sale,
                  (SELECT count(*) FROM seats s WHERE s.event_id = e.id) AS seats,
                  (SELECT string_agg(zone_code, ',' ORDER BY zone_code)
                   FROM zones z WHERE z.event_id = e.id) AS zones
           FROM events e JOIN users u ON u.id = e.owner_id ORDER BY e.id"""
    )
    assert [(r["status"], r["on_sale"], r["seats"]) for r in rows] == [
        ("published", True, 500),  # buy right away
        ("published", False, 340),  # opens in a few hours
        ("draft", False, 0),  # ready for a seat import
    ]
    assert {r["owner"] for r in rows} == {get_settings().seed_user_email}
    assert rows[2]["zones"] == "A,B,C"  # the zones of samples/seats_small.csv


async def test_demo_descriptions_pass_the_rich_text_allowlist(db):
    await seed()
    for d in await db.fetch("SELECT description FROM events"):
        assert d["description"].startswith("<p>") and "<script" not in d["description"]


async def test_deleted_demo_events_do_not_come_back_on_restart(db):
    await seed()
    await db.execute("DELETE FROM events")  # the owner deleted the demos
    await seed()  # e.g. docker compose up again
    assert await db.fetchval("SELECT count(*) FROM events") == 0


@pytest.mark.parametrize("setting", [("seed_demo_events", False), ("app_env", "production")])
async def test_demo_events_can_be_turned_off(db, monkeypatch, setting):
    from app.core.db import get_sessionmaker
    from app.seed import seed_demo_events

    monkeypatch.setattr(get_settings(), *setting)
    async with get_sessionmaker()() as session:
        assert await seed_demo_events(session, user_was_created=True) == 0
    assert await db.fetchval("SELECT count(*) FROM events") == 0
