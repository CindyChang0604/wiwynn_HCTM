"""Mock payment provider (separate service, F3-06).

POST /payments starts a payment and returns immediately. After
PAYMENT_MOCK_CALLBACK_DELAY_MS (+ up to PAYMENT_MOCK_CALLBACK_JITTER_MS of random
jitter, so callbacks can arrive out of order) it decides the result (forced by ``outcome``,
otherwise random with PAYMENT_MOCK_SUCCESS_RATE) and POSTs it to the
merchant's ``callback_url``, signed with HMAC-SHA256:

    X-Payment-Signature: sha256=<hex HMAC-SHA256(PAYMENT_CALLBACK_SECRET, raw body)>

Like a real provider it retries a failed callback (with backoff), and with
probability PAYMENT_MOCK_DUPLICATE_CALLBACK_RATE sends the same callback
twice, so the merchant's idempotency is exercised. GET /payments/{id} answers
status queries, which the merchant's reconciliation job uses when a callback
never arrives. The originating
X-Request-ID is forwarded on the callback, so one request id traces the
whole purchase across services.
"""

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import random
import socket
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

INSTANCE = os.getenv("INSTANCE_ID", socket.gethostname())
SECRET = os.getenv("PAYMENT_CALLBACK_SECRET", "change-me-too").encode()
SUCCESS_RATE = float(os.getenv("PAYMENT_MOCK_SUCCESS_RATE", "0.9"))
DELAY_MS = int(os.getenv("PAYMENT_MOCK_CALLBACK_DELAY_MS", "500"))
# Random extra delay per callback, so callbacks of different payments (e.g. a
# failed first attempt and a successful retry) can arrive out of order.
JITTER_MS = int(os.getenv("PAYMENT_MOCK_CALLBACK_JITTER_MS", "300"))
DUPLICATE_RATE = float(os.getenv("PAYMENT_MOCK_DUPLICATE_CALLBACK_RATE", "0.1"))
CALLBACK_ATTEMPTS = 5


class _Json(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "service": "payment-mock",
            "instance": INSTANCE,
            "request_id": getattr(record, "request_id", None),
            "message": record.getMessage(),
        }, ensure_ascii=False)  # fmt: skip


class _DatabaseLog(logging.Handler):
    """Queue log lines for the platform's ``access_logs`` table, so an admin's
    request_id lookup also shows what the provider did (F6-02). Written in
    batches with COPY every 0.5 s; bounded (new lines are dropped and counted
    when 10,000 are waiting); without DATABASE_URL the mock only logs to stdout."""

    MAX_QUEUE = 10_000

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.queue: deque[tuple] = deque()
        self.dropped = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.name != "payment-mock":
            return
        if len(self.queue) >= self.MAX_QUEUE:
            self.dropped += 1
            return
        f = getattr(record, "fields", {})
        self.queue.append((
            datetime.fromtimestamp(record.created, tz=UTC), getattr(record, "request_id", None),
            "payment-mock", INSTANCE, record.levelname, f.get("method"), f.get("path"),
            f.get("status"), f.get("duration_ms"), record.getMessage(),
            json.dumps({"logger": record.name}),
        ))  # fmt: skip

    async def flush_forever(self, dsn: str) -> None:
        import asyncpg

        conn = None
        while True:
            await asyncio.sleep(0.5)
            if not self.queue:
                continue
            batch = list(self.queue)
            try:
                if conn is None or conn.is_closed():
                    conn = await asyncpg.connect(dsn)
                await conn.copy_records_to_table("access_logs", records=batch, columns=LOG_COLUMNS)
            except Exception as exc:  # database not reachable: keep the lines, retry
                print(f"payment-mock: log write failed ({exc}); will retry", file=sys.stderr)
                conn = None
                continue
            for _ in batch:
                self.queue.popleft()


LOG_COLUMNS = ["ts", "request_id", "service", "instance_id", "level", "method", "path", "status",
               "duration_ms", "message", "extra"]  # fmt: skip
DATABASE_URL = os.getenv("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")

_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(_Json())
_db_log = _DatabaseLog()
logging.basicConfig(level=logging.INFO, handlers=[_handler, _db_log], force=True)
log = logging.getLogger("payment-mock")


@asynccontextmanager
async def lifespan(_: FastAPI):
    flusher = asyncio.create_task(_db_log.flush_forever(DATABASE_URL)) if DATABASE_URL else None
    yield
    if flusher is not None:
        flusher.cancel()


app = FastAPI(title="Mock Payment Provider", version="0.3.0", lifespan=lifespan)
payments: dict[str, dict] = {}  # in memory: this is a mock
payment_created_at: dict[str, float] = {}
MAX_PAYMENTS = 20_000
PAYMENT_RETENTION_SECONDS = 3600
_tasks: set[asyncio.Task] = set()


