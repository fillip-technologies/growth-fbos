"""Ongoing (retainer) contracts and their monthly recurring revenue, retainer plan B6."""

from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.common import Money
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
