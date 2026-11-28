"""Registration, login, logout and immediate credential invalidation (F1-01, F1-02, DQ-5.1)."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.auth import cache
from app.auth.cache import UserState
from app.auth.security import encode_access_token
from app.core.config import get_settings

ME = "/api/v1/auth/me"


# ------------------------------------------------------------ registration
async def test_register_creates_a_user_role_account(client):
    r = await client.post(
        "/api/v1/auth/register",
        json={"email": "new@x.com", "password": "password123", "display_name": "N"},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["role"] == "user" and body["is_active"] is True
    assert "password" not in r.text and "hash" not in r.text


async def test_register_rejects_duplicate_email_case_insensitively(client):
    await client.post(
        "/api/v1/auth/register", json={"email": "Dup@x.com", "password": "password123"}
    )
    r = await client.post(
        "/api/v1/auth/register", json={"email": "dup@X.com", "password": "password123"}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "EMAIL_TAKEN"


async def test_register_validates_input_with_field_errors(client):
    r = await client.post(
        "/api/v1/auth/register", json={"email": "not-an-email", "password": "short"}
    )
    assert r.status_code == 422
    fields = {e["field"] for e in r.json()["errors"]}
    assert fields == {"email", "password"}


async def test_register_cannot_choose_a_role(client):
    r = await client.post(
        "/api/v1/auth/register",
        json={"email": "sneaky@x.com", "password": "password123", "role": "admin"},
    )
    assert r.status_code == 201
    assert r.json()["role"] == "user"


# ------------------------------------------------------------------- login
async def test_login_returns_token_usable_on_protected_routes(client, make_user, login):
    await make_user("a@x.com")
    headers = await login("a@x.com")
    r = await client.get(ME, headers=headers)
    assert r.status_code == 200
    assert r.json()["email"] == "a@x.com"


@pytest.mark.parametrize(
    "email,password", [("a@x.com", "wrong-password"), ("nobody@x.com", "password123")]
)
async def test_login_failure_does_not_reveal_whether_the_account_exists(
    client, make_user, email, password
):
    await make_user("a@x.com")
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 401
    assert r.json()["code"] == "INVALID_CREDENTIALS"


async def test_disabled_user_cannot_log_in(client, make_user):
    await make_user("off@x.com", active=False)
    r = await client.post(
        "/api/v1/auth/login", json={"email": "off@x.com", "password": "password123"}
    )
    assert r.status_code == 403
    assert r.json()["code"] == "USER_DISABLED"


# ---------------------------------------------------------- bad credentials
async def test_missing_token_is_401_with_bearer_challenge(client):
    r = await client.get(ME)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["code"] == "UNAUTHENTICATED"


async def test_tampered_token_is_rejected(client, make_user, login):
    await make_user("a@x.com")
    headers = await login("a@x.com")
    token = headers["Authorization"].removeprefix("Bearer ")
    # Change one signature character in the middle, to a different one. Not the
    # last characters: base64url ignores the final character's padding bits, so
    # "token[:-2] + 'xx'" decoded to the same signature about once in 1,000 runs.
    i = len(token) - 10
    tampered = token[:i] + ("A" if token[i] != "A" else "B") + token[i + 1 :]
    r = await client.get(ME, headers={"Authorization": f"Bearer {tampered}"})
    assert r.status_code == 401


async def test_expired_token_is_rejected(client, make_user, db):
    uid = await make_user("a@x.com")
    sid = "00000000-0000-0000-0000-000000000001"
    await db.execute(
        "INSERT INTO sessions (id, user_id, expires_at) VALUES ($1, $2, now() - interval '1 minute')",
        sid,
        uid,
    )
    token = encode_access_token(uid, sid, 0, "user", datetime.now(UTC) - timedelta(minutes=1))
    r = await client.get(ME, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


# ------------------------------------------------- immediate invalidation
async def test_logout_invalidates_that_token_immediately(client, make_user, login):
    await make_user("a@x.com")
    headers = await login("a@x.com")
    assert (await client.get(ME, headers=headers)).status_code == 200  # now cached as valid

    assert (await client.post("/api/v1/auth/logout", headers=headers)).status_code == 204
    assert (await client.get(ME, headers=headers)).status_code == 401


async def test_logout_leaves_the_users_other_sessions_alive(client, make_user, login):
    await make_user("a@x.com")
    laptop, phone = await login("a@x.com"), await login("a@x.com")
    await client.post("/api/v1/auth/logout", headers=laptop)
    assert (await client.get(ME, headers=laptop)).status_code == 401
    assert (await client.get(ME, headers=phone)).status_code == 200


async def test_deactivating_a_user_kills_all_their_tokens_immediately(client, make_user, login):
    await make_user("admin@x.com", role="admin")
    uid = await make_user("a@x.com")
    admin = await login("admin@x.com")
    laptop, phone = await login("a@x.com"), await login("a@x.com")
    for h in (laptop, phone):
        assert (await client.get(ME, headers=h)).status_code == 200  # warm the cache

    r = await client.patch(f"/api/v1/admin/users/{uid}", json={"is_active": False}, headers=admin)
    assert r.status_code == 200 and r.json()["is_active"] is False

    for h in (laptop, phone):
        assert (await client.get(ME, headers=h)).status_code == 401


async def test_role_change_kills_old_tokens_and_new_login_carries_new_role(
    client, make_user, login
):
    await make_user("admin@x.com", role="admin")
    uid = await make_user("a@x.com")
    admin, old = await login("admin@x.com"), await login("a@x.com")
    assert (await client.get(ME, headers=old)).status_code == 200

    await client.patch(f"/api/v1/admin/users/{uid}", json={"role": "viewer"}, headers=admin)

    assert (await client.get(ME, headers=old)).status_code == 401
    new = await login("a@x.com")
    assert (await client.get(ME, headers=new)).json()["role"] == "viewer"


async def test_patch_without_a_real_change_keeps_tokens_valid(client, make_user, login):
    await make_user("admin@x.com", role="admin")
    uid = await make_user("a@x.com")
    admin, user = await login("admin@x.com"), await login("a@x.com")
    await client.patch(f"/api/v1/admin/users/{uid}", json={"role": "user"}, headers=admin)
    assert (await client.get(ME, headers=user)).status_code == 200


# ------------------------------------------------------- cache behaviour
async def test_cache_is_filled_on_first_check(client, make_user, login):
    from app.core.redis import get_redis

    uid = await make_user("a@x.com")
    headers = await login("a@x.com")
    await client.get(ME, headers=headers)
    assert await get_redis().get(f"auth:user:{uid}") == "0|user|1"


async def test_stale_reader_cannot_overwrite_a_newer_revocation(client, make_user):
    """Reader loads old state from the DB, writer commits + publishes, then the
    reader's late fill arrives: the newer value must survive (SET NX)."""
    uid = await make_user("a@x.com")
    sid = "00000000-0000-0000-0000-0000000000aa"
    await cache.publish_user_state(uid, UserState(1, "user", False))  # writer (new)
    await cache.publish_session_revoked(sid)
    await cache.fill(sid, uid, True, UserState(0, "user", True))  # late reader (old)
    sess, user = await cache.read(sid, uid)
    assert sess is False
    assert user == UserState(1, "user", False)


