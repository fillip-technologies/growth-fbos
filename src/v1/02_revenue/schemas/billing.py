import uuid
from datetime import date
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from schemas.common import Money


class BillingScheduleLineResponse(BaseModel):
    id: uuid.UUID
    schedule_id: uuid.UUID
    seq: int
    milestone_type: str
    milestone_code: Optional[str] = None
    due_date: Optional[date] = None
    # Before tax: the invoice drafted from the line adds the tax.
    amount: Money
    percent: Optional[float] = None
    description: Optional[str] = None
    # no_spend: a period with no ad spend to bill back (nothing drafted; billing it again recounts).
    status: Literal["planned", "ready", "invoiced", "cancelled", "no_spend"]
    # Ready to invoice now: marked ready (milestone reached), or its due date has come.
    billable: bool
    invoice_id: Optional[uuid.UUID] = None
    version: int
    # The service period a recurring term's line bills.
    period_start: Optional[date] = None
    period_end: Optional[date] = None


class BillingScheduleResponse(BaseModel):
    id: uuid.UUID
    contract_id: uuid.UUID
    client_id: uuid.UUID
    currency: str
    status: str
    basis_amount: Money
    lines: List[BillingScheduleLineResponse]


class BillingScheduleLineUpdate(BaseModel):
    # ready: the milestone was reached; cancelled: it will not be billed; planned: undo either.
    status: Optional[Literal["planned", "ready", "cancelled"]] = None
    # The project milestone (its code) whose acceptance makes this payment ready to bill: only on a
    # planned milestone line. Matched trimmed and case-insensitive.
    milestone_code: Optional[str] = Field(None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def _something_to_change(self) -> "BillingScheduleLineUpdate":
        if self.milestone_code is not None:
            self.milestone_code = self.milestone_code.strip()
            if not self.milestone_code:
                raise ValueError("milestone_code can't be blank")
        if self.status is None and self.milestone_code is None:
            raise ValueError("Give a status or a milestone_code")
        return self


class BillingMilestoneReached(BaseModel):
    """A billing milestone accepted in the contract's project, or the project completed (internal, from delivery)."""

    organization_id: uuid.UUID
    contract_id: uuid.UUID
    work_unit_id: uuid.UUID
    milestone_type: Literal["milestone", "on_completion"]
    # The project milestone's code; null for on_completion.
    milestone_code: Optional[str] = Field(None, max_length=100)
    reached_on: date
    # Delivery's outbox row: the same event may come again.
    source_event_id: Optional[uuid.UUID] = None

    @model_validator(mode="after")
    def _milestone_needs_its_code(self) -> "BillingMilestoneReached":
        if self.milestone_type == "milestone" and not (self.milestone_code or "").strip():
            raise ValueError("milestone_code is required for a milestone")
        return self


class BillingMilestoneReachedResponse(BaseModel):
    # The lines this call made ready to bill; empty when none matched or they already were.
    data: List[BillingScheduleLineResponse]
