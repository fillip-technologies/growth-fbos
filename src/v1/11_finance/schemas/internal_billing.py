"""Bodies of the internal billing routes the CRM (revenue) calls (Money plan phase 2)."""
from datetime import date
from decimal import Decimal
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, Field


class CustomerSync(BaseModel):
    """The CRM's billing view of a customer: what Money keeps a copy of (`models/customer.py`)."""

    organization_id: uuid.UUID
    id: uuid.UUID
    code: str
    name: str
    legal_name: Optional[str] = None
    client_type: str = "company"
    country: str = "IN"
    state_code: Optional[str] = None
    pan: Optional[str] = None
    gstin: Optional[str] = None
    status: str = "active"
    owner_user_id: Optional[uuid.UUID] = None
    # The CRM's stored billing address (JSON text of an address, or older free text).
    billing_address: Optional[str] = None
    # The CRM record's version: an older one never overwrites a newer copy.
    version: int = 0


class CustomerSyncResponse(BaseModel):
    id: uuid.UUID
    source_version: int


class ContractTermSync(BaseModel):
    """A Revenue recurring ContractPaymentTerm mirrored as a read-only subscription (P5-a)."""

    organization_id: uuid.UUID
    id: uuid.UUID  # = payment_term_id
    customer: CustomerSync
    contract_id: uuid.UUID
    name: str = Field(..., min_length=1, max_length=255)
    currency: str = "INR"
    period: str = "month"
    bill_timing: str = "advance"
    prorate_first_period: bool = True
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    status: str = "active"
    offering_id: Optional[uuid.UUID] = None
    description: Optional[str] = None
    amount: Optional[Decimal] = None
    fee_type: str = "fixed"
    fee_percent: Optional[Decimal] = None
    minimum_fee: Optional[Decimal] = None
    attributes: Optional[dict[str, Any]] = None
    version: int = 1


class ContractTermSyncResponse(BaseModel):
    id: uuid.UUID
    version: int
    updated: bool


class CustomerVersionsResponse(BaseModel):
    versions: dict[str, int]


class TaxLineInput(BaseModel):
    """One line to work out tax for (`services/tax_service.DocumentLineSpec`)."""

    line_no: int
    quantity: Decimal
    unit_price: Decimal
    discount_amount: Decimal = Decimal(0)
    discount_percent: Decimal = Decimal(0)
    category_code: Optional[str] = None
    legacy_rate: Optional[Decimal] = None
    classification_code: Optional[str] = None
    price_includes_tax: bool = False


class TaxCalculationCreate(BaseModel):
    """A quotation's tax, worked out by Money's engine on the organization's tax setup."""

    organization_id: uuid.UUID
    customer: CustomerSync
    lines: list[TaxLineInput] = Field(..., min_length=1)
    tax_point_date: date
    document_type: str = "quotation"
    currency: str = "INR"
    registration_id: Optional[uuid.UUID] = None
    place_of_supply: Optional[str] = None


class TaxCalculationResult(BaseModel):
    # The registration the document is issued under (the given one, else the default).
    registration_id: uuid.UUID
    # `finance/tax/result.result_to_json` of the engine's answer: amounts as decimal strings.
    result: dict[str, Any]


class TaxSnapshotEntry(BaseModel):
    kind: str
    code: str
    effective_from: date
    effective_to: Optional[date] = None
    data: dict[str, Any]


class TaxSnapshotResponse(BaseModel):
    """Every entry of the organization's tax setup (the CRM builds a ConfigSnapshot as of `as_of` from them)."""

    as_of: date
    revision: int
    entries: list[TaxSnapshotEntry]


class TaxRegistrationRef(BaseModel):
    """What the CRM's PDFs print of the organization's registrations."""

    id: uuid.UUID
    regime_code: str
    registration_no: str
    legal_name: str
    address: Optional[dict[str, Any]] = None
    is_default: bool
    active_today: bool