async def test_redis_outage_falls_back_to_the_database(client, make_user, login, monkeypatch):
    await make_user("admin@x.com", role="admin")
    uid = await make_user("a@x.com")
    admin, user = await login("admin@x.com"), await login("a@x.com")

    def broken_redis():
        raise ConnectionError("redis down")

    monkeypatch.setattr(cache, "get_redis", broken_redis)
    assert (await client.get(ME, headers=user)).status_code == 200
    await client.patch(f"/api/v1/admin/users/{uid}", json={"is_active": False}, headers=admin)
    assert (await client.get(ME, headers=user)).status_code == 401


async def test_works_with_the_cache_disabled(client, make_user, login, monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_cache_enabled", False)
    await make_user("a@x.com")
    headers = await login("a@x.com")
    assert (await client.get(ME, headers=headers)).status_code == 200
    await client.post("/api/v1/auth/logout", headers=headers)
    assert (await client.get(ME, headers=headers)).status_code == 401


# ------------------------------------------------------- admin safeguards
async def test_last_active_admin_cannot_be_demoted_or_disabled(client, make_user, login):
    uid = await make_user("admin@x.com", role="admin")
    admin = await login("admin@x.com")
    for change in ({"role": "user"}, {"is_active": False}):
        r = await client.patch(f"/api/v1/admin/users/{uid}", json=change, headers=admin)
        assert r.status_code == 409
        assert r.json()["code"] == "LAST_ADMIN"


@pytest.mark.concurrency
async def test_two_admins_demoting_each_other_at_once_leaves_one_admin(app, make_user, db):
    """Without serialising the check, both requests would see 2 admins and the
    system would end up with none."""
    a = await make_user("a@x.com", role="admin")
    b = await make_user("b@x.com", role="admin")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:

        async def token(email):
            r = await c.post("/api/v1/auth/login", json={"email": email, "password": "password123"})
            return {"Authorization": f"Bearer {r.json()['access_token']}"}

        ha, hb = await token("a@x.com"), await token("b@x.com")
        r1, r2 = await asyncio.gather(
            c.patch(f"/api/v1/admin/users/{b}", json={"role": "user"}, headers=ha),
            c.patch(f"/api/v1/admin/users/{a}", json={"role": "user"}, headers=hb),
        )
    # Exactly one demotion wins. The loser is refused either by the last-admin
    # rule (409), by its own revoked token (401) or by the in-transaction
    # re-check of its admin rights (403), depending on interleaving.
    codes = sorted([r1.status_code, r2.status_code])
    assert codes[0] == 200 and codes[1] in (401, 403, 409), codes
    assert await db.fetchval("SELECT count(*) FROM users WHERE role='admin' AND is_active") == 1


async def test_admin_whose_rights_were_revoked_mid_flight_cannot_finish(
    client, make_user, login, db
):
    """Simulates a request authorised just before its admin was demoted."""
    from app.auth import service
    from app.auth.service import Principal
    from app.core.db import get_sessionmaker
    from app.core.errors import AppError

    a = await make_user("a@x.com", role="admin")
    await make_user("b@x.com", role="admin")
    target = await make_user("t@x.com")
    await db.execute("UPDATE users SET role = 'user' WHERE id = $1", a)  # demoted after auth

    async with get_sessionmaker()() as session:
        with pytest.raises(AppError) as exc:
            await service.update_user(session, Principal(a, "admin", "sid"), target, "viewer", None)
    assert exc.value.status == 403
    assert await db.fetchval("SELECT role FROM users WHERE id = $1", target) == "user"


async def test_user_changes_are_audited_with_request_id(client, make_user, login, db):
    await make_user("admin@x.com", role="admin")
    uid = await make_user("a@x.com")
    admin = await login("admin@x.com")
    await client.patch(
        f"/api/v1/admin/users/{uid}",
        json={"role": "viewer"},
        headers={**admin, "X-Request-ID": "audit-1"},
    )
    row = await db.fetchrow("SELECT action, target, request_id FROM audit_logs")
    assert dict(row) == {"action": "user.update", "target": f"user:{uid}", "request_id": "audit-1"}


# ------------------------------------------------------------ pagination
async def test_admin_user_list_pages_without_gaps_or_duplicates(client, make_user, login):
    await make_user("admin@x.com", role="admin")
    for i in range(5):
        await make_user(f"u{i}@x.com")
    admin = await login("admin@x.com")

    seen, cursor = [], None
    while True:
        params = {"limit": 2, "role": "user"} | ({"cursor": cursor} if cursor else {})
        page = (await client.get("/api/v1/admin/users", params=params, headers=admin)).json()
        seen += [u["email"] for u in page["items"]]
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
        # Rows inserted mid-pagination must not shift later pages.
        await make_user(f"late{len(seen)}@x.com")
    assert seen[:5] == [f"u{i}@x.com" for i in range(5)]
    assert len(seen) == len(set(seen))


async def test_cursor_reused_with_other_filters_is_rejected(client, make_user, login):
    await make_user("admin@x.com", role="admin")
    for i in range(3):
        await make_user(f"u{i}@x.com")
    admin = await login("admin@x.com")
    page = (
        await client.get("/api/v1/admin/users", params={"limit": 1, "role": "user"}, headers=admin)
    ).json()
    r = await client.get(
        "/api/v1/admin/users",
        params={"limit": 1, "role": "viewer", "cursor": page["next_cursor"]},
        headers=admin,
    )
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_CURSOR"
