from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

EventStatus = Literal["draft", "published"]
# Event categories: the code is stored, the name is shown. Keep in step with
# CATEGORIES in proxy/html/js/ui.js.
CATEGORIES: dict[str, str] = {
    "concert": "演唱會",
    "classical": "音樂會",
    "theatre": "戲劇",
    "sports": "體育",
    "exhibition": "展覽",
    "other": "其他",
}
Category = Literal["concert", "classical", "theatre", "sports", "exhibition", "other"]
assert set(Category.__args__) == set(CATEGORIES)  # type: ignore[attr-defined]
SortKey = Literal["sale_start_at", "-sale_start_at", "created_at", "-created_at", "title", "-title"]


class ZoneIn(BaseModel):
    zone_code: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field("", max_length=100)
    price: int = Field(ge=0, le=1_000_000, description="Ticket price in TWD (whole dollars).")


class ZoneOut(BaseModel):
    zone_code: str
    name: str
    price: int


class EventCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field("", max_length=50000)
    category: Category
    venue: str = Field(min_length=1, max_length=200)
    sale_start_at: datetime
    sale_end_at: datetime
    zones: list[ZoneIn] = Field(min_length=1, max_length=50)

    @field_validator("sale_start_at", "sale_end_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("must include a timezone, e.g. 2026-12-01T12:00:00Z")
        return v

    @model_validator(mode="after")
    def _check(self) -> "EventCreate":
        if self.sale_end_at <= self.sale_start_at:
            raise ValueError("sale_end_at must be later than sale_start_at")
        codes = [z.zone_code for z in self.zones]
        if len(codes) != len(set(codes)):
            raise ValueError("zone_code values must be unique")
        return self


class EventPatch(BaseModel):
    """Partial update. Zones are upserted by zone_code (never deleted) and only
    while the event is a draft; see DESIGN.md assumption A5."""

    title: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=50000)
    category: Category | None = None
    venue: str | None = Field(None, min_length=1, max_length=200)
    sale_start_at: datetime | None = None
    sale_end_at: datetime | None = None
    zones: list[ZoneIn] | None = Field(None, min_length=1, max_length=50)

    @field_validator("sale_start_at", "sale_end_at")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("must include a timezone, e.g. 2026-12-01T12:00:00Z")
        return v

    @model_validator(mode="after")
    def _check(self) -> "EventPatch":
        if self.zones:
            codes = [z.zone_code for z in self.zones]
            if len(codes) != len(set(codes)):
                raise ValueError("zone_code values must be unique")
        return self


class SeatStats(BaseModel):
    available: int
    held: int = Field(description="Held for an unpaid order (released if the hold expires).")
    sold: int


class EventOut(BaseModel):
    id: int
    owner_id: int
    title: str
    description: str
    cover_image_url: str | None = None
    category: str
    venue: str
    sale_start_at: datetime
    sale_end_at: datetime
    status: EventStatus
    version: int = Field(description="Send back in If-Match when updating or deleting.")
    published_at: datetime | None
    created_at: datetime
    updated_at: datetime
    seat_count: int
    seat_stats: SeatStats | None = Field(
        None, description="Seats by status; only when listing with `seat_stats=true`."
    )
    zones: list[ZoneOut]


class SeatOut(BaseModel):
    id: int
    zone_code: str
    row_label: str
    seat_number: int
    status: Literal["available", "held", "sold"]


class SeatChangeOut(BaseModel):
    type: Literal["seats"] = "seats"
    event_id: int
    seq: int
    status: Literal["available", "held", "sold"]
    seat_ids: list[int]
    reason: str
    changed_at_ms: int = Field(
        description="When the change was written (database clock, Unix epoch ms)."
    )


class SeatChangesOut(BaseModel):
    event_id: int
    since_seq: int
    last_seq: int = Field(description="The event's newest seq when this page was read.")
    changes: list[SeatChangeOut] = Field(description="Oldest first; same shape as live messages.")
    has_more: bool = Field(description="Ask again with since_seq = the last change's seq.")


class SeatMapOut(BaseModel):
    event_id: int
    seq: int = Field(
        description="Per-event sequence of the last seat change included in this snapshot."
    )
    zones: list[ZoneOut]
    seats: list[SeatOut]
