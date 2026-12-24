from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator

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
    customer_import_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Projects only: a customer import (Revenue) of the same file. A customer_code that is not a customer yet "
        "is accepted when that import adds it, and the projects run only after that import is imported.",
    )
    skip_existing: bool = Field(
        default=False,
        description="Projects only: a project already there with the same code, the same customer and the same name "
        "(capitals and spaces ignored) is skipped instead of an error, and its row carries its id so later parts of the file "
        "attach to it. The same code with another customer or name stays an error. Use it for every file that may be run again.",
    )
    project_import_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Team only: the projects import of the same file. A project_code that is only in that file is accepted, "
        "and the team runs only after that import is imported.",
    )

    @model_validator(mode="after")
    def _one_file_options_fit_the_kind(self) -> "ProjectImportCreate":
        if self.kind != "projects" and (self.customer_import_id is not None or self.skip_existing):
            raise ValueError("customer_import_id and skip_existing are for kind 'projects' only.")
        if self.kind != "team" and self.project_import_id is not None:
            raise ValueError("project_import_id is for kind 'team' only.")
        return self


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
    # Team rows: the line of the project's row in the projects import of the same file, when the project is only there so far.
    project_in_file_row: Optional[int] = None
    # Project rows: the customer the code meant, and, when that customer is only in the file's customer import so far,
    # the line of its row there (client_id is then empty until the customers are imported).
    customer_code: Optional[str] = None
    client_id: Optional[uuid.UUID] = None
    customer_in_file_row: Optional[int] = None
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
    customer_import_id: Optional[uuid.UUID] = None
    project_import_id: Optional[uuid.UUID] = None
    skip_existing: bool = False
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


class ResolvedProjectCode(BaseModel):
    """What a projects import makes of one project code that a later part of the same file (team, payments, costs) uses."""

    code: str = Field(description="The code as the caller asked it (a project code or the external reference its row gave it).")
    status: Literal["will_be_added", "exists", "has_errors", "unknown"]
    row_no: Optional[int] = Field(None, description="The line of the project's row in the original file.")
    work_unit_id: Optional[uuid.UUID] = Field(None, description="Only for status 'exists': the project.")
    project_code: Optional[str] = Field(None, description="The code the project has (exists), or the code its row gives it (will_be_added; empty when it is generated).")
    project_name: Optional[str] = None
    currency: Optional[str] = None
    client_id: Optional[uuid.UUID] = Field(
        None, description="exists: the project's customer. will_be_added: the customer the row resolved to, when it is already a customer."
    )
    customer_pending: bool = Field(
        False, description="will_be_added only: the project's customer is also only in the file so far (client_id is then empty)."
    )
    message: Optional[str] = None


class ProjectImportResolveResponse(BaseModel):
    import_id: uuid.UUID
    import_status: Literal["checking", "imported", "failed"]
    total_rows: int
    checked_rows: int
    data: list[ResolvedProjectCode]


class ProjectImportStatus(BaseModel):
    """State and counts only: no rows, no amounts."""

    id: uuid.UUID
    kind: ProjectImportKind
    status: Literal["checking", "imported", "failed"]
    total_rows: int
    checked_rows: int
    error_rows: int
    created: int
    updated: int
    skipped: int
    failure: Optional[str] = None


class ProjectImportStatusResponse(BaseModel):
    data: list[ProjectImportStatus]
