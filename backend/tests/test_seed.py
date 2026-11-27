"""The test accounts are created automatically and seeding is idempotent (D-07)."""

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
