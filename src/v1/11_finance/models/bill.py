"""
Bills (vendor invoices) and bill lines (Money plan phase 4, steps 4.5–4.7).

Tax lines are frozen in `document_tax_lines` with `document_type = "bill"`.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

MONEY = Numeric(14, 2)
QTY = Numeric(14, 3)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BillCounter(Base):
    __tablename__ = "bill_counters"
    __table_args__ = (UniqueConstraint("organization_id", "fiscal_year", name="uq_bill_counters_org_fy"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    fiscal_year: Mapped[str] = mapped_column(String(20), nullable=False)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class VendorCreditCounter(Base):
    __tablename__ = "vendor_credit_counters"
    __table_args__ = (UniqueConstraint("organization_id", "fiscal_year", name="uq_vendor_credit_counters_org_fy"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    fiscal_year: Mapped[str] = mapped_column(String(20), nullable=False)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Bill(Base):
    __tablename__ = "bills"
    __table_args__ = (
        UniqueConstraint("organization_id", "bill_no", name="uq_bills_org_no"),
        Index("ix_bills_org_vendor", "organization_id", "vendor_id"),
        Index("ix_bills_org_status_due", "organization_id", "status", "due_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("vendors.id"), nullable=False, index=True)
    bill_no: Mapped[str] = mapped_column(String(60), nullable=False)
    vendor_invoice_no: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    bill_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    place_of_supply: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    reverse_charge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")

    subtotal: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    discount_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    taxable_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    cgst_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    sgst_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    igst_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    tax_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    rcm_tax_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    grand_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))

    tds_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    tds_section: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    tds_rate: Mapped[Decimal] = mapped_column(Numeric(7, 4), nullable=False, default=Decimal("0.0000"))
    tds_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    tds_threshold_hint: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # What is owed to the vendor (grand_total - tds_amount; RCM GST is not owed to the vendor).
    net_payable: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    paid_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    credit_applied: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    balance_due: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))

    # draft | awaiting_approval | open | partially_paid | paid | void | rejected
    status: Mapped[str] = mapped_column(String(25), nullable=False, default="draft", index=True)
    msme_warning: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")

    # Approval fields (Control subject finance.bill, P4-o)
    approval_request_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    approval_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class BillLine(Base):
    __tablename__ = "bill_lines"
    __table_args__ = (Index("ix_bill_lines_bill", "bill_id", "line_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    bill_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("bills.id", ondelete="CASCADE"), nullable=False)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # expense | asset
    line_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="expense")
    ledger_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    expense_category_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    hsn_sac: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("1.000"))
    unit_price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    discount_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    tax_category_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    itc_claimable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    subscription_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    taxable_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    cgst_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    sgst_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    igst_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    tax_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    line_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))


class VendorPayment(Base):
    __tablename__ = "vendor_payments"
    __table_args__ = (
        Index("ix_vendor_payments_org_vendor", "organization_id", "vendor_id"),
        Index("ix_vendor_payments_org_date", "organization_id", "payment_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("vendors.id"), nullable=False, index=True)
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    paid_from_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    allocated_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    unallocated_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    # The amount that was unallocated when the payment was first posted (kept so advance applications stay balanced).
    initial_advance_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    mode: Mapped[str] = mapped_column(String(30), nullable=False, default="bank_transfer")
    reference: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VendorPaymentAllocation(Base):
    __tablename__ = "vendor_payment_allocations"
    __table_args__ = (
        Index("ix_vpa_payment", "payment_id"),
        Index("ix_vpa_bill", "bill_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    payment_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("vendor_payments.id", ondelete="CASCADE"), nullable=False)
    bill_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("bills.id"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    # True when allocated after payment creation (posts `applied:<bill_id>` Dr payables / Cr vendor_advances).
    is_advance_application: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    applied_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VendorCredit(Base):
    __tablename__ = "vendor_credits"
    __table_args__ = (
        Index("ix_vendor_credits_org_vendor", "organization_id", "vendor_id"),
        Index("ix_vendor_credits_org_date", "organization_id", "credit_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("vendors.id"), nullable=False, index=True)
    credit_no: Mapped[str] = mapped_column(String(60), nullable=False)
    vendor_note_no: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    credit_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    taxable_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    cgst_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    sgst_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    igst_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    tax_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    grand_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    applied_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    refunded_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    unapplied_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VendorCreditLine(Base):
    __tablename__ = "vendor_credit_lines"
    __table_args__ = (Index("ix_vcl_credit", "vendor_credit_id", "line_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    vendor_credit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("vendor_credits.id", ondelete="CASCADE"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    taxable_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    cgst_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    sgst_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    igst_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    itc_claimable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)


class VendorCreditApplication(Base):
    __tablename__ = "vendor_credit_applications"
    __table_args__ = (
        Index("ix_vca_credit", "vendor_credit_id"),
        Index("ix_vca_bill", "bill_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    vendor_credit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("vendor_credits.id", ondelete="CASCADE"), nullable=False
    )
    bill_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("bills.id"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    applied_on: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
