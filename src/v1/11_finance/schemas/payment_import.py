from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import UserRef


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


class PaymentImportFormat(BaseModel):
    columns: list[ColumnFormat]
    date_formats: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class PaymentImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1)
    project_import_id: Optional[uuid.UUID] = Field(
        default=None,
        description="The projects import (Delivery) of the same file. A project_code that is only in that file is accepted, "
        "and the import runs only after that projects import is imported. Left out, a project must exist already.",
    )


class PaymentImportRowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The line in the original file, so it may be up to 10,001 (a file of 10,000 rows) while a job still takes at most 2,000 rows.
    row_no: int = Field(..., ge=1, le=10_001)
    values: dict[str, Optional[str]]


class PaymentImportRowsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[PaymentImportRowInput] = Field(..., min_length=1, max_length=500)


class PaymentImportRowResponse(BaseModel):
    row_no: int
    reference: Optional[str] = None
    project_code: Optional[str] = None
    project_id: Optional[uuid.UUID] = None
    project_name: Optional[str] = None
    # When the project is only in the projects import of the same file so far: the line of its row there (project_id is empty).
    project_in_file_row: Optional[int] = None
    customer_id: Optional[uuid.UUID] = None
    customer_name: Optional[str] = None
    received_on: Optional[date] = None
    # Decimal strings with two places ("150000.00").
    amount: Optional[str] = None
    tds_amount: Optional[str] = None
    before_books_start: bool = False
    action: Literal["create", "skip", "error"]
    errors: list[RowProblem]
    warnings: list[RowProblem]
    outcome: Optional[Literal["created", "skipped"]] = None
    skip_reason: Optional[str] = None
    # The payment made by this row, or (for a skipped row) the payment that already has its reference.
    payment_id: Optional[uuid.UUID] = None


class PaymentImportResponse(BaseModel):
    id: uuid.UUID
    file_name: str
    status: Literal["checking", "imported", "failed"]
    total_rows: int
    project_import_id: Optional[uuid.UUID] = None
    checked_rows: int
    to_create: int
    to_skip: int
    error_rows: int
    created: int
    skipped: int
    failure: Optional[str] = None
    started_by: UserRef
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int


class PaymentImportCheckResponse(BaseModel):
    payment_import: PaymentImportResponse
    rows: list[PaymentImportRowResponse]


class PaymentImportRowsPage(BaseModel):
    data: list[PaymentImportRowResponse]
    next_after_row: Optional[int] = None


class PaymentImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = Field(default=False, description="Import valid rows and skip rows that have errors.")


class ImportStatus(BaseModel):
    """State and counts of one import: no rows, no amounts (read by the record of a file that holds several kinds of data)."""

    id: uuid.UUID
    kind: Literal["payments", "costs"]
    status: Literal["checking", "imported", "failed"]
    total_rows: int
    checked_rows: int
    error_rows: int
    created: int
    updated: int = 0
    skipped: int
    failure: Optional[str] = None


class ImportStatusResponse(BaseModel):
    data: list[ImportStatus]
