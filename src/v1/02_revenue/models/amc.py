import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, false, func, true
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class AmcSettingsItem(Base):
    """Per-organization configurable building blocks for AMC plans (coverage types, entitlement kinds, exclusions)."""

    __tablename__ = "amc_settings_items"
    __table_args__ = (
        UniqueConstraint("organization_id", "list_name", "key", name="uq_amc_settings_org_list_key"),
        Index("ix_amc_settings_org_list", "organization_id", "list_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    list_name: Mapped[str] = mapped_column(String(30), nullable=False)
    key: Mapped[str] = mapped_column(String(50), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    unit: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    counted_by: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class AmcPlan(Base):
    """AMC plan catalogue entry belonging to an organization."""

    __tablename__ = "amc_plans"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_amc_plans_org_code"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    billed_as_offering_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("offerings.id", ondelete="RESTRICT"), nullable=False
    )
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    attributes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class AmcPlanVersion(Base):
    """Immutable snapshot of an AMC plan's terms at a given version number."""

    __tablename__ = "amc_plan_versions"
    __table_args__ = (
        UniqueConstraint("plan_id", "version_no", name="uq_amc_plan_versions_plan_ver"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("amc_plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    terms: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )


class OfferingAmcOption(Base):
    """AMC plans that can be offered at onboarding when a specific product/service offering is sold."""

    __tablename__ = "offering_amc_options"
    __table_args__ = (
        UniqueConstraint("offering_id", "amc_plan_id", name="uq_offering_amc_options_off_plan"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    offering_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("offerings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amc_plan_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("amc_plans.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Amc(Base):
    """Customer Annual Maintenance Contract linked to its own AMC contract and optionally to the sale contract."""

    __tablename__ = "amcs"
    __table_args__ = (
        UniqueConstraint("organization_id", "amc_no", name="uq_amcs_org_no"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    amc_no: Mapped[str] = mapped_column(String(50), nullable=False)
    client_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    sale_contract_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    quotation_line_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    amc_contract_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("contracts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("amc_plans.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    plan_version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    terms: Mapped[dict] = mapped_column(JSON, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    price: Mapped[float] = mapped_column(Numeric(15, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending_signature", index=True)
    created_at_onboarding: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    previous_amc_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("amcs.id", ondelete="SET NULL"), nullable=True
    )
    renewed_by_amc_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("amcs.id", ondelete="SET NULL"), nullable=True
    )
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    attributes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class AmcDecline(Base):
    """Record of a quotation line where the customer declined an optional AMC at onboarding."""

    __tablename__ = "amc_declines"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    client_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    sale_contract_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    quotation_line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    offering_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("offerings.id", ondelete="RESTRICT"), nullable=False
    )
    declined_on: Mapped[date] = mapped_column(Date, nullable=False)
    declined_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    converted_amc_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("amcs.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )


class AmcCoveredItem(Base):
    """Device, site or generic item covered by a customer's AMC."""

    __tablename__ = "amc_covered_items"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    amc_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("amcs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="item")
    inventory_device_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    serial_no: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    added_on: Mapped[date] = mapped_column(Date, nullable=False)
    removed_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )


class AmcUsageEntry(Base):
    """Usage recorded against a customer's AMC (from support tickets, preventive visits, or manual)."""

    __tablename__ = "amc_usage_entries"
    __table_args__ = (
        UniqueConstraint("amc_id", "source", "source_id", name="uq_amc_usage_source"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    amc_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("amcs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    quantity: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    source_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    used_on: Mapped[date] = mapped_column(Date, nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    billable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    billing_line_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )
