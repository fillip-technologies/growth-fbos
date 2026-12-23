from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import UserRef

ProjectImportKind = Literal["projects", "milestones", "team"]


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


class ProjectImportFormat(BaseModel):
    kind: ProjectImportKind
    columns: list[ColumnFormat]
    date_formats: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class ProjectImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: ProjectImportKind = "projects"
    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1, le=10_000)
    update_existing: bool = Field(
        default=False,
        description="Update imported projects or milestones matching existing external_ref/code instead of skipping.",
    )


class ProjectImportRowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_no: int = Field(..., ge=1, le=10_001)
    values: dict[str, Optional[str]]


class ProjectImportRowsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[ProjectImportRowInput] = Field(..., min_length=1, max_length=500)


class ProjectImportRowResponse(BaseModel):
    row_no: int
    external_ref: Optional[str] = None
    code: Optional[str] = None
    name: Optional[str] = None
    action: Literal["create", "update", "skip", "error"]
    errors: list[RowProblem]
    warnings: list[RowProblem]
    outcome: Optional[Literal["created", "updated", "skipped"]] = None
    work_unit_id: Optional[uuid.UUID] = None
    milestone_id: Optional[uuid.UUID] = None
    # Team cost rows only (kind "team"). Never any pay: an amount in the file is not returned.
    project_code: Optional[str] = None
    project_name: Optional[str] = None
    employee_code: Optional[str] = None
    employee_name: Optional[str] = None
    starts_on: Optional[date] = None
    ends_on: Optional[date] = None
    share_pct: Optional[str] = None


class ProjectImportResponse(BaseModel):
    id: uuid.UUID
    kind: ProjectImportKind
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
    started_by: UserRef
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int


class ProjectImportCheckResponse(BaseModel):
    project_import: ProjectImportResponse
    rows: list[ProjectImportRowResponse]


class ProjectImportRowsPage(BaseModel):
    data: list[ProjectImportRowResponse]
    next_after_row: Optional[int] = None


class ProjectImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = Field(
        default=False,
        description="Import valid rows and skip rows that have errors.",
    )
