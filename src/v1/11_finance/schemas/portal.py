"""Customer portal (Money plan step 7.6): staff link management and the public pages' data.

Public schemas carry only what the customer may see: no internal ids other than the invoice id the
page needs to ask for a PDF or a pay link, no notes, no tax configuration.
"""
from datetime import date, datetime
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.common import MoneyOut

PortalLinkStatus = Literal["active", "revoked"]


class PortalLinkResponse(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    status: PortalLinkStatus
    # The full link: only while active (a revoked link's is gone for good).
    url: Optional[str] = None
    token_preview: str
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[uuid.UUID] = None
    last_opened_at: Optional[datetime] = None
    open_count: int = 0


class PortalLinkList(BaseModel):
    items: list[PortalLinkResponse] = Field(default_factory=list)


class PortalBalance(BaseModel):
    currency: str
    # What is unpaid on the open invoices.
    outstanding: MoneyOut
    # What the customer is asked to pay now: outstanding less the TDS they are expected to withhold
    # (when the company chases net of TDS).
    amount_to_pay: MoneyOut
    overdue: MoneyOut
    open_invoices: int


class PortalSummary(BaseModel):
    company_name: Optional[str] = None
    customer_name: str
    balances: list[PortalBalance] = Field(default_factory=list)
    can_pay_online: bool
    upi_id: Optional[str] = None
    upi_payee_name: Optional[str] = None


PortalDocType = Literal["tax_invoice", "debit_note", "credit_note"]


class PortalInvoice(BaseModel):
    id: uuid.UUID
    invoice_no: Optional[str] = None
    doc_type: PortalDocType
    issue_date: Optional[date] = None
    due_date: Optional[date] = None
    currency: str
    grand_total: MoneyOut
    balance_due: MoneyOut
    amount_to_pay: MoneyOut
    status: str
    is_overdue: bool
    can_pay_online: bool


class PortalInvoiceList(BaseModel):
    items: list[PortalInvoice] = Field(default_factory=list)
    total: int


class PortalPaymentLink(BaseModel):
    url: str
    amount: MoneyOut
    currency: str
