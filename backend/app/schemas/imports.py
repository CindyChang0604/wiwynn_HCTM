from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ImportMode = Literal["all_or_nothing", "skip_invalid"]
ImportStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]


class ImportJobOut(BaseModel):
    id: int
    event_id: int
    status: ImportStatus
    mode: ImportMode
    file_name: str
    file_format: Literal["csv", "json"]
    total_rows: int | None = Field(description="Known (or estimated) row count; null until parsed.")
    processed_rows: int
    inserted_rows: int
    error_rows: int
    progress: float = Field(description="0.0 to 1.0")
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ImportErrorOut(BaseModel):
    row_number: int = Field(description="Line number in the CSV, or 1-based position in JSON.")
    reason: str
    raw: str | None
