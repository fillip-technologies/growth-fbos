from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

WorkerImportKind = Literal["people", "leave_balances", "salary_structures", "bank_details", "attendance"]


class StartedByRef(BaseModel):
    id: uuid.UUID
    name: str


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


class WorkerImportFormat(BaseModel):
    kind: WorkerImportKind
    columns: list[ColumnFormat]
    date_formats: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class WorkerImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: WorkerImportKind = "people"
    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1, le=10_000)
    update_existing: bool = Field(
        default=False,
        description="Update records imported before instead of skipping them.",
    )


class WorkerImportRowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_no: int = Field(..., ge=1, le=10_001)
    values: dict[str, Optional[str]]


class WorkerImportRowsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[WorkerImportRowInput] = Field(..., min_length=1, max_length=500)


class WorkerImportRowResponse(BaseModel):
    row_no: int
    external_ref: Optional[str] = None
    worker_code: Optional[str] = None
    display_name: Optional[str] = None
    summary: Optional[str] = None
    action: Literal["create", "update", "skip", "error"]
    errors: list[RowProblem]
    warnings: list[RowProblem]
    outcome: Optional[Literal["created", "updated", "skipped"]] = None
    worker_id: Optional[uuid.UUID] = None


class WorkerImportResponse(BaseModel):
    id: uuid.UUID
    kind: WorkerImportKind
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
    started_by: StartedByRef
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int
    options: Optional[dict] = None


class WorkerImportCheckResponse(BaseModel):
    worker_import: WorkerImportResponse
    rows: list[WorkerImportRowResponse]


class WorkerImportRowsPage(BaseModel):
    data: list[WorkerImportRowResponse]
    next_after_row: Optional[int] = None


class WorkerImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = Field(
        default=False,
        description="Import the valid rows and leave out rows with errors.",
    )
    code_map: dict[str, uuid.UUID] = Field(
        default_factory=dict,
        description="Optional mapping of machine attendance codes to employee ids (for attendance imports).",
    )
