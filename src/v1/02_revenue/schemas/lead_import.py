"""Shapes of the lead CSV import (routes/lead_imports.py, services/lead_import.py)."""
import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.opportunity import UserRef

# The most rows one file may have, and one check request may carry.
MAX_FILE_ROWS = 10_000
MAX_BATCH_ROWS = 500
# The most columns one row may carry, and the longest value read from a cell.
MAX_ROW_COLUMNS = 200
MAX_CELL_LENGTH = 10_000

RowAction = Literal["create", "update", "skip", "error"]
RowOutcome = Literal["created", "updated", "skipped"]
ImportStatus = Literal["checking", "imported", "failed"]


class ColumnFormat(BaseModel):
    """One column a lead file may have: what to put in it and what is accepted."""

    key: str
    label: str
    # yes | no | recommended | email_or_phone (one of the two) | when_disqualified
    required: Literal["yes", "no", "recommended", "email_or_phone", "when_disqualified"]
    description: str
    allowed: Optional[list[str]] = None
    example: Optional[str] = None


class LeadImportFormat(BaseModel):
    """The lead file format: the import screen and its template CSV are built from this."""

    columns: list[ColumnFormat]
    date_formats: list[str]
    max_rows: int
    max_batch_rows: int
    rules: list[str]
    template_csv: str


class LeadImportCreate(BaseModel):
    """Start importing a file: its name, how many lead rows it has, and what to do with leads already imported."""

    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1, le=MAX_FILE_ROWS, description="Lead rows in the file, not counting the header")
    update_existing: bool = Field(
        False, description="A lead already imported (same external_ref) gets its contact details updated instead of being skipped"
    )


class LeadImportRowInput(BaseModel):
    """One row of the file: its row number (the header is row 1) and its cells by column."""

    model_config = ConfigDict(extra="forbid")

    # Blank rows are left out, so numbers may skip; Excel's last row is the highest there can be.
    row_no: int = Field(..., ge=2, le=1_048_576)
    values: dict[str, Optional[str]]

    @field_validator("values")
    @classmethod
    def _bounded(cls, values: dict[str, Optional[str]]) -> dict[str, Optional[str]]:
        if len(values) > MAX_ROW_COLUMNS:
            raise ValueError(f"at most {MAX_ROW_COLUMNS} columns")
        return {key[:100]: (value[:MAX_CELL_LENGTH] if value is not None else None) for key, value in values.items()}


class LeadImportRowsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[LeadImportRowInput] = Field(..., min_length=1, max_length=MAX_BATCH_ROWS)


class LeadImportRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skip_errors: bool = Field(False, description="Import the other rows and leave out rows with errors")


class RowProblem(BaseModel):
    """What is wrong with (error) or worth knowing about (warning) one row; `column` None for the row as a whole."""

    column: Optional[str] = None
    message: str


class LeadImportRowResponse(BaseModel):
    row_no: int
    external_ref: Optional[str] = None
    contact_name: Optional[str] = None
    action: RowAction
    errors: list[RowProblem] = Field(default_factory=list)
    warnings: list[RowProblem] = Field(default_factory=list)
    outcome: Optional[RowOutcome] = None
    lead_id: Optional[uuid.UUID] = None


class LeadImportResponse(BaseModel):
    id: uuid.UUID
    file_name: str
    status: ImportStatus
    total_rows: int
    update_existing: bool
    # Rows checked so far, and what the import will do with them.
    checked_rows: int
    to_create: int
    to_update: int
    to_skip: int
    error_rows: int
    # Once imported.
    created: int
    updated: int
    skipped: int
    failure: Optional[str] = None
    started_by: UserRef
    started_at: datetime
    finished_at: Optional[datetime] = None
    version: int


class LeadImportCheckResult(BaseModel):
    """The rows just checked, and the import with its counts so far."""

    lead_import: LeadImportResponse
    rows: list[LeadImportRowResponse]


class LeadImportRowsPage(BaseModel):
    data: list[LeadImportRowResponse]
    # Pass as `after_row` for the next page; None at the end.
    next_after_row: Optional[int] = None
