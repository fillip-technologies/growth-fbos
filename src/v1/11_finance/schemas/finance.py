"""Request and response bodies for expenses, categories, settings, investments and income."""
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from schemas.common import Currency, MoneyIn, MoneyOut

PaymentStatus = Literal["unpaid", "paid"]
GstSplit = Literal["intra", "inter", "none"]
ApprovalStatus = Literal["pending_approval", "approved", "rejected"]
InvestmentType = Literal["fixed_deposit", "mutual_fund", "equity", "bond", "property", "other"]
InvestmentStatus = Literal["active", "matured", "closed"]
IncomeType = Literal["interest", "returns", "capital_gain", "dividend", "rent", "other"]


class LedgerEntryRef(BaseModel):
    """A journal entry a record posted to the accounts (its "posted to accounts" link)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    entry_no: str
    entry_date: date
    total: MoneyOut


# --------------------------------------------------------------------------- categories


class CategoryCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=50, pattern="^[a-z0-9_]+$")
    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    ledger_account_id: Optional[uuid.UUID] = Field(None, description="Expense account it posts to; 'Other expenses' when not given")


class CategoryUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    is_active: Optional[bool] = None
    ledger_account_id: Optional[uuid.UUID] = Field(None, description="Expense account it posts to; null for the default")


class CategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: Optional[str]
    is_builtin: bool
    is_active: bool
    ledger_account_id: Optional[uuid.UUID] = None


class CategoryRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str


# --------------------------------------------------------------------------- expenses


class ExpenseCreate(BaseModel):
    category_id: uuid.UUID
    description: str = Field(..., min_length=1, max_length=500)
    vendor_id: Optional[uuid.UUID] = None
    vendor_name: Optional[str] = Field(None, max_length=200)
    gst_split: Optional[GstSplit] = None
    expense_date: date
    amount: MoneyIn = Field(..., gt=0, description="Before tax")
    tax_amount: MoneyIn = Field(Decimal("0"), ge=0)
    currency: Optional[Currency] = Field(None, description="Defaults to the organization's currency")
    payment_status: PaymentStatus = "unpaid"
    paid_on: Optional[date] = None
    payment_reference: Optional[str] = Field(None, max_length=120)
    paid_from_account_id: Optional[uuid.UUID] = Field(None, description="Bank, cash or card account; the default one when not given")
    work_unit_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    document_id: Optional[uuid.UUID] = None
    notes: Optional[str] = Field(None, max_length=5000)

    @model_validator(mode="after")
    def _sync_project_alias(self) -> "ExpenseCreate":
        if self.project_id is not None and self.work_unit_id is not None and self.project_id != self.work_unit_id:
            raise ValueError("project_id and work_unit_id must match when both are provided")
        return self

    def resolved_work_unit_id(self) -> Optional[uuid.UUID]:
        return self.project_id if self.project_id is not None else self.work_unit_id


class ExpenseUpdate(BaseModel):
    """Only the fields sent change; send null to clear an optional link."""

    category_id: Optional[uuid.UUID] = None
    description: Optional[str] = Field(None, min_length=1, max_length=500)
    vendor_id: Optional[uuid.UUID] = None
    vendor_name: Optional[str] = Field(None, max_length=200)
    gst_split: Optional[GstSplit] = None
    expense_date: Optional[date] = None
    amount: Optional[MoneyIn] = Field(None, gt=0)
    tax_amount: Optional[MoneyIn] = Field(None, ge=0)
    currency: Optional[Currency] = None
    payment_status: Optional[PaymentStatus] = None
    paid_on: Optional[date] = None
    payment_reference: Optional[str] = Field(None, max_length=120)
    paid_from_account_id: Optional[uuid.UUID] = Field(None, description="Bank, cash or card account; the default one when not given")
    work_unit_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    document_id: Optional[uuid.UUID] = None
    notes: Optional[str] = Field(None, max_length=5000)

    @model_validator(mode="after")
    def _sync_project_alias(self) -> "ExpenseUpdate":
        if (
            "project_id" in self.model_fields_set
            and "work_unit_id" in self.model_fields_set
            and self.project_id != self.work_unit_id
        ):
            raise ValueError("project_id and work_unit_id must match when both are provided")
        return self

    def resolved_work_unit_id(self) -> Optional[uuid.UUID]:
        return self.project_id if "project_id" in self.model_fields_set else self.work_unit_id


class ExpenseDecision(BaseModel):
    decision: Literal["approve", "reject"]
    comment: Optional[str] = Field(None, max_length=2000)

    @model_validator(mode="after")
    def _reason_for_rejection(self) -> "ExpenseDecision":
        if self.decision == "reject" and not (self.comment or "").strip():
            raise ValueError("a rejection needs a comment saying why")
        return self


class ExpenseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    category: CategoryRef
    description: str
    vendor_id: Optional[uuid.UUID] = None
    vendor_name: Optional[str]
    gst_split: Optional[str] = None
    expense_date: date
    amount: MoneyOut
    tax_amount: MoneyOut
    total: MoneyOut
    currency: str
    payment_status: str
    paid_on: Optional[date]
    payment_reference: Optional[str]
    paid_from_account_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID]
    org_unit_id: Optional[uuid.UUID]
    document_id: Optional[uuid.UUID]
    approval_status: str
    decided_by: Optional[uuid.UUID]
    decided_at: Optional[datetime]
    decision_comment: Optional[str]
    approval_request_id: Optional[uuid.UUID] = None
    # Dated before the books start date: counts on its project, not in the books.
    history_only: bool = False
    # The cost's number in the earlier system, when it came in through the expense import.
    external_ref: Optional[str] = None
    notes: Optional[str]
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list, description="Entries it posted to the accounts")
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def project_id(self) -> Optional[uuid.UUID]:
        return self.work_unit_id


# --------------------------------------------------------------------------- settings


class SettingsResponse(BaseModel):
    expense_approval_threshold: Optional[MoneyOut]
    bill_approval_threshold: Optional[MoneyOut] = None
    default_currency: str
    default_money_account_id: Optional[uuid.UUID] = None
    payroll_money_account_id: Optional[uuid.UUID] = None
    journal_approval_required: bool = False
    auto_depreciation: bool = False
    recognise_advance_billing_monthly: bool = False


class SettingsUpdate(BaseModel):
    """Send `expense_approval_threshold: null` to stop expenses waiting for approval."""

    expense_approval_threshold: Optional[MoneyIn] = Field(None, ge=0)
    bill_approval_threshold: Optional[MoneyIn] = Field(None, ge=0)
    default_currency: Optional[Currency] = None
    journal_approval_required: Optional[bool] = Field(
        None, description="Manual journals by someone who cannot approve them wait for approval"
    )
    recognise_advance_billing_monthly: Optional[bool] = Field(
        None, description="Advance billing for more than a month becomes income month by month"
    )
    auto_depreciation: Optional[bool] = Field(None, description="Post last month's depreciation automatically")
    default_money_account_id: Optional[uuid.UUID] = Field(
        None, description="Bank or cash account money is paid from and received into unless a record names one; null for 'Bank accounts'"
    )
    payroll_money_account_id: Optional[uuid.UUID] = Field(
        None, description="Bank account payroll disbursements are paid from; falls back to default_money_account_id"
    )


# --------------------------------------------------------------------------- investments


class InvestmentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    investment_type: InvestmentType
    institution: Optional[str] = Field(None, max_length=200)
    reference: Optional[str] = Field(None, max_length=120)
    investee_organization_id: Optional[uuid.UUID] = None
    principal: MoneyIn = Field(..., gt=0)
    currency: Optional[Currency] = None
    start_date: date
    maturity_date: Optional[date] = None
    expected_rate_pct: Optional[Decimal] = Field(None, ge=0, le=1000, max_digits=7, decimal_places=3)
    current_value: Optional[MoneyIn] = Field(None, ge=0)
    current_value_on: Optional[date] = None
    paid_from_account_id: Optional[uuid.UUID] = None
    notes: Optional[str] = Field(None, max_length=5000)


class InvestmentUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    investment_type: Optional[InvestmentType] = None
    institution: Optional[str] = Field(None, max_length=200)
    reference: Optional[str] = Field(None, max_length=120)
    investee_organization_id: Optional[uuid.UUID] = None
    principal: Optional[MoneyIn] = Field(None, gt=0)
    currency: Optional[Currency] = None
    start_date: Optional[date] = None
    maturity_date: Optional[date] = None
    expected_rate_pct: Optional[Decimal] = Field(None, ge=0, le=1000, max_digits=7, decimal_places=3)
    current_value: Optional[MoneyIn] = Field(None, ge=0)
    current_value_on: Optional[date] = None
    status: Optional[InvestmentStatus] = None
    paid_from_account_id: Optional[uuid.UUID] = None
    notes: Optional[str] = Field(None, max_length=5000)


class InvestmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    investment_type: str
    institution: Optional[str]
    reference: Optional[str]
    investee_organization_id: Optional[uuid.UUID]
    principal: MoneyOut
    currency: str
    start_date: date
    maturity_date: Optional[date]
    expected_rate_pct: Optional[Decimal]
    current_value: Optional[MoneyOut]
    current_value_on: Optional[date]
    status: str
    paid_from_account_id: Optional[uuid.UUID] = None
    notes: Optional[str]
    income_to_date: MoneyOut = Decimal("0")
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------------- income


class IncomeCreate(BaseModel):
    income_type: IncomeType
    amount: MoneyIn = Field(..., gt=0, description="Gross, before tax deducted at source")
    tax_deducted: MoneyIn = Field(Decimal("0"), ge=0)
    currency: Optional[Currency] = None
    received_on: date
    investment_id: Optional[uuid.UUID] = None
    received_in_account_id: Optional[uuid.UUID] = None
    description: Optional[str] = Field(None, max_length=500)


class IncomeUpdate(BaseModel):
    income_type: Optional[IncomeType] = None
    amount: Optional[MoneyIn] = Field(None, gt=0)
    tax_deducted: Optional[MoneyIn] = Field(None, ge=0)
    currency: Optional[Currency] = None
    received_on: Optional[date] = None
    investment_id: Optional[uuid.UUID] = None
    received_in_account_id: Optional[uuid.UUID] = None
    description: Optional[str] = Field(None, max_length=500)


class IncomeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    income_type: str
    amount: MoneyOut
    tax_deducted: MoneyOut
    net_received: MoneyOut
    currency: str
    received_on: date
    investment_id: Optional[uuid.UUID]
    received_in_account_id: Optional[uuid.UUID] = None
    description: Optional[str]
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class SubjectAccessResponse(BaseModel):
    """The caller may act on this record; documents shows `label` next to the attached file."""

    type: str
    id: uuid.UUID
    organization_id: uuid.UUID
    label: Optional[str] = None


class ReportRowsResponse(BaseModel):
    """One page of expense rows for Insight reports."""

    rows: list[dict[str, Any]]
    next_after: Optional[str] = None
