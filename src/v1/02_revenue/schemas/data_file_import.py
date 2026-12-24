from datetime import datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.opportunity import UserRef

PartKind = Literal["customers", "projects", "payments", "team", "costs"]
FileStatus = Literal["checking", "ready", "importing", "partly imported", "imported", "failed"]


class DataFileImportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    total_rows: int = Field(..., ge=1, le=10_000, description="Data rows in the whole file, without the heading row.")


class DataFilePartAttach(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: PartKind
    row_count: int = Field(..., ge=1, le=10_000, description="Rows of this kind in the file; must be what its import was started for.")
    import_id: uuid.UUID = Field(..., description="The import of this kind (client-imports, project-imports, payment-imports, expense-imports).")


class DataFileImportProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    importing: bool = Field(..., description="true when the browser starts running the parts, false when it stops. Counts for 15 minutes.")


class DataFilePartResponse(BaseModel):
    kind: PartKind
    row_count: int
    import_id: uuid.UUID
    # Read from the owning service each time; "missing" when it no longer knows the import.
    status: Literal["checking", "imported", "failed", "missing"]
    total_rows: int
    checked_rows: int
    error_rows: int
    created: int
    updated: int
    skipped: int
    failure: Optional[str] = None


class DataFileImportResponse(BaseModel):
    id: uuid.UUID
    file_name: str
    total_rows: int
    # Worked out from the parts the caller may see, as the owning services report them.
    status: FileStatus
    started_by: UserRef
    started_at: datetime
    updated_at: datetime
    parts: list[DataFilePartResponse]
    version: int