class PaymentIn(BaseModel):
    payment_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    order_id: int = Field(ge=1)
    amount: int = Field(ge=0, le=1_000_000_000)
    callback_url: str = Field(min_length=1, max_length=2048)
    outcome: str | None = Field(None, pattern=r"^(success|failure)$")


def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    incoming = request.headers.get("x-request-id", "").strip()
    safe_id = incoming and len(incoming) <= 64 and all(32 <= ord(ch) <= 126 for ch in incoming)
    rid = incoming if safe_id else uuid.uuid4().hex[:16]
    request.state.request_id = rid
    start = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    if request.url.path != "/healthz":
        ms = round((time.perf_counter() - start) * 1000, 2)
        log.info("%s %s %s", request.method, request.url.path, response.status_code,
                 extra={"request_id": rid, "fields": {
                     "method": request.method, "path": request.url.path,
                     "status": response.status_code, "duration_ms": ms}})  # fmt: skip
    return response


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok", "instance": INSTANCE}


@app.post("/payments", status_code=202)
async def create_payment(body: PaymentIn, request: Request) -> dict:
    rid = request.state.request_id
    if body.payment_id in payments:  # idempotent on the merchant's id
        return payments[body.payment_id]
    now = time.monotonic()
    expired = [
        payment_id for payment_id, created_at in payment_created_at.items()
        if now - created_at > PAYMENT_RETENTION_SECONDS
        and payments[payment_id]["status"] != "pending"
    ]
    for payment_id in expired:
        payments.pop(payment_id, None)
        payment_created_at.pop(payment_id, None)
    if len(payments) >= MAX_PAYMENTS:
        return JSONResponse({"detail": "payment provider is at capacity"}, status_code=503)
    p = {"payment_id": body.payment_id, "order_id": body.order_id, "amount": body.amount,
         "status": "pending"}  # fmt: skip
    payments[body.payment_id] = p
    payment_created_at[body.payment_id] = now
    task = asyncio.create_task(_settle(body, rid))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return p


async def _settle(body: PaymentIn, rid: str) -> None:
    await asyncio.sleep((DELAY_MS + random.uniform(0, JITTER_MS)) / 1000)
    if body.outcome == "success":
        ok = True
    elif body.outcome == "failure":
        ok = False
    else:
        ok = random.random() < SUCCESS_RATE
    status = "succeeded" if ok else "failed"
    payments[body.payment_id]["status"] = status
    raw = json.dumps({"payment_id": body.payment_id, "order_id": body.order_id,
                      "status": status, "amount": body.amount}).encode()  # fmt: skip
    sends = 2 if random.random() < DUPLICATE_RATE else 1
    for i in range(sends):
        if i > 0:  # the duplicate arrives later still, possibly after newer events
            await asyncio.sleep(random.uniform(0, JITTER_MS) / 1000)
        await _deliver(body.callback_url, raw, rid, duplicate=i > 0)


async def _deliver(url: str, raw: bytes, rid: str, duplicate: bool) -> None:
    headers = {"Content-Type": "application/json", "X-Payment-Signature": sign(raw),
               "X-Request-ID": rid}  # fmt: skip
    async with httpx.AsyncClient(timeout=5.0) as client:
        for attempt in range(1, CALLBACK_ATTEMPTS + 1):
            try:
                r = await client.post(url, content=raw, headers=headers)
                if r.status_code < 500:
                    log.info("callback delivered (%s%s): %s", r.status_code,
                             ", duplicate" if duplicate else "", r.text[:200],
                             extra={"request_id": rid})  # fmt: skip
                    return
            except httpx.HTTPError as exc:
                log.warning("callback attempt %s failed: %s", attempt, exc,
                            extra={"request_id": rid})  # fmt: skip
            await asyncio.sleep(0.5 * 2 ** (attempt - 1))
    log.error("callback gave up after %s attempts", CALLBACK_ATTEMPTS, extra={"request_id": rid})


@app.get("/payments/{payment_id}")
async def get_payment(payment_id: str):
    """Status query, as real providers offer for reconciliation: the merchant
    asks when a callback never arrived."""
    p = payments.get(payment_id)
    if p is None:
        return JSONResponse({"detail": "unknown payment"}, status_code=404)
    return p


@app.get("/pay/{payment_id}", response_class=HTMLResponse)
async def pay_page(payment_id: str) -> str:
    p = payments.get(payment_id)
    status = p["status"] if p else "unknown"
    pid = html.escape(payment_id)  # reflected from the URL: escape it
    return (
        "<!doctype html><meta charset=utf-8><title>Mock payment</title>"
        f"<h1>模擬金流</h1><p>付款編號 {pid}</p><p>狀態：<b>{html.escape(status)}</b></p>"
    )
