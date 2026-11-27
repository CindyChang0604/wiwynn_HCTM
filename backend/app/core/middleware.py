"""Request middleware: request id propagation, access logging, latency timing.

Pure ASGI (not BaseHTTPMiddleware) so it also wraps WebSocket connections and
adds negligible overhead under load.
"""

import logging
import time
from collections.abc import Callable

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.context import new_request_id, request_id_var
from app.core.errors import problem_response

log = logging.getLogger("access")

# Observers called once per finished HTTP request:
#   hook(method, route_path, status_code, duration_seconds)
# The metrics collector (Phase 6) registers itself here.
RequestHook = Callable[[str, str, int, float], None]
request_hooks: list[RequestHook] = []

_MAX_ID_LEN = 64


def _incoming_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            rid = value.decode("latin-1").strip()
            if rid and len(rid) <= _MAX_ID_LEN and rid.isprintable():
                return rid
    return None


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        rid = _incoming_request_id(scope) or new_request_id()
        token = request_id_var.set(rid)
        scope.setdefault("state", {})["request_id"] = rid

        if scope["type"] == "websocket":
            try:
                await self.app(scope, receive, send)
            finally:
                request_id_var.reset(token)
            return

        start = time.perf_counter()
        status_holder = {"status": 500, "started": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                status_holder["started"] = True
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            # Handled here (not by Starlette's outermost ServerErrorMiddleware)
            # so the 500 body still carries this request's request_id.
            log.exception("unhandled error")
            status_holder["status"] = 500
            if not status_holder["started"]:
                response = problem_response(500, "INTERNAL_ERROR", "Internal server error")
                await response(scope, receive, send_wrapper)
        finally:
            duration = time.perf_counter() - start
            route = scope.get("route")
            path = getattr(route, "path", None) or "<unmatched>"
            status = status_holder["status"]
            for hook in request_hooks:
                try:
                    hook(scope["method"], path, status, duration)
                except Exception:  # never let metrics break a request
                    log.exception("request hook failed")
            log.info(
                "%s %s %s %.1fms",
                scope["method"],
                scope["path"],
                status,
                duration * 1000,
                extra={
                    "extra_fields": {
                        "method": scope["method"],
                        "path": scope["path"],
                        "route": path,
                        "status": status,
                        "duration_ms": round(duration * 1000, 2),
                        "user_id": scope.get("state", {}).get("user_id"),
                    }
                },
            )
            request_id_var.reset(token)
