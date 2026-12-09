from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.org_unit import HeadUserRef


class ColumnFormat(BaseModel):
    key: str
    label: str
    required: str
    allowed: Optional[list[str]] = None
    example: Optional[str] = None
    description: str


class RowProblem(BaseModel):
    column: Optional[str] = None
    message: str


class OrgUnitImportFormat(BaseModel):
    columns: list[ColumnFormat]
    date_formats: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class OrgUnitImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1, le=10_000)
    update_existing: bool = Field(
        default=False,
        description="Update name and head of units matching an existing code instead of skipping them.",
    )


class OrgUnitImportRowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_no: int = Field(..., ge=1, le=10_001)
    values: dict[str, Optional[str]]


class OrgUnitImportRowsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[OrgUnitImportRowInput] = Field(..., min_length=1, max_length=500)


class OrgUnitImportRowResponse(BaseModel):
    row_no: int
    code: Optional[str] = None
    name: Optional[str] = None
    unit_type: Optional[str] = None
    parent_code: Optional[str] = None
    action: Literal["create", "update", "skip", "error"]
    errors: list[RowProblem]
    warnings: list[RowProblem]
    outcome: Optional[Literal["created", "updated", "skipped"]] = None
    org_unit_id: Optional[uuid.UUID] = None


class OrgUnitImportResponse(BaseModel):
    id: uuid.UUID
    file_name: str
    status: Literal["checking", "imported", "failed"]
    total_rows: int
    update_existing: bool
    checked_rows: int
    to_create: int
    to_update: int
    to_skip: int
    error_rows: int
    created: int
    updated: int
    skipped: int
    failure: Optional[str] = None
    started_by: HeadUserRef
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int


class OrgUnitImportCheckResponse(BaseModel):
    org_unit_import: OrgUnitImportResponse
    rows: list[OrgUnitImportRowResponse]


class OrgUnitImportRowsPage(BaseModel):
    data: list[OrgUnitImportRowResponse]
    next_after_row: Optional[int] = None


class OrgUnitImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = Field(
        default=False,
        description="Import the valid rows and leave out the rows that have errors.",
    )
