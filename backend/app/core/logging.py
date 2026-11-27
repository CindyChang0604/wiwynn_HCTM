"""Structured JSON logging. Every line carries service, instance and request_id
so that an Admin can trace one request across services (F6-02)."""

import json
import logging
import sys
from datetime import UTC, datetime

from app.core.config import get_settings
from app.core.context import get_request_id


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service
        self.instance = get_settings().instance_id

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "instance": self.instance,
            "request_id": getattr(record, "request_id", None) or get_request_id(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if extra:
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(service: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(get_settings().log_level)
    # Access lines are produced by our own middleware instead.
    logging.getLogger("uvicorn.access").disabled = True
