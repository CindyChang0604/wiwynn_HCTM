"""Systematic authorization check for every route (DQ-5.3).

Instead of hand-testing endpoints one by one:

1. ``test_every_route_is_in_the_matrix`` enumerates the app's real routes and
   fails if any route is missing from ``MATRIX`` - a new endpoint cannot ship
   without an explicit access rule.
2. ``test_every_protected_route_depends_on_authentication`` walks each route's
   dependency tree and fails if a non-public route never reaches
   ``get_current_user`` - catches a forgotten ``Depends``.
3. ``test_access`` sends a real request for every (route, identity) pair and
   asserts allowed identities get through and every other identity gets
   401 (anonymous) or 403/404 (authenticated but not allowed).

Later phases add their routes to ``MATRIX``; identities that own a resource
("owner") versus users who do not ("other") cover ownership rules.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.routing import APIRoute

from app.auth.deps import get_current_user
from app.main import create_app

IDENTITIES = ("anon", "admin", "owner", "other", "viewer")
ALL = frozenset(IDENTITIES)
AUTHED = ALL - {"anon"}
ADMIN = frozenset({"admin"})
CREATORS = frozenset({"admin", "owner", "other"})  # roles admin + user
OWNER_OR_ADMIN = frozenset({"admin", "owner"})

EVENT_BODY = {
    "title": "t", "category": "concert", "venue": "v",
    "sale_start_at": "2027-01-01T00:00:00Z", "sale_end_at": "2027-01-02T00:00:00Z",
    "zones": [{"zone_code": "A", "price": 100}],
}  # fmt: skip

# Routes anyone may call without a token; excluded from the dependency check.
PUBLIC = {
    ("GET", "/healthz"),
    ("GET", "/readyz"),
    ("GET", "/api/v1/openapi.json"),
    ("GET", "/api/v1/docs"),
    ("GET", "/api/v1/redoc"),
    ("GET", "/docs/oauth2-redirect"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/login"),
    # No user token: authenticated by HMAC signature (tests/test_payments.py).
    ("POST", "/api/v1/payments/callback"),
}


@dataclass
class Rule:
    allowed: frozenset[str]
    # Builds the request from the shared context: returns (path, kwargs).
    build: Callable[[dict[str, Any]], tuple[str, dict[str, Any]]] = field(
        default=lambda ctx: (ctx["_path"], {})
    )


MATRIX: dict[tuple[str, str], Rule] = {
    ("POST", "/api/v1/auth/register"): Rule(
        ALL,
        lambda ctx: (
            "/api/v1/auth/register",
            {"json": {"email": f"{uuid.uuid4().hex[:8]}@x.com", "password": "password123"}},
        ),
    ),
    ("POST", "/api/v1/auth/login"): Rule(
        ALL,
        lambda ctx: (
            "/api/v1/auth/login",
            {"json": {"email": "spare@x.com", "password": "password123"}},
        ),
    ),
    ("POST", "/api/v1/auth/logout"): Rule(AUTHED),
    ("GET", "/api/v1/auth/me"): Rule(AUTHED),
    ("GET", "/api/v1/admin/users"): Rule(ADMIN),
    ("GET", "/api/v1/admin/metrics"): Rule(ADMIN),
    ("GET", "/api/v1/admin/alerts"): Rule(ADMIN),
    ("GET", "/api/v1/admin/logs"): Rule(ADMIN),
    ("POST", "/api/v1/admin/alerts/{alert_id}/ack"): Rule(
        ADMIN, lambda ctx: ("/api/v1/admin/alerts/999999/ack", {})
    ),
    ("PATCH", "/api/v1/admin/users/{user_id}"): Rule(
        ADMIN,
        lambda ctx: (f"/api/v1/admin/users/{ctx['spare_id']}", {"json": {"role": "viewer"}}),
    ),
    # ---- events: "owner" created both events; "draft" is invisible to others
    ("GET", "/api/v1/events"): Rule(AUTHED, lambda ctx: ("/api/v1/events", {})),
    ("POST", "/api/v1/events"): Rule(
        CREATORS, lambda ctx: ("/api/v1/events", {"json": EVENT_BODY})
    ),
    ("GET", "/api/v1/events/{event_id}"): Rule(
        AUTHED, lambda ctx: (f"/api/v1/events/{ctx['published']}", {})
    ),
    ("POST", "/api/v1/events/{event_id}/images"): Rule(
        OWNER_OR_ADMIN,
        lambda ctx: (
            f"/api/v1/events/{ctx['draft']}/images",
            {"files": {"file": ("tiny.png", b"\\x89PNG\\r\\n\\x1a\\n")}},
        ),
    ),
    ("GET", "/api/v1/events/{event_id}/images/{image_id}"): Rule(
        AUTHED,
        lambda ctx: (f"/api/v1/events/{ctx['published']}/images/999999", {}),
    ),
    ("GET", "/api/v1/events/{event_id}/cover"): Rule(
        AUTHED, lambda ctx: (f"/api/v1/events/{ctx['published']}/cover", {})
    ),
    ("PATCH", "/api/v1/events/{event_id}"): Rule(
        OWNER_OR_ADMIN,
        lambda ctx: (
            f"/api/v1/events/{ctx['published']}",
            {"json": {"title": "x"}, "headers": {"If-Match": '"2"'}},
        ),
    ),
    ("DELETE", "/api/v1/events/{event_id}"): Rule(
        OWNER_OR_ADMIN,
        lambda ctx: (f"/api/v1/events/{ctx['draft']}", {"headers": {"If-Match": '"1"'}}),
    ),
    ("POST", "/api/v1/events/{event_id}/publish"): Rule(
        OWNER_OR_ADMIN, lambda ctx: (f"/api/v1/events/{ctx['draft']}/publish", {})
    ),
    ("GET", "/api/v1/events/{event_id}/seats"): Rule(
        AUTHED, lambda ctx: (f"/api/v1/events/{ctx['published']}/seats", {})
    ),
    ("GET", "/api/v1/events/{event_id}/reports/sales.xlsx"): Rule(
        frozenset({"admin", "viewer", "owner"}),
        lambda ctx: (f"/api/v1/events/{ctx['published']}/reports/sales.xlsx", {}),
    ),
    ("GET", "/api/v1/events/{event_id}/seat-changes"): Rule(
        AUTHED,
        lambda ctx: (
            f"/api/v1/events/{ctx['published']}/seat-changes",
            {"params": {"since_seq": 0}},
        ),
    ),
    # ---- seat imports: readable only by the event owner or an admin
    ("POST", "/api/v1/events/{event_id}/seat-imports"): Rule(
        OWNER_OR_ADMIN,
        lambda ctx: (
            f"/api/v1/events/{ctx['draft']}/seat-imports",
            {"files": {"file": ("s.csv", b"zone_code,row_label,seat_number\nA,9,9\n")}},
        ),
    ),
    ("GET", "/api/v1/seat-imports/{job_id}"): Rule(
        OWNER_OR_ADMIN, lambda ctx: (f"/api/v1/seat-imports/{ctx['job']}", {})
    ),
    ("GET", "/api/v1/seat-imports/{job_id}/errors"): Rule(
        OWNER_OR_ADMIN, lambda ctx: (f"/api/v1/seat-imports/{ctx['job']}/errors", {})
    ),
    ("GET", "/api/v1/seat-imports/{job_id}/errors.csv"): Rule(
        OWNER_OR_ADMIN, lambda ctx: (f"/api/v1/seat-imports/{ctx['job']}/errors.csv", {})
    ),
    # ---- orders: "owner" is the buyer of ctx['order']
    ("POST", "/api/v1/events/{event_id}/orders"): Rule(
        CREATORS,
        lambda ctx: (
            f"/api/v1/events/{ctx['published']}/orders",
            {
                "json": {"zone_code": "A", "quantity": 1},
                "headers": {"Idempotency-Key": f"k-{uuid.uuid4()}"},
            },
        ),
    ),
    ("GET", "/api/v1/orders"): Rule(CREATORS, lambda ctx: ("/api/v1/orders", {})),
    ("GET", "/api/v1/orders/{order_id}"): Rule(
        OWNER_OR_ADMIN, lambda ctx: (f"/api/v1/orders/{ctx['order']}", {})
    ),
    ("POST", "/api/v1/orders/{order_id}/cancel"): Rule(
        OWNER_OR_ADMIN, lambda ctx: (f"/api/v1/orders/{ctx['order']}/cancel", {})
    ),
    # Only the buyer pays (an admin may cancel, but not pay for someone).
    ("POST", "/api/v1/orders/{order_id}/payments"): Rule(
        frozenset({"owner"}), lambda ctx: (f"/api/v1/orders/{ctx['order']}/payments", {})
    ),
}


def _routes() -> list[tuple[str, str, APIRoute]]:
    out = []
    for route in create_app().routes:
        methods = getattr(route, "methods", None) or set()
        for m in sorted(methods - {"HEAD", "OPTIONS"}):
            out.append((m, route.path, route))
    return out


def test_every_route_is_in_the_matrix():
    missing = [(m, p) for m, p, _ in _routes() if (m, p) not in MATRIX and (m, p) not in PUBLIC]
    assert not missing, f"Add an access rule to MATRIX for: {missing}"


def _depends_on(dependant, target) -> bool:
    return any(d.call is target or _depends_on(d, target) for d in dependant.dependencies)


def test_every_protected_route_depends_on_authentication():
    unprotected = [
        (m, p)
        for m, p, r in _routes()
        if isinstance(r, APIRoute)
        and (m, p) not in PUBLIC
        and not _depends_on(r.dependant, get_current_user)
    ]
    assert not unprotected, f"Protected routes without get_current_user: {unprotected}"


async def _event(db, owner_id: int, status: str) -> int:
    eid = await db.fetchval(
        """INSERT INTO events (owner_id, title, category, venue, sale_start_at, sale_end_at,
                               status, version)
           VALUES ($1, 't', 'c', 'v', now(), now() + interval '1 day', $2, $3) RETURNING id""",
        owner_id, status, 2 if status == "published" else 1,
    )  # fmt: skip
    zid = await db.fetchval(
        "INSERT INTO zones (event_id, zone_code, price) VALUES ($1, 'A', 100) RETURNING id", eid
    )
    await db.execute(
        "INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number) VALUES ($1, $2, 'A', '1', 1)",
        eid, zid,
    )  # fmt: skip
    return eid


@pytest.fixture
async def ctx(db, make_user, login, monkeypatch):
    from app.payments import provider

    async def no_network(*args):
        return "http://pay"

    monkeypatch.setattr(provider, "create_payment", no_network)
    await make_user("admin@x.com", role="admin")
    owner_id = await make_user("owner@x.com")
    await make_user("other@x.com")
    await make_user("viewer@x.com", role="viewer")
    spare_id = await make_user("spare@x.com")
    headers = {"anon": {}}
    for ident in ("admin", "owner", "other", "viewer"):
        headers[ident] = await login(f"{ident}@x.com")
    draft = await _event(db, owner_id, "draft")
    published = await _event(db, owner_id, "published")
    order = await db.fetchval(
        """INSERT INTO orders (user_id, event_id, status, quantity, subtotal, service_fee,
                               total, hold_expires_at)
           VALUES ($1, $2, 'pending_payment', 1, 100, 5, 105, now() + interval '10 min')
           RETURNING id""",
        owner_id, published,
    )  # fmt: skip
    job = await db.fetchval(
        """INSERT INTO import_jobs (event_id, created_by, file_sha256, file_format, status)
           VALUES ($1, $2, 'sha', 'csv', 'failed') RETURNING id""",
        draft, owner_id,
    )  # fmt: skip
    return {"headers": headers, "spare_id": spare_id, "draft": draft, "published": published,
            "job": job, "order": order}  # fmt: skip


@pytest.mark.parametrize("identity", IDENTITIES)
@pytest.mark.parametrize("method,path", sorted(MATRIX))
async def test_access(client, ctx, method, path, identity):
    rule = MATRIX[(method, path)]
    req_path, kwargs = rule.build({**ctx, "_path": path})
    headers = {**ctx["headers"][identity], **kwargs.pop("headers", {})}
    r = await client.request(method, req_path, headers=headers, **kwargs)

    if identity in rule.allowed:
        assert r.status_code not in (
            401,
            403,
        ), f"{identity} should be allowed: {r.status_code} {r.text}"
    elif identity == "anon":
        assert r.status_code == 401, r.text
    else:
        assert r.status_code in (403, 404), f"{identity} should be denied: {r.status_code} {r.text}"
