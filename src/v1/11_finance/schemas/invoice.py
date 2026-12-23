import uuid
from datetime import date, datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.common import CustomerPoNumber, Money, PastDate
from schemas.common import ClientRef
from schemas.finance import LedgerEntryRef
from schemas.tax import DeadlineInfo, LineTax, TaxAmount, WithholdingPreview


class InvoiceLineInput(BaseModel):
    offering_id: Optional[uuid.UUID] = None
    subscription_id: Optional[uuid.UUID] = None
    description: str = Field(..., min_length=1)
    # HSN/SAC; defaults to the offering's, then to the tax category's classification.
    sac_code: Optional[str] = Field(None, max_length=20)
    quantity: float = Field(1.0, gt=0)
    unit_price: Money
    # The tax category (tax configuration). Without one: the offering's, then a category
    # charging `gst_rate` (older clients), then the organization's default category.
    tax_category_code: Optional[str] = Field(None, max_length=100)
    gst_rate: Optional[float] = Field(None, ge=0, le=100)
    discount: Optional[Money] = None


class InvoiceDraftCreate(BaseModel):
    # proforma: a bill to be paid before the tax invoice, numbered in its own series and kept out
    # of GST, receivables and revenue; converted into a tax invoice later.
    doc_type: Literal["tax_invoice", "proforma"] = "tax_invoice"
    client_id: uuid.UUID
    contract_id: Optional[uuid.UUID] = None
    tax_registration_id: Optional[uuid.UUID] = None
    due_date: Optional[date] = None
    lines: List[InvoiceLineInput] = Field(..., min_length=1)
    notes: Optional[str] = None
    # The customer's purchase order / work order. Sending either field sets both (an omitted one is
    # empty); sending neither copies the contract's.
    customer_po_number: Optional[CustomerPoNumber] = None
    customer_po_date: Optional[date] = None


class InvoiceUpdate(BaseModel):
    """What can change on a draft (B4): the customer's PO fields; `null` clears one."""

    model_config = ConfigDict(extra="forbid")

    customer_po_number: Optional[CustomerPoNumber] = None
    customer_po_date: Optional[date] = None

    @model_validator(mode="after")
    def _something_to_change(self) -> "InvoiceUpdate":
        if not self.model_fields_set:
            raise ValueError("Send customer_po_number or customer_po_date")
        return self


class InvoiceIssue(BaseModel):
    # Back-dating support: when omitted, the invoice is issued today.
    issue_date: Optional[PastDate] = None


class CreditNoteCreate(BaseModel):
    reason: Literal["price_correction", "service_deficiency", "cancellation", "return", "other"]
    # Without lines the whole invoice is reversed, copying its taxes exactly.
    lines: Optional[List[InvoiceLineInput]] = None
    note: Optional[str] = None
    # Needed to pass a legal deadline, when the organization allows it (finance settings).
    override_reason: Optional[str] = Field(None, min_length=3, max_length=1000)


class DebitNoteCreate(BaseModel):
    reason: Literal["price_correction", "additional_charges", "other"]
    lines: List[InvoiceLineInput] = Field(..., min_length=1)
    note: Optional[str] = None


class WriteOffCreate(BaseModel):
    amount: Money
    reason: str = Field(..., min_length=3, max_length=1000)
    written_off_on: Optional[PastDate] = None


class InvoiceLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    line_no: int
    subscription_id: Optional[uuid.UUID] = None
    description: str
    sac_code: Optional[str] = None
    quantity: float
    unit_price: Money
    discount: Money
    taxable_value: Money
    gst_rate: float
    cgst: Money
    sgst: Money
    igst: Money
    line_total: Money
    tax_category_code: Optional[str] = None
    taxes: List[LineTax] = []


class InvoiceTotals(BaseModel):
    taxable_total: Money
    # cgst/sgst/igst: kept for older clients; `taxes` lists every component (UTGST, cess, VAT...).
    cgst_total: Money
    sgst_total: Money
    igst_total: Money
    grand_total: Money
    taxes: List[TaxAmount] = []
    tax_total: Optional[Money] = None
    round_off: Optional[Money] = None


class InvoiceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_no: Optional[str] = None
    doc_type: Literal["tax_invoice", "credit_note", "debit_note", "proforma"]
    # A proforma is draft, sent, converted (into a tax invoice) or cancelled.
    status: Literal[
        "draft", "pending_approval", "issued", "partially_paid", "paid", "overdue", "cancelled", "written_off",
        "sent", "converted",
    ]
    client: ClientRef
    contract_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    # The service period an ongoing fee's invoice bills.
    service_period_start: Optional[date] = None
    service_period_end: Optional[date] = None
    original_invoice_id: Optional[uuid.UUID] = None
    issue_date: Optional[date] = None
    due_date: Optional[date] = None
    supplier_gstin: str
    recipient_gstin: Optional[str] = None
    place_of_supply: str
    currency: str = "INR"
    lines: List[InvoiceLineResponse]
    totals: InvoiceTotals
    amount_settled: Money
    balance_due: Money
    e_invoice: Optional[dict] = None
    pdf_document_id: Optional[uuid.UUID] = None
    client_snapshot: Optional[dict] = None
    version: int
    # --- Tax engine
    tax_registration_id: Optional[uuid.UUID] = None
    supplier_snapshot: Optional[dict] = None
    supply_type: Optional[str] = None
    tax_point_date: Optional[date] = None
    tax_notes: List[str] = []
    withholding: List[WithholdingPreview] = []
    # What the customer is expected to pay in cash: total less expected TDS.
    net_receivable: Optional[Money] = None
    credited_amount: Optional[Money] = None
    written_off_amount: Optional[Money] = None
    schedule_line_id: Optional[uuid.UUID] = None
    note_reason: Optional[str] = None
    deadlines: List[DeadlineInfo] = []
    # Proformas: when it went to the customer, and the tax invoice it became (that one points back).
    sent_at: Optional[datetime] = None
    converted_to_id: Optional[uuid.UUID] = None
    converted_from_id: Optional[uuid.UUID] = None
    customer_po_number: Optional[str] = None
    customer_po_date: Optional[date] = None
    # The entries it posted to the accounts (filled on a single document's read).
    ledger_entries: List[LedgerEntryRef] = []


class DownloadUrl(BaseModel):
    url: str
    expires_at: datetime
    file_name: str
