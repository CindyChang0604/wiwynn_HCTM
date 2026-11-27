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
    ("PATCH", "/api/v1/admin/users/{user_id}"): Rule(
        ADMIN,
        lambda ctx: (f"/api/v1/admin/users/{ctx['spare_id']}", {"json": {"role": "viewer"}}),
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


@pytest.fixture
async def ctx(make_user, login):
    await make_user("admin@x.com", role="admin")
    await make_user("owner@x.com")
    await make_user("other@x.com")
    await make_user("viewer@x.com", role="viewer")
    spare_id = await make_user("spare@x.com")
    headers = {"anon": {}}
    for ident in ("admin", "owner", "other", "viewer"):
        headers[ident] = await login(f"{ident}@x.com")
    return {"headers": headers, "spare_id": spare_id}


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