class PlanLineInput(BaseModel):
    description: str = Field(..., min_length=1)
    offering_id: Optional[uuid.UUID] = None
    subscription_id: Optional[uuid.UUID] = None
    quantity: Decimal = Decimal(1)
    unit_price: Decimal
    discount_amount: Decimal = Decimal(0)
    category_code: Optional[str] = None
    legacy_rate: Optional[Decimal] = None
    classification_code: Optional[str] = None


class PlanInvoiceCreate(BaseModel):
    """A draft invoice for one line of a contract's billing schedule (kept by the CRM, P2-a)."""

    organization_id: uuid.UUID
    # Who asked for it; the all-zero id when the CRM drafts an ongoing fee on its billing day.
    user_id: uuid.UUID
    customer: CustomerSync
    contract_id: uuid.UUID
    # One invoice per schedule line: the same line again answers the invoice already drafted.
    schedule_line_id: uuid.UUID
    currency: str = "INR"
    due_date: Optional[date] = None
    service_period_start: Optional[date] = None
    service_period_end: Optional[date] = None
    customer_po_number: Optional[str] = None
    customer_po_date: Optional[date] = None
    lines: list[PlanLineInput] = Field(..., min_length=1)


class InvoiceFacts(BaseModel):
    """What the CRM reads of a contract's invoices (contract months, "is it billed")."""

    id: uuid.UUID
    invoice_no: Optional[str] = None
    doc_type: str
    status: str
    client_id: uuid.UUID
    contract_id: Optional[uuid.UUID] = None
    original_invoice_id: Optional[uuid.UUID] = None
    schedule_line_id: Optional[uuid.UUID] = None
    service_period_start: Optional[date] = None
    issue_date: Optional[date] = None
    created_on: Optional[date] = None
    currency: str
    taxable_total: Decimal
    grand_total: Decimal
    amount_settled: Decimal
    balance_due: Decimal


class InvoiceFactsList(BaseModel):
    data: list[InvoiceFacts]


class JourneyPayment(BaseModel):
    """A payment as far as it went to the journey's invoices (cash plus TDS withheld)."""

    id: uuid.UUID
    receipt_no: str
    method: str
    status: str
    currency: str
    received_on: Optional[date] = None
    applied: Decimal


class JourneyBilling(BaseModel):
    """A sale's invoices (made on its contracts, plus the one asked about) and the payments that settled them."""

    invoices: list[InvoiceFacts]
    payments: list[JourneyPayment]


class SearchHitRow(BaseModel):
    type: Literal["invoice", "payment"]
    id: uuid.UUID
    title: Optional[str] = None
    subtitle: Optional[str] = None
    status: str
    amount: Optional[Decimal] = None
    currency: str


class SearchHitList(BaseModel):
    data: list[SearchHitRow]


class RevenueActualRow(BaseModel):
    """One issued document at its taxable value; credit notes are negative. `id` never changes."""

    id: uuid.UUID
    doc_type: str
    occurred_on: date
    amount: float
    currency: str


class RevenueActualListResponse(BaseModel):
    data: list[RevenueActualRow]


class EarnedInvoice(BaseModel):
    """An issued tax invoice, debit or credit note in the window; amounts before tax, credit notes negative."""

    id: uuid.UUID
    doc_type: str
    issue_date: date
    client_id: uuid.UUID
    contract_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    place_of_supply: Optional[str] = None
    currency: str
    taxable_total: Decimal
    # The customer's country for tax (its tax profile's, else its billing address's): India or abroad.
    country: str


class EarnedLine(BaseModel):
    invoice_id: uuid.UUID
    offering_id: Optional[uuid.UUID] = None
    quantity: Decimal
    taxable_value: Decimal


class RevenueLinesResponse(BaseModel):
    """What the CRM's business summary breaks down by its own records (customers, contracts, offerings)."""

    currency: str
    mixed_currencies: bool
    invoices: list[EarnedInvoice]
    lines: list[EarnedLine]


class ReceivablesResponse(BaseModel):
    currency: str
    outstanding: Decimal
    overdue: Decimal
