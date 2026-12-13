"""The Retainers screen (retainer plan B6): every ongoing contract with its fee, this month's
delivery, billing and profit."""
from datetime import date
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.project_profit import SourceStatus


class Movement(BaseModel):
    count: int = 0
    mrr: float = 0


class RetainersSummary(BaseModel):
    mrr: float = 0
    mrr_previous: float = 0
    active: int = 0
    new: Movement = Movement()
    lost: Movement = Movement()
    more: Movement = Movement()
    less: Movement = Movement()


class RetainerBilling(BaseModel):
    fees_billed: float = 0
    spend_rebilled: float = 0
    drafted: float = 0
    invoiced: float = 0
    paid: float = 0
    balance_due: float = 0


class RetainerProject(BaseModel):
    work_unit_id: uuid.UUID
    code: str
    name: str
    status: str
    # This month's tasks ({total, done, cancelled, open, missed, carried_over}) and repeating work;
    # null when the month has no period for the project.
    tasks: Optional[dict[str, int]] = None
    rules: list[dict[str, Any]] = Field(default_factory=list)


class RetainerRow(BaseModel):
    contract_id: uuid.UUID
    contract_no: str
    client: dict[str, Any]
    status: str
    start_date: date
    end_date: Optional[date] = None
    currency: str
    monthly_fee: float
    monthly_fee_before: float
    movement: Literal["new", "lost", "more", "less", "none"]
    fees: list[dict[str, Any]] = Field(default_factory=list)
    billing: RetainerBilling
    projects: list[RetainerProject] = Field(default_factory=list)
    costs: Optional[float] = Field(None, description="The month's costs of the contract's projects; null unless profit can be shown")
    profit: Optional[float] = Field(None, description="fees_billed + spend_rebilled - costs")
    margin_pct: Optional[float] = None


class RetainerSources(BaseModel):
    delivery: SourceStatus
    profit: SourceStatus  # no_access without insight.project_profit.read, or a cost part the caller can't read


class RetainersScreen(BaseModel):
    month: str
    currency: str
    mixed_currencies: bool = False
    summary: RetainersSummary
    sources: RetainerSources
    rows: list[RetainerRow] = Field(default_factory=list)
