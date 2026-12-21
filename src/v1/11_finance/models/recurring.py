"""
Subscriptions (selling) and recurring bills (buying) for Money's recurring engine
(Money plan phase 5, step 5.1).

No foreign keys to Revenue tables: `customer_id` points to Money's `customers` copy and
`vendor_id` to Money's `vendors` table. `contract_id` and `offering_id` are cross-service ids.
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
    JSON,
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


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("ix_subscriptions_org_status", "organization_id", "status"),
        Index("ix_subscriptions_org_renewal", "organization_id", "renewal_date"),
        Index("ix_subscriptions_org_next_bill", "organization_id", "next_bill_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("customers.id"), nullable=False, index=True)
    # manual | client_service | contract_term
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual", server_default="manual")
    contract_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    vendor_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, ForeignKey("vendors.id"), nullable=True, index=True)
    category: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    reference_no: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # us | client | third_party
    managed_by: Mapped[str] = mapped_column(String(20), nullable=False, default="us", server_default="us")
    # invoice | contract | none (contract = Revenue bills it; none = tracked only)
    billing: Mapped[str] = mapped_column(String(20), nullable=False, default="invoice", server_default="invoice")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    # month | quarter | half_year | year | other | one_time
    period: Mapped[str] = mapped_column(String(20), nullable=False, default="month", server_default="month")
    # advance | arrears
    bill_timing: Mapped[str] = mapped_column(String(20), nullable=False, default="advance", server_default="advance")
    prorate_first_period: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    next_bill_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    billed_through: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    renewal_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    auto_renew: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    reminder_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    renewal_reminded_for: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    uplift_percent: Mapped[Decimal] = mapped_column(
        Numeric(7, 4), nullable=False, default=Decimal("0.0000"), server_default="0.0000"
    )
    minimum_term_periods: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    notice_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Expected cost when no recurring bill is linked (copied from client_services.cost).
    cost_amount: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    cost_period: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # active | paused | cancelled | expired
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    attributes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class SubscriptionItem(Base):
    __tablename__ = "subscription_items"
    __table_args__ = (Index("ix_subscription_items_sub", "subscription_id", "line_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    offering_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    hsn_sac: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("1.000"))
    unit_price: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    tax_category_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)


class SubscriptionPeriod(Base):
    __tablename__ = "subscription_periods"
    __table_args__ = (
        UniqueConstraint("subscription_id", "period_start", name="uq_subscription_periods_sub_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("subscriptions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # invoiced | skipped | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="invoiced", server_default="invoiced")
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class SubscriptionCharge(Base):
    __tablename__ = "subscription_charges"
    __table_args__ = (Index("ix_subscription_charges_sub", "subscription_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    offering_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("1.000"))
    unit_price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    tax_category_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    period_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("subscription_periods.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class RecurringBill(Base):
    __tablename__ = "recurring_bills"
    __table_args__ = (
        Index("ix_recurring_bills_org_status", "organization_id", "status"),
        Index("ix_recurring_bills_org_next_bill", "organization_id", "next_bill_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("vendors.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default="INR")
    # month | quarter | half_year | year | other | one_time
    period: Mapped[str] = mapped_column(String(20), nullable=False, default="month", server_default="month")
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    next_bill_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    due_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    paid_from_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # active | paused | ended
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )


class RecurringBillLine(Base):
    __tablename__ = "recurring_bill_lines"
    __table_args__ = (Index("ix_recurring_bill_lines_rb", "recurring_bill_id", "line_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    recurring_bill_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("recurring_bills.id", ondelete="CASCADE"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    expense_category_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    hsn_sac: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("1.000"))
    unit_price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    tax_category_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    itc_claimable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    subscription_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("subscriptions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)


class RecurringBillRun(Base):
    __tablename__ = "recurring_bill_runs"
    __table_args__ = (
        UniqueConstraint("recurring_bill_id", "period_start", name="uq_recurring_bill_runs_rb_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    recurring_bill_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("recurring_bills.id", ondelete="CASCADE"), nullable=False, index=True
    )
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    bill_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # created | skipped | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="created", server_default="created")
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
