"""Uniform error responses in RFC 9457 Problem Details format.

Every 4xx/5xx body has: type, title, status, detail, code, request_id and an
optional ``errors`` list. Clients branch on ``code``, never on ``detail``.
See docs/API_CONVENTIONS.md §3.
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.context import get_request_id

log = logging.getLogger(__name__)

ERROR_TYPE_BASE = "https://hctm.example/errors/"
PROBLEM_JSON = "application/problem+json"

_DEFAULT_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    412: "VERSION_MISMATCH",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    428: "PRECONDITION_REQUIRED",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


class AppError(Exception):
    """Raise anywhere in the app to return a Problem Details response."""

    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        detail: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail or title)
        self.status = status
        self.code = code
        self.title = title
        self.detail = detail
        self.errors = errors
        self.headers = headers


def problem_body(
    status: int,
    code: str,
    title: str,
    detail: str | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": ERROR_TYPE_BASE + code.lower().replace("_", "-"),
        "title": title,
        "status": status,
        "detail": detail,
        "code": code,
        "request_id": get_request_id(),
    }
    if errors:
        body["errors"] = errors
    return body


def problem_response(
    status: int,
    code: str,
    title: str,
    detail: str | None = None,
    errors: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = problem_body(status, code, title, detail, errors)
    return JSONResponse(body, status_code=status, headers=headers, media_type=PROBLEM_JSON)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        from app.monitoring import runtime  # business counter, e.g. error:SEAT_UNAVAILABLE

        runtime.incr(f"error:{exc.code}")
        return problem_response(
            exc.status, exc.code, exc.title, exc.detail, exc.errors, exc.headers
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _DEFAULT_CODES.get(exc.status_code, "HTTP_ERROR")
        title = code.replace("_", " ").capitalize()
        detail = exc.detail if isinstance(exc.detail, str) else None
        return problem_response(exc.status_code, code, title, detail, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "field": ".".join(str(p) for p in err.get("loc", ()) if p != "body"),
                "reason": err.get("msg"),
            }
            for err in exc.errors()
        ]
        return problem_response(
            422,
            "VALIDATION_ERROR",
            "Validation error",
            "One or more fields are invalid.",
            errors,
        )

    @app.exception_handler(PoolTimeout)
    async def _pool_timeout(_: Request, exc: PoolTimeout) -> JSONResponse:
        # Every database connection stayed busy for DB_POOL_TIMEOUT_SECONDS:
        # the service is overloaded, not broken. 503 + Retry-After tells
        # clients (and load balancers) to back off and try again.
        from app.monitoring import runtime

        log.warning("database connection pool exhausted: %s", exc)
        runtime.incr("error:SERVICE_BUSY")  # charted apart from real 5xx faults
        return problem_response(
            503, "SERVICE_BUSY", "Service busy",
            "The service is under heavy load; please retry shortly.",
            headers={"Retry-After": "1"},
        )  # fmt: skip

    # Unhandled exceptions are turned into 500 Problem Details by
    # RequestContextMiddleware, so the body keeps the request_id.
