"""Exports of the books to another accounting program."""
from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ExportCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    target: Literal["tally", "zoho"]
    from_date: date = Field(..., alias="from")
    to_date: date = Field(..., alias="to")

    @model_validator(mode="after")
    def _in_order(self) -> "ExportCreate":
        if self.from_date > self.to_date:
            raise ValueError("'from' must not be after 'to'")
        return self


class ExportRun(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_system: str
    period_from: date
    period_to: date
    entry_count: int
    exported_at: datetime
    created_by: Optional[uuid.UUID] = None
