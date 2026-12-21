"""Pydantic schemas for subscriptions and recurring bills (Money plan phase 5)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.common import Currency, MoneyIn, MoneyOut

SubscriptionSource = Literal["manual", "client_service", "contract_term"]
SubscriptionBilling = Literal["invoice", "contract", "none"]
SubscriptionPeriodLiteral = Literal["month", "quarter", "half_year", "year", "other", "one_time"]
BillTiming = Literal["advance", "arrears"]
ManagedBy = Literal["us", "client", "third_party"]
SubscriptionStatus = Literal["active", "paused", "cancelled", "expired"]
RecurringBillStatus = Literal["active", "paused", "ended"]


def _strip_or_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class SubscriptionItemInput(BaseModel):
    offering_id: Optional[uuid.UUID] = None
    description: str = Field(..., min_length=1, max_length=500)
    hsn_sac: Optional[str] = Field(None, max_length=20)
    quantity: Decimal = Field(Decimal("1.000"), gt=0, max_digits=14, decimal_places=3)
    unit_price: MoneyIn = Field(..., ge=0)
    tax_category_code: Optional[str] = Field(None, max_length=100)

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("description cannot be empty")
        return cleaned

    @field_validator("hsn_sac", "tax_category_code", mode="before")
    @classmethod
    def _trim_opt(cls, v):
        return _strip_or_none(v) if isinstance(v, str) else v


class SubscriptionItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    offering_id: Optional[uuid.UUID] = None
    description: str
    hsn_sac: Optional[str] = None
    quantity: Decimal
    unit_price: MoneyOut
    tax_category_code: Optional[str] = None


class SubscriptionPeriodOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    period_start: date
    period_end: date
    invoice_id: Optional[uuid.UUID] = None
    status: str
    error: Optional[str] = None
    created_at: datetime


class SubscriptionChargeCreate(BaseModel):
    offering_id: Optional[uuid.UUID] = None
    description: str = Field(..., min_length=1, max_length=500)
    quantity: Decimal = Field(Decimal("1.000"), gt=0, max_digits=14, decimal_places=3)
    unit_price: MoneyIn = Field(..., ge=0)
    tax_category_code: Optional[str] = Field(None, max_length=100)

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("description cannot be empty")
        return cleaned


class SubscriptionChargeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    offering_id: Optional[uuid.UUID] = None
    description: str
    quantity: Decimal
    unit_price: MoneyOut
    tax_category_code: Optional[str] = None
    period_id: Optional[uuid.UUID] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


class LinkedRecurringBillLineOut(BaseModel):
    recurring_bill_id: uuid.UUID
    recurring_bill_name: str
    recurring_bill_status: str
    recurring_bill_period: str
    vendor_id: uuid.UUID
    vendor_name: Optional[str] = None
    currency: str
    line_id: uuid.UUID
    description: str
    quantity: Decimal
    unit_price: MoneyOut
    monthly_amount: MoneyOut


class SubscriptionMarginSummary(BaseModel):
    currency: str
    expected_revenue_monthly: MoneyOut = Decimal("0.00")
    expected_cost_monthly: Optional[MoneyOut] = None
    linked_bill_cost_monthly: MoneyOut = Decimal("0.00")
    ledger_income: Optional[MoneyOut] = None
    ledger_expense: Optional[MoneyOut] = None
    ledger_margin: Optional[MoneyOut] = None
    has_ledger_access: bool = False


class SubscriptionCreate(BaseModel):
    customer_id: uuid.UUID
    vendor_id: Optional[uuid.UUID] = None
    category: Optional[str] = Field(None, max_length=120)
    name: str = Field(..., min_length=1, max_length=255)
    reference_no: Optional[str] = Field(None, max_length=255)
    managed_by: ManagedBy = "us"
    billing: SubscriptionBilling = "invoice"
    currency: Currency = "INR"
    period: SubscriptionPeriodLiteral = "month"
    bill_timing: BillTiming = "advance"
    prorate_first_period: bool = True
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    next_bill_date: Optional[date] = None
    renewal_date: Optional[date] = None
    auto_renew: bool = False
    reminder_days: Optional[int] = Field(None, ge=0, le=365)
    uplift_percent: Decimal = Field(Decimal("0.0000"), ge=0, le=100, max_digits=7, decimal_places=4)
    minimum_term_periods: Optional[int] = Field(None, ge=0, le=120)
    notice_days: Optional[int] = Field(None, ge=0, le=365)
    cost_amount: Optional[MoneyIn] = Field(None, ge=0)
    cost_period: Optional[SubscriptionPeriodLiteral] = None
    attributes: Optional[dict[str, Any]] = None
    notes: Optional[str] = None
    owner_user_id: Optional[uuid.UUID] = None
    items: list[SubscriptionItemInput] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("name cannot be empty")
        return cleaned

    @field_validator("category", "reference_no", "notes", mode="before")
    @classmethod
    def _trim_opt(cls, v):
        return _strip_or_none(v) if isinstance(v, str) else v


class SubscriptionUpdate(BaseModel):
    vendor_id: Optional[uuid.UUID] = None
    category: Optional[str] = Field(None, max_length=120)
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    reference_no: Optional[str] = Field(None, max_length=255)
    managed_by: Optional[ManagedBy] = None
    billing: Optional[Literal["invoice", "none"]] = None
    currency: Optional[Currency] = None
    period: Optional[SubscriptionPeriodLiteral] = None
    bill_timing: Optional[BillTiming] = None
    prorate_first_period: Optional[bool] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    next_bill_date: Optional[date] = None
    renewal_date: Optional[date] = None
    auto_renew: Optional[bool] = None
    reminder_days: Optional[int] = Field(None, ge=0, le=365)
    uplift_percent: Optional[Decimal] = Field(None, ge=0, le=100, max_digits=7, decimal_places=4)
    minimum_term_periods: Optional[int] = Field(None, ge=0, le=120)
    notice_days: Optional[int] = Field(None, ge=0, le=365)
    cost_amount: Optional[MoneyIn] = Field(None, ge=0)
    cost_period: Optional[SubscriptionPeriodLiteral] = None
    attributes: Optional[dict[str, Any]] = None
    notes: Optional[str] = None
    owner_user_id: Optional[uuid.UUID] = None
    items: Optional[list[SubscriptionItemInput]] = None

    @field_validator("name", "category", "reference_no", "notes", mode="before")
    @classmethod
    def _trim_opt(cls, v):
        return _strip_or_none(v) if isinstance(v, str) else v


class SubscriptionCancelRequest(BaseModel):
    end_date: Optional[date] = None
    reason: Optional[str] = Field(None, max_length=500)


class SubscriptionRenewRequest(BaseModel):
    apply_uplift: bool = True
    uplift_percent: Optional[Decimal] = Field(None, ge=0, le=100, max_digits=7, decimal_places=4)


class SubscriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    customer_id: uuid.UUID
    customer_name: Optional[str] = None
    source: str
    contract_id: Optional[uuid.UUID] = None
    vendor_id: Optional[uuid.UUID] = None
    vendor_name: Optional[str] = None
    category: Optional[str] = None
    name: str
    reference_no: Optional[str] = None
    managed_by: str
    billing: str
    currency: str
    period: str
    bill_timing: str
    prorate_first_period: bool
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    next_bill_date: Optional[date] = None
    billed_through: Optional[date] = None
    renewal_date: Optional[date] = None
    auto_renew: bool
    reminder_days: Optional[int] = None
    renewal_reminded_for: Optional[date] = None
    uplift_percent: Decimal
    minimum_term_periods: Optional[int] = None
    notice_days: Optional[int] = None
    cost_amount: Optional[MoneyOut] = None
    cost_period: Optional[str] = None
    status: str
    attributes: Optional[dict[str, Any]] = None
    notes: Optional[str] = None
    owner_user_id: Optional[uuid.UUID] = None
    version: int
    created_at: datetime
    updated_at: datetime
    monthly_value: MoneyOut = Decimal("0.00")
    period_amount: MoneyOut = Decimal("0.00")
    warnings: list[str] = Field(default_factory=list)


class SubscriptionDetailResponse(SubscriptionResponse):
    items: list[SubscriptionItemOut] = Field(default_factory=list)
    periods: list[SubscriptionPeriodOut] = Field(default_factory=list)
    charges: list[SubscriptionChargeOut] = Field(default_factory=list)
    linked_recurring_bill_lines: list[LinkedRecurringBillLineOut] = Field(default_factory=list)
    margin_summary: Optional[SubscriptionMarginSummary] = None


# --------------------------------------------------------------------------- recurring bills (step 5.7)


class RecurringBillLineInput(BaseModel):
    ledger_account_id: Optional[uuid.UUID] = None
    expense_category_id: Optional[uuid.UUID] = None
    description: str = Field(..., min_length=1, max_length=500)
    hsn_sac: Optional[str] = Field(None, max_length=20)
    quantity: Decimal = Field(Decimal("1.000"), gt=0, max_digits=14, decimal_places=3)
    unit_price: MoneyIn = Field(..., ge=0)
    tax_category_code: Optional[str] = Field(None, max_length=100)
    itc_claimable: bool = True
    subscription_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("description cannot be empty")
        return cleaned


class RecurringBillLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    ledger_account_id: Optional[uuid.UUID] = None
    expense_category_id: Optional[uuid.UUID] = None
    description: str
    hsn_sac: Optional[str] = None
    quantity: Decimal
    unit_price: MoneyOut
    tax_category_code: Optional[str] = None
    itc_claimable: bool
    subscription_id: Optional[uuid.UUID] = None
    subscription_name: Optional[str] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None


class RecurringBillRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    period_start: date
    period_end: Optional[date] = None
    bill_id: Optional[uuid.UUID] = None
    status: str
    error: Optional[str] = None
    created_at: datetime


class RecurringBillCreate(BaseModel):
    vendor_id: uuid.UUID
    name: str = Field(..., min_length=1, max_length=255)
    currency: Currency = "INR"
    period: SubscriptionPeriodLiteral = "month"
    start_date: date
    end_date: Optional[date] = None
    next_bill_date: Optional[date] = None
    due_days: int = Field(0, ge=0, le=365)
    paid_from_account_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    lines: list[RecurringBillLineInput] = Field(..., min_length=1)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("name cannot be empty")
        return cleaned


class RecurringBillUpdate(BaseModel):
    vendor_id: Optional[uuid.UUID] = None
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    currency: Optional[Currency] = None
    period: Optional[SubscriptionPeriodLiteral] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    next_bill_date: Optional[date] = None
    due_days: Optional[int] = Field(None, ge=0, le=365)
    paid_from_account_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    lines: Optional[list[RecurringBillLineInput]] = None


class RecurringBillResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    vendor_id: uuid.UUID
    vendor_name: Optional[str] = None
    name: str
    currency: str
    period: str
    start_date: date
    end_date: Optional[date] = None
    next_bill_date: Optional[date] = None
    due_days: int
    paid_from_account_id: Optional[uuid.UUID] = None
    status: str
    notes: Optional[str] = None
    version: int
    created_at: datetime
    updated_at: datetime
    period_amount: MoneyOut = Decimal("0.00")


class RecurringBillDetailResponse(RecurringBillResponse):
    lines: list[RecurringBillLineOut] = Field(default_factory=list)
    runs: list[RecurringBillRunOut] = Field(default_factory=list)
