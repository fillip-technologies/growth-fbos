import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, func, Numeric, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Payment(Base):
    """
    Inbound payment from a client.
    client_id references commercial.clients — no DB FK.
    recorded_by references identity.users — no DB FK.
    unapplied_amount tracks how much is yet to be allocated to invoices.
    """

    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("organization_id", "receipt_no", name="uq_payments_org_receipt_no"),
        UniqueConstraint("organization_id", "gateway", "gateway_payment_id", name="uq_payments_org_gateway_payment_id"),
        UniqueConstraint("organization_id", "external_ref", name="uq_payments_org_external_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    client_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    receipt_no: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    method: Mapped[str] = mapped_column(String(50), nullable=False)           # bank_transfer / upi / cheque / card
    gateway: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    gateway_payment_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    bank_reference: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    charges: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    # Legacy: TDS reported for the whole payment rather than per invoice (allocations carry
    # their own). It is added to the money the payment can allocate, as before.
    tds_amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    unapplied_amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    # The bank or cash ledger account the money came into; None: the organization's default (P1-e).
    received_in_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # The project (one of this customer's, kept by Delivery: no DB FK) the money was received for.
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # The payment's number in the earlier system (set by the payment import): one payment per reference.
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # Dated before the books start date: counts on its customer and project, but posts nothing, is
    # never allocated and stays out of the books, statements and bank matching. Worked out on the server.
    history_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="pending", index=True)
    recorded_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    # Not part of the documented Payment response body, but allocatePayment
    # requires If-Match per the spec, so the record still needs a version to
    # back the ETag.
    version: Mapped[int] = mapped_column(nullable=False, default=1)


class PaymentAllocation(Base):
    """Links a payment to an invoice for the allocated amount."""

    __tablename__ = "payment_allocations"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("payments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("invoices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # Cash from the payment applied to the invoice.
    amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    # What the customer withheld for this invoice; it settles the invoice too, but no cash moved.
    tds_amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    tds_section_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    gst_tds_amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False, default=0)
    allocated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now(), nullable=False)


class Refund(Base):
    """Refund issued against a payment, tracked with the gateway refund reference."""

    __tablename__ = "refunds"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    amount: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gateway_refund_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
