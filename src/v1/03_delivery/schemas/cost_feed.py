"""Cost entries as Management reads them for project budget actuals (internal feed, C7)."""

from datetime import date
from typing import Optional
import uuid

from pydantic import BaseModel


class CostEntryFeedRow(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    work_unit_id: uuid.UUID
    category: str
    amount: float
    currency: str
    occurred_on: date
    source_type: str
    source_ref: Optional[str] = None
    source_event_id: Optional[uuid.UUID] = None


class CostEntryFeedResponse(BaseModel):
    data: list[CostEntryFeedRow]
