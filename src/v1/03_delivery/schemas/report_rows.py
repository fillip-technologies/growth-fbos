from typing import Any, Optional
import uuid

from pydantic import BaseModel


class ReportRowsResponse(BaseModel):
    """One page of task rows for Insight reports."""

    rows: list[dict[str, Any]]
    next_after: Optional[str] = None


class WorkUnitNameRef(BaseModel):
    id: uuid.UUID
    name: str


class WorkUnitNamesResponse(BaseModel):
    data: list[WorkUnitNameRef]
