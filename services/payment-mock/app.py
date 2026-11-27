"""Mock payment provider (separate service).

Phase 1: health endpoint only. Phase 4 adds payment creation and signed
callbacks with configurable success rate, delay, duplicates and reordering.
"""

import json
import logging
import os
import socket
import sys
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request

INSTANCE = os.getenv("INSTANCE_ID", socket.gethostname())


class _Json(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "service": "payment-mock",
            "instance": INSTANCE,
            "request_id": getattr(record, "request_id", None),
            "message": record.getMessage(),
        }, ensure_ascii=False)


_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(_Json())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("payment-mock")

app = FastAPI(title="Mock Payment Provider", version="0.1.0")


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    log.info("%s %s %s", request.method, request.url.path, response.status_code,
             extra={"request_id": rid})
    return response


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok", "instance": INSTANCE}
