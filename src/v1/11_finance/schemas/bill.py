"""Pydantic schemas for bills (Money plan phase 4, steps 4.5–4.7)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.common import Currency, MoneyIn, MoneyOut
from schemas.finance import LedgerEntryRef

BillLineKind = Literal["expense", "asset"]
BillStatus = Literal["draft", "awaiting_approval", "open", "partially_paid", "paid", "void", "rejected"]


class BillLineInput(BaseModel):
    line_kind: BillLineKind = "expense"
    ledger_account_id: Optional[uuid.UUID] = None
    expense_category_id: Optional[uuid.UUID] = None
    description: str = Field(..., min_length=1, max_length=500)
    hsn_sac: Optional[str] = Field(None, max_length=20)
    quantity: Decimal = Field(Decimal("1"), gt=0, max_digits=14, decimal_places=3)
    unit_price: MoneyIn = Field(..., ge=0)
    discount_amount: MoneyIn = Field(Decimal("0.00"), ge=0)
    tax_category_code: Optional[str] = Field(None, max_length=100)
    itc_claimable: Optional[bool] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    subscription_id: Optional[uuid.UUID] = None


class BillLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    line_kind: str
    ledger_account_id: Optional[uuid.UUID] = None
    expense_category_id: Optional[uuid.UUID] = None
    description: str
    hsn_sac: Optional[str] = None
    quantity: Decimal
    unit_price: MoneyOut
    discount_amount: MoneyOut
    tax_category_code: Optional[str] = None
    itc_claimable: bool
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    asset_id: Optional[uuid.UUID] = None
    subscription_id: Optional[uuid.UUID] = None
    taxable_amount: MoneyOut
    cgst_amount: MoneyOut
    sgst_amount: MoneyOut
    igst_amount: MoneyOut
    tax_amount: MoneyOut
    line_total: MoneyOut


class BillCreate(BaseModel):
    vendor_id: uuid.UUID
    vendor_invoice_no: Optional[str] = Field(None, max_length=100)
    bill_date: date
    due_date: Optional[date] = None
    place_of_supply: Optional[str] = Field(None, max_length=2)
    reverse_charge: bool = False
    currency: Currency = "INR"
    tds_enabled: Optional[bool] = None
    tds_section: Optional[str] = Field(None, max_length=30)
    document_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    submit: bool = True
    lines: list[BillLineInput] = Field(..., min_length=1)

    @field_validator("vendor_invoice_no", "tds_section", "place_of_supply", mode="before")
    @classmethod
    def _clean_opt(cls, v):
        if isinstance(v, str):
            c = v.strip()
            return c or None
        return v


class BillUpdate(BaseModel):
    vendor_invoice_no: Optional[str] = Field(None, max_length=100)
    bill_date: Optional[date] = None
    due_date: Optional[date] = None
    place_of_supply: Optional[str] = Field(None, max_length=2)
    reverse_charge: Optional[bool] = None
    currency: Optional[Currency] = None
    tds_enabled: Optional[bool] = None
    tds_section: Optional[str] = Field(None, max_length=30)
    document_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    lines: Optional[list[BillLineInput]] = Field(None, min_length=1)


class BillPreviewRequest(BaseModel):
    vendor_id: uuid.UUID
    bill_date: date
    due_date: Optional[date] = None
    place_of_supply: Optional[str] = Field(None, max_length=2)
    reverse_charge: bool = False
    currency: Currency = "INR"
    tds_enabled: Optional[bool] = None
    tds_section: Optional[str] = Field(None, max_length=30)
    lines: list[BillLineInput] = Field(..., min_length=1)


class BillDecision(BaseModel):
    decision: Literal["approve", "reject"]
    comment: Optional[str] = Field(None, max_length=1000)


class BillVoidRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=500)


class BillAgingBucket(BaseModel):
    label: str
    count: int
    amount: MoneyOut


class BillVendorRef(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    gstin: Optional[str] = None
    is_msme: bool = False


class BillTaxLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    line_no: int
    component_code: str
    label: str
    behaviour: str
    rate_percent: Decimal
    base_amount: MoneyOut
    tax_amount: MoneyOut


class BillPreviewLine(BaseModel):
    line_no: int
    taxable_amount: MoneyOut
    cgst_amount: MoneyOut
    sgst_amount: MoneyOut
    igst_amount: MoneyOut
    tax_amount: MoneyOut
    line_total: MoneyOut
    itc_claimable: bool


class BillPreviewResponse(BaseModel):
    due_date: date
    place_of_supply: Optional[str] = None
    reverse_charge: bool = False
    msme_warning: bool = False
    subtotal: MoneyOut
    discount_total: MoneyOut
    taxable_total: MoneyOut
    cgst_total: MoneyOut
    sgst_total: MoneyOut
    igst_total: MoneyOut
    tax_total: MoneyOut
    rcm_tax_total: MoneyOut
    grand_total: MoneyOut
    tds_enabled: bool
    tds_section: Optional[str] = None
    tds_rate: Decimal
    tds_amount: MoneyOut
    tds_threshold_hint: Optional[str] = None
    net_payable: MoneyOut
    lines: list[BillPreviewLine]
    taxes: list[BillTaxLineResponse] = Field(default_factory=list)


class BillResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    vendor_id: uuid.UUID
    vendor: Optional[BillVendorRef] = None
    bill_no: str
    vendor_invoice_no: Optional[str] = None
    bill_date: date
    due_date: date
    place_of_supply: Optional[str] = None
    reverse_charge: bool
    currency: str
    subtotal: MoneyOut
    discount_total: MoneyOut
    taxable_total: MoneyOut
    cgst_total: MoneyOut
    sgst_total: MoneyOut
    igst_total: MoneyOut
    tax_total: MoneyOut
    rcm_tax_total: MoneyOut
    grand_total: MoneyOut
    tds_enabled: bool
    tds_section: Optional[str] = None
    tds_rate: Decimal
    tds_amount: MoneyOut
    tds_threshold_hint: Optional[str] = None
    net_payable: MoneyOut
    paid_amount: MoneyOut
    credit_applied: MoneyOut
    balance_due: MoneyOut
    status: str
    msme_warning: bool
    approval_request_id: Optional[uuid.UUID] = None
    decided_by: Optional[uuid.UUID] = None
    decided_at: Optional[datetime] = None
    decision_comment: Optional[str] = None
    document_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None
    version: int
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    lines: list[BillLineResponse] = Field(default_factory=list)
    taxes: list[BillTaxLineResponse] = Field(default_factory=list)
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)
