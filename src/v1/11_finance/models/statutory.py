"""Statutory payments: TDS (challan 281), PF, ESI, professional tax and GST (PMT-06) (Money plan step 4.9, P4-n)."""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import Date, DateTime, Index, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

MONEY = Numeric(14, 2)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class StatutoryPayment(Base):
    __tablename__ = "statutory_payments"
    __table_args__ = (
        Index("ix_statutory_payments_org_date", "organization_id", "payment_date"),
        Index("ix_statutory_payments_org_kind", "organization_id", "kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    # tds | pf | esi | pt | gst
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    tds_section: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    period_month: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    challan_no: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    bsr_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    paid_from_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    interest: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    late_fee: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    total_paid: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
