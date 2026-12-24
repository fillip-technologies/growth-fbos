from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.opportunity import UserRef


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


class ClientImportFormat(BaseModel):
    columns: list[ColumnFormat]
    date_formats: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class ClientImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1, le=10_000)
    update_existing: bool = Field(
        default=False,
        description="Update details and contacts of customers imported before with the same external_ref instead of skipping.",
    )


class ClientImportRowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_no: int = Field(..., ge=1, le=10_001)
    values: dict[str, Optional[str]]


class ClientImportRowsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[ClientImportRowInput] = Field(..., min_length=1, max_length=500)


class ClientImportRowResponse(BaseModel):
    row_no: int
    external_ref: Optional[str] = None
    code: Optional[str] = None
    name: Optional[str] = None
    action: Literal["create", "update", "skip", "error"]
    errors: list[RowProblem]
    warnings: list[RowProblem]
    outcome: Optional[Literal["created", "updated", "skipped"]] = None
    client_id: Optional[uuid.UUID] = None


class ClientImportResponse(BaseModel):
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
    started_by: UserRef
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int


class ClientImportCheckResponse(BaseModel):
    client_import: ClientImportResponse
    rows: list[ClientImportRowResponse]


class ClientImportRowsPage(BaseModel):
    data: list[ClientImportRowResponse]
    next_after_row: Optional[int] = None


class ClientImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = Field(
        default=False,
        description="Import the valid rows and leave out the rows that have errors.",
    )


class ResolvedCustomerCode(BaseModel):
    """What a customer import makes of one customer code (or external reference) that a project row of the same file uses."""

    code: str = Field(description="The code as the caller asked it.")
    status: Literal["will_be_added", "exists", "has_errors", "unknown"]
    row_no: Optional[int] = Field(None, description="The line of the customer's row in the original file.")
    client_id: Optional[uuid.UUID] = Field(None, description="Only for status 'exists': the customer the code means.")
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    message: Optional[str] = Field(None, description="Why, for has_errors and for an 'exists' that is under another code.")


class ClientImportResolveResponse(BaseModel):
    import_id: uuid.UUID
    import_status: Literal["checking", "imported", "failed"]
    total_rows: int
    checked_rows: int
    data: list[ResolvedCustomerCode]
