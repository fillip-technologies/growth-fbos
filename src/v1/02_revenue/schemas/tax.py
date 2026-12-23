import uuid
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import Money

# ------------------------------------------------------------------ shared tax output


class TaxAmount(BaseModel):
    """One tax on a document: "CGST 9% ₹9,000.00"."""

    component_code: str
    label: str
    behaviour: Literal["added", "collected", "reverse_charge", "withheld"]
    rate: float
    amount: Money


class LineTax(TaxAmount):
    base: Money
    rule_code: Optional[str] = None


class WithholdingPreview(BaseModel):
    """TDS the customer is expected to withhold. Information only: it never changes the total."""

    section_code: str
    statute_ref: str
    payment_code: Optional[str] = None
    rate: float
    base: Money
    amount: Money
    certificate_no: Optional[str] = None


class DeadlineInfo(BaseModel):
    code: str
    description: str
    due_on: date
    severity: Literal["warn", "block"]


# ------------------------------------------------------------------ CRM finance settings


BillingMode = Literal["staged", "full_upfront", "manual"]


class BillingSettingsResponse(BaseModel):
    """Settings that stay with the CRM (`finance_settings`); billing/tax settings live in Money."""

    model_config = ConfigDict(from_attributes=True)

    billing_mode: BillingMode
    # Over this discount (% of the subtotal) a quotation is approved before it is sent.
    quotation_approval_discount_pct: float = 10.0
    # Budget limit above which launching or raising a campaign's budget requires approval.
    ad_campaign_approval_limit: Optional[float] = None
    # Days before a client subscription's renewal date that its renewal task appears; 0 = no task.
    subscription_renewal_task_days: int = 15
    # Draft invoices for ongoing fees made on their billing day (never issued or sent by FBOS).
    recurring_fee_drafts: bool = True
    # Days after its period that a fee worked out from ad spend is drafted.
    spend_wait_days: int = 3
    version: int


class BillingSettingsUpdate(BaseModel):
    billing_mode: Optional[BillingMode] = None
    quotation_approval_discount_pct: Optional[float] = Field(None, ge=0, le=100)
    ad_campaign_approval_limit: Optional[float] = Field(None, ge=0)
    subscription_renewal_task_days: Optional[int] = Field(None, ge=0, le=90)
    recurring_fee_drafts: Optional[bool] = None
    spend_wait_days: Optional[int] = Field(None, ge=0, le=31)


FinanceSettingsResponse = BillingSettingsResponse
FinanceSettingsUpdate = BillingSettingsUpdate
