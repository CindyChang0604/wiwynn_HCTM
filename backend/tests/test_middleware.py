"""Request id propagation and the uniform Problem Details error format."""

import re

import httpx
import pytest

from app.core.middleware import request_hooks


async def test_generates_request_id_when_missing(client):
    r = await client.get("/healthz")
    assert re.fullmatch(r"[0-9a-f]{16}", r.headers["x-request-id"])


async def test_propagates_incoming_request_id(client):
    r = await client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"


async def test_rejects_oversized_incoming_request_id(client):
    r = await client.get("/healthz", headers={"X-Request-ID": "x" * 200})
    assert r.headers["x-request-id"] != "x" * 200


async def test_404_uses_problem_details_with_request_id(client):
    r = await client.get("/api/v1/nope", headers={"X-Request-ID": "trace-404"})
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["code"] == "NOT_FOUND"
    assert body["status"] == 404
    assert body["request_id"] == "trace-404"


async def test_unhandled_error_returns_500_problem_with_request_id(app):
    async def boom():
        raise RuntimeError("kaboom")

    app.add_api_route("/boom", boom)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/boom", headers={"X-Request-ID": "trace-500"})
    assert r.status_code == 500
    body = r.json()
    assert body["code"] == "INTERNAL_ERROR"
    assert body["request_id"] == "trace-500"
    assert "kaboom" not in r.text  # internals never leak to clients


@pytest.fixture
def recorded():
    calls: list[tuple] = []
    hook = lambda *args: calls.append(args)  # noqa: E731
    request_hooks.append(hook)
    yield calls
    request_hooks.remove(hook)


async def test_request_hook_receives_route_template_status_and_duration(client, recorded):
    await client.get("/healthz")
    method, route, status, duration = recorded[-1]
    assert (method, route, status) == ("GET", "/healthz", 200)
    assert duration >= 0
