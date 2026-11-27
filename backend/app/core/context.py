"""Per-request context shared across the call stack (request id, current user)."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def get_request_id() -> str:
    return request_id_var.get()


@contextmanager
def use_request_id(rid: str | None) -> Iterator[str]:
    """Run background work under the request id of whoever caused it, so its
    log lines are found together with that request's (F6-02)."""
    token = request_id_var.set(rid or new_request_id())
    try:
        yield request_id_var.get()
    finally:
        request_id_var.reset(token)
