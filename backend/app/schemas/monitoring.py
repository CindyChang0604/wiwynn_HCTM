"""Monitoring API shapes (F4-01)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class MetricPoint(BaseModel):
    ts: datetime = Field(description="Start of the second (UTC).")
    requests: int
    rps: int
    errors_4xx: int
    errors_5xx: int
    error_rate: float = Field(description="(4xx + 5xx) / requests of this second, all replicas.")
    error_5xx_rate: float
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None = Field(description="From the merged histogram of all replicas.")
    ws_connections: int
    instances: int = Field(description="API replicas that delivered a row for this second.")
    counters: dict[str, float] = Field(description="Business counters summed over replicas.")
    partial: bool = Field(description="A live replica has not delivered this second yet.")


class MetricSummary(BaseModel):
    seconds: int = Field(description="Complete seconds summarised (up to 10).")
    requests: int = 0
    rps: float
    error_rate: float
    error_5xx_rate: float
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    ws_connections: int = 0
    counters: dict[str, float]


class InstanceStatus(BaseModel):
    instance_id: str
    service: str = Field(description="api or worker")
    last_ts: datetime
    silent_for_seconds: float
    reporting: bool
    clock_skew_seconds: float = Field(
        description="Positive: this process's clock is behind the database clock."
    )


class SystemMetrics(BaseModel):
    window_seconds: int
    complete_until: datetime | None
    points: list[MetricPoint]
    summary: MetricSummary
    instances: list[InstanceStatus]
    pending_refunds: int = Field(
        description="Payments that succeeded after their order expired: the buyer paid "
        "but holds no seat. There is no refund flow; each needs a person."
    )


class AlertOut(BaseModel):
    id: int
    rule: str
    severity: Literal["info", "warning", "critical"]
    message: str
    details: dict
    dedupe_key: str = Field(description="One open alert per key, e.g. instance_silent:<id>")
    fired_at: datetime
    last_seen_at: datetime = Field(description="Last evaluation that still saw the condition.")
    resolved_at: datetime | None
    acked_at: datetime | None
    acked_by: int | None
    occurrences: int


class LogEntry(BaseModel):
    id: int
    ts: datetime
    request_id: str | None
    service: str = Field(description="api, worker or payment-mock")
    instance_id: str
    level: str
    method: str | None
    path: str | None
    status: int | None
    duration_ms: float | None
    user_id: int | None
    message: str | None
    extra: dict = Field(description="logger name, exception text, other fields")
