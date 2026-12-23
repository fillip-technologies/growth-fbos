"""Razorpay Payment Links attached to open invoices (Money plan phase 7, step 7.4)."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

MONEY = Numeric(14, 2)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class PaymentLink(Base):
    """One active link per open invoice; replaced when the amount payable changes."""

    __tablename__ = "payment_links"
    __table_args__ = (
        Index("ix_payment_links_org_invoice_status", "organization_id", "invoice_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("invoices.id"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(30), nullable=False, default="razorpay")
    provider_link_id: Mapped[str] = mapped_column(String(120), nullable=False, unique=True, index=True)
    short_url: Mapped[str] = mapped_column(String(500), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    # active | paid | cancelled | expired
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="active")
    reference_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cancel_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
