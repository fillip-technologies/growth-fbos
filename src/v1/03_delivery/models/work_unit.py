import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, func, Integer, JSON, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class WorkUnit(Base):
    """
    Universal Work Unit: Central entity representing any executable piece of work
    (project, track, retainer, milestone-based work, internal initiative).
    Supports hierarchy, vertical taxonomy, contract linkage, and schedule tracking.
    """

    __tablename__ = "work_units"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_work_units_org_code"),
        UniqueConstraint("organization_id", "external_ref", name="uq_work_units_org_external_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    # Self-reference for hierarchical parent-child structures (e.g., Program -> Project -> Sub-project)
    parent_work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    objective: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Template and type linkage
    work_unit_type_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_unit_types.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    template_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_template_versions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The template version installed on it (T4/T5): its milestones, stage boards and tasks.
    installed_template_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_template_versions.id", ondelete="SET NULL"), nullable=True
    )
    template_installed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    template_installed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # Waiting for its team head to install a template (T6): set when it is made from a template
    # to install, or handed over to another team before it has a plan.
    setup_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Cross-service references (no foreign key constraints across microservices)
    vertical_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    owning_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    scope_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    client_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    contract_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # The associate company (another organization of the client) doing this work for us: what we
    # pay them is its "subcontract" cost entries. The CEO Command Center's "business from associates".
    partner_organization_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    deal_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    manager_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    # Schedule and execution state
    planned_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    planned_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    actual_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    actual_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="draft", index=True)
    priority: Mapped[str] = mapped_column(String(50), nullable=False, default="medium")
    billable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    # What the customer agreed to pay, before GST, in `currency`, and the GST % on it. Only people
    # holding `insight.project_profit.read` see or change them (services/project_price.py).
    agreed_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    agreed_gst_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2), nullable=True)
    progress_pct: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False, default=0.00)
    health: Mapped[str] = mapped_column(String(50), nullable=False, default="green")

    # Custom attributes conforming to vertical JSON schema
    attributes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class WorkUnitPeriod(Base):
    """
    One calendar month of an ongoing project (a retainer, services/ongoing.py), opened by the
    worker's scan (services/periods.py) or by the first task a rule makes in that month. Tasks its
    rules make in the month belong to it (`tasks.period_id`). After the month it is closed: its
    tasks still open stay open and count as missed for it, and as carried over into the next.
    The first and last months are cut to the project's start and end.
    """

    __tablename__ = "work_unit_periods"
    __table_args__ = (UniqueConstraint("work_unit_id", "month", name="uq_work_unit_periods_unit_month"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The first day of its calendar month: which month it is.
    month: Mapped[date] = mapped_column(Date, nullable=False)
    starts_on: Mapped[date] = mapped_column(Date, nullable=False)
    ends_on: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", server_default="open", index=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False
    )


class WorkUnitService(Base):
    """
    Catalog of commercial services / offerings delivered by this work unit.
    Links delivery back to commercial offerings and contract line items.
    """

    __tablename__ = "work_unit_services"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False, index=True
    )
    offering_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    contract_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class WorkUnitMember(Base):
    """
    Team member staffing / staffing allocation on a work unit.
    """

    __tablename__ = "work_unit_members"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    member_role: Mapped[str] = mapped_column(String(100), nullable=False)
    allocation_pct: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False, default=100.00)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
