"""Schemas for two-step check-first campaign daily results CSV imports (AD-4)."""

from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_FILE_ROWS = 10_000
MAX_BATCH_ROWS = 500
MAX_ROW_COLUMNS = 200
MAX_CELL_LENGTH = 5_000

PlatformHint = Literal["auto", "google_ads", "meta"]
ImportStatus = Literal["checking", "imported", "failed"]
RowAction = Literal["create", "update", "skip", "error"]
RowOutcome = Literal["created", "updated", "skipped"]


class DailyColumnFormat(BaseModel):
    key: str
    label: str
    aliases: list[str]
    required: Literal["yes", "when_multi_campaign", "no"]
    description: str
    example: Optional[str] = None


class DailyImportFormat(BaseModel):
    columns: list[DailyColumnFormat]
    date_formats: list[str]
    platform_hints: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class DailyImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_id: Optional[uuid.UUID] = Field(
        None, description="Target campaign when importing a single-campaign export; optional for multi-campaign CSVs."
    )
    file_name: str = Field(..., min_length=1, max_length=255)
    platform_hint: PlatformHint = "auto"
    total_rows: int = Field(..., ge=1, le=MAX_FILE_ROWS)
    overwrite_existing: bool = Field(True, description="Update existing results for dates already recorded.")


class DailyImportCsvCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_id: Optional[uuid.UUID] = None
    file_name: str = Field(..., min_length=1, max_length=255)
    platform_hint: PlatformHint = "auto"
    overwrite_existing: bool = True
    csv_text: str = Field(..., min_length=1, max_length=4_000_000)


class DailyImportRowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_no: int = Field(..., ge=2, le=1_048_576)
    values: dict[str, Optional[str]]

    @field_validator("values")
    @classmethod
    def _bounded(cls, values: dict[str, Optional[str]]) -> dict[str, Optional[str]]:
        if len(values) > MAX_ROW_COLUMNS:
            raise ValueError(f"at most {MAX_ROW_COLUMNS} columns")
        return {
            key[:100]: (value[:MAX_CELL_LENGTH] if value is not None else None)
            for key, value in values.items()
        }


class DailyImportRowsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[DailyImportRowInput] = Field(..., min_length=1, max_length=MAX_BATCH_ROWS)


class DailyImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = False


class DailyRowProblem(BaseModel):
    column: Optional[str] = None
    message: str


class DailyImportRowResponse(BaseModel):
    row_no: int
    campaign_id: Optional[uuid.UUID] = None
    campaign_name: Optional[str] = None
    metric_date: Optional[date] = None
    spend: Optional[float] = None
    impressions: Optional[int] = None
    clicks: Optional[int] = None
    leads_reported: Optional[int] = None
    conversions: Optional[int] = None
    action: RowAction
    errors: list[DailyRowProblem] = Field(default_factory=list)
    warnings: list[DailyRowProblem] = Field(default_factory=list)
    outcome: Optional[RowOutcome] = None
    daily_id: Optional[uuid.UUID] = None


class DailyImportResponse(BaseModel):
    id: uuid.UUID
    campaign_id: Optional[uuid.UUID] = None
    file_name: str
    platform_hint: PlatformHint
    status: ImportStatus
    total_rows: int
    overwrite_existing: bool
    checked_rows: int
    to_create: int
    to_update: int
    to_skip: int
    error_rows: int
    created: int
    updated: int
    skipped: int
    failure: Optional[str] = None
    started_by: uuid.UUID
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int


class DailyImportCheckResult(BaseModel):
    campaign_import: DailyImportResponse
    rows: list[DailyImportRowResponse]


class DailyImportRowsPage(BaseModel):
    data: list[DailyImportRowResponse]
    next_after_row: Optional[int] = None
