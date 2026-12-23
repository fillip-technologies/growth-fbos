"""Pydantic schemas for vendor payments, allocations, advances and vendor credits (step 4.8)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import Currency, MoneyIn, MoneyOut
from schemas.finance import LedgerEntryRef

PaymentMode = Literal["bank_transfer", "upi", "neft", "rtgs", "imps", "cheque", "cash", "card", "other"]


class PaymentBillAllocationIn(BaseModel):
    bill_id: uuid.UUID
    amount: MoneyIn = Field(..., gt=0)


class PaymentBillAllocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    bill_id: uuid.UUID
    bill_no: Optional[str] = None
    amount: MoneyOut
    is_advance_application: bool
    applied_on: date


class VendorPaymentCreate(BaseModel):
    vendor_id: uuid.UUID
    payment_date: date
    paid_from_account_id: Optional[uuid.UUID] = None
    amount: MoneyIn = Field(..., gt=0)
    currency: Currency = "INR"
    mode: PaymentMode = "bank_transfer"
    reference: Optional[str] = Field(None, max_length=120)
    notes: Optional[str] = None
    allocations: list[PaymentBillAllocationIn] = Field(default_factory=list)


class VendorPaymentAllocateRequest(BaseModel):
    applied_on: Optional[date] = None
    allocations: list[PaymentBillAllocationIn] = Field(..., min_length=1)


class VendorPaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    vendor_id: uuid.UUID
    vendor_name: Optional[str] = None
    payment_date: date
    paid_from_account_id: Optional[uuid.UUID] = None
    amount: MoneyOut
    allocated_amount: MoneyOut
    unallocated_amount: MoneyOut
    currency: str
    mode: str
    reference: Optional[str] = None
    notes: Optional[str] = None
    created_by: uuid.UUID
    created_at: datetime
    allocations: list[PaymentBillAllocationOut] = Field(default_factory=list)
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)


class VendorCreditLineIn(BaseModel):
    ledger_account_id: uuid.UUID
    description: str = Field(..., min_length=1, max_length=500)
    taxable_amount: MoneyIn = Field(..., gt=0)
    cgst_amount: MoneyIn = Field(Decimal("0.00"), ge=0)
    sgst_amount: MoneyIn = Field(Decimal("0.00"), ge=0)
    igst_amount: MoneyIn = Field(Decimal("0.00"), ge=0)
    itc_claimable: bool = True
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None


class VendorCreditLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    ledger_account_id: uuid.UUID
    description: str
    taxable_amount: MoneyOut
    cgst_amount: MoneyOut
    sgst_amount: MoneyOut
    igst_amount: MoneyOut
    itc_claimable: bool
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None


class VendorCreditCreate(BaseModel):
    vendor_id: uuid.UUID
    vendor_note_no: Optional[str] = Field(None, max_length=100)
    credit_date: date
    currency: Currency = "INR"
    notes: Optional[str] = None
    lines: list[VendorCreditLineIn] = Field(..., min_length=1)


class VendorCreditApplyRequest(BaseModel):
    bill_id: uuid.UUID
    amount: MoneyIn = Field(..., gt=0)
    applied_on: Optional[date] = None


class VendorCreditApplicationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    bill_id: uuid.UUID
    bill_no: Optional[str] = None
    amount: MoneyOut
    applied_on: date


class VendorCreditResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    vendor_id: uuid.UUID
    vendor_name: Optional[str] = None
    credit_no: str
    vendor_note_no: Optional[str] = None
    credit_date: date
    currency: str
    taxable_total: MoneyOut
    cgst_total: MoneyOut
    sgst_total: MoneyOut
    igst_total: MoneyOut
    tax_total: MoneyOut
    grand_total: MoneyOut
    applied_amount: MoneyOut
    refunded_amount: MoneyOut
    unapplied_amount: MoneyOut
    status: str
    notes: Optional[str] = None
    created_by: uuid.UUID
    created_at: datetime
    lines: list[VendorCreditLineOut] = Field(default_factory=list)
    applications: list[VendorCreditApplicationOut] = Field(default_factory=list)
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)
