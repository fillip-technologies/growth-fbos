"""Internal requests and answers for project team cost (data import plan, C1). Delivery is the only caller."""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field


class WorkersByCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    codes: list[str] = Field(..., min_length=1, max_length=200)


class WorkerCodeRef(BaseModel):
    code: str
    worker_id: uuid.UUID
    name: str
    has_login: bool
    left: bool
    # The last day they worked, when one is recorded (not pay).
    last_working_date: Optional[date] = None


class WorkersByCodeResponse(BaseModel):
    data: list[WorkerCodeRef]


class TeamCostItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    key: str = Field(..., min_length=1, max_length=100)
    worker_id: uuid.UUID
    from_date: date = Field(..., alias="from")
    to_date: Optional[date] = Field(None, alias="to", description="Blank: up to today in India")
    share_pct: Decimal = Field(..., gt=0, le=100)
    currency: str = Field(..., min_length=3, max_length=3, description="The project's currency")


class TeamCostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    items: list[TeamCostItemIn] = Field(..., min_length=1, max_length=500)


class DateRange(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_date: date = Field(..., alias="from")
    to_date: date = Field(..., alias="to")


class TeamCostItemOut(BaseModel):
    key: str
    total: str = Field(..., description="Two decimal places; counts only the days that had a salary in the item's currency")
    currency: str
    complete: bool
    no_salary: list[DateRange]
    other_currency: list[DateRange]


class TeamCostResponse(BaseModel):
    data: list[TeamCostItemOut]


class WorkerNameRef(BaseModel):
    worker_id: uuid.UUID
    name: str
    code: str


class WorkerNamesResponse(BaseModel):
    data: list[WorkerNameRef]
