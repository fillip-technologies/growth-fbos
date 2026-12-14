"""Ongoing (retainer) contracts and their monthly recurring revenue, retainer plan B6."""

from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.common import Money
from schemas.contract import ContractResponse
from schemas.contract_months import ContractMonth
from schemas.opportunity import ClientRef

Movement = Literal["new", "lost", "more", "less", "none"]


class MrrMovement(BaseModel):
    count: int = 0
    mrr: Money  # how much MRR moved (always positive)


class RetainerSummary(BaseModel):
    mrr: Money = Field(..., description="Monthly recurring revenue on the period's last day")
    mrr_previous: Money = Field(..., description="On the day before the period")
    active: int = Field(0, description="Customer contracts with MRR on the last day")
    new: MrrMovement
    lost: MrrMovement
    more: MrrMovement  # fee raised
    less: MrrMovement  # fee lowered


class RetainerFee(BaseModel):
    payment_term_id: uuid.UUID
    fee_type: Literal["fixed", "spend_rebill", "percent_of_spend"]
    billing_period: Literal["month", "quarter", "year"]
    amount: Optional[float] = None
    fee_percent: Optional[float] = None
    minimum_fee: Optional[float] = None
    monthly_value: float = Field(..., description="What it adds to MRR")
    starts_on: date
    ends_on: Optional[date] = None


class RetainerRow(BaseModel):
    contract_id: uuid.UUID
    contract_no: str
    client: ClientRef
    status: str
    start_date: date
    end_date: Optional[date] = None
    currency: str
    monthly_fee: float = Field(..., description="MRR on the month's last day")
    monthly_fee_before: float = Field(..., description="MRR on the day before the month")
    movement: Movement
    amended_from: Optional[uuid.UUID] = None
    fees: list[RetainerFee] = Field(default_factory=list)
    month: ContractMonth = Field(..., description="What was billed and paid for the month")


class RetainerList(BaseModel):
    month: str
    currency: str  # the summary adds up contracts in this currency only
    mixed_currencies: bool = False
    summary: RetainerSummary
    data: list[RetainerRow] = Field(default_factory=list)


# --------------------------------------------------------------------------- B7: changing and ending


class FeeChange(BaseModel):
    """A recurring fee changed from a date (upgrade or downgrade). A fixed fee takes `amount`; a fee
    on ad spend takes `fee_percent`, `minimum_fee` or both (what is left out stays as it was)."""

    payment_term_seq: int = Field(..., ge=1, description="The recurring term changed (its seq)")
    effective_from: date
    amount: Optional[Money] = None
    fee_percent: Optional[float] = Field(None, gt=0, le=100)
    minimum_fee: Optional[Money] = None
    reason: Optional[str] = Field(None, max_length=500)


class RetainerEnd(BaseModel):
    """"End retainer": the last day it runs (default: today plus the notice it was sold with)."""

    end_date: Optional[date] = None
    reason: str = Field(..., min_length=3, max_length=1000)


class RetainerEnding(BaseModel):
    """What ending it now would mean: the notice it was sold with and the end that gives."""

    notice_days: Optional[int] = None
    suggested_end_date: Optional[date] = None
    end_date: Optional[date] = None
    notice_given_on: Optional[date] = None
    end_reason: Optional[str] = None


class BilledAfterEnd(BaseModel):
    """An invoiced line for days after the end: credit it if the customer shouldn't pay them."""

    line_id: uuid.UUID
    invoice_id: Optional[uuid.UUID] = None
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    amount: float


class RetainerEnded(BaseModel):
    contract: ContractResponse
    end_date: date
    notice_days: Optional[int] = None
    lines_removed: int = 0
    billed_after_end: list[BilledAfterEnd] = Field(default_factory=list)
    # Whether Delivery stopped the projects' repeating work on that day ("failed": send again).
    delivery: Literal["done", "failed", "not_needed"] = "not_needed"
