"""
Appraisals: a cycle (a named review period with its own dates), one appraisal per person in it, and the
lines each person is rated on.

A line is a duty from the person's job description (weighted as the job description weights it) or one
of their approved KPI targets (equal weights). The cycle says how the two parts share the score. Lines
are copied when the cycle opens, so later edits to a job description or a target change no appraisal.

An appraisal moves through its steps in People (not Control): the employee rates themselves, their
manager rates them, the head of their unit reviews, then HR finishes it. Ratings are 1 to 5.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

# Cycle statuses
CYCLE_DRAFT, CYCLE_OPEN, CYCLE_CLOSED = "draft", "open", "closed"
# Appraisal stages, in order; `done` and `cancelled` end it.
SELF, MANAGER, REVIEW, HR, DONE, CANCELLED = "self", "manager", "review", "hr", "done", "cancelled"
STAGES = (SELF, MANAGER, REVIEW, HR)
# Line kinds
DUTY, KPI = "duty", "kpi"


class AppraisalCycle(Base):
    __tablename__ = "appraisal_cycles"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # The period whose work is reviewed.
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    # When each step is due.
    self_due: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    manager_due: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    review_due: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    final_due: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # The duties' share of the score; KPIs have the rest.
    duties_weight_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("60"))
    # Who is in it: the active people whose home unit is one of these; empty = every active person.
    unit_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=CYCLE_DRAFT, index=True)
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Appraisal(Base):
    """One person's review in one cycle. Who reviews is fixed when the cycle opens."""

    __tablename__ = "appraisals"
    __table_args__ = (UniqueConstraint("cycle_id", "worker_id", name="uq_appraisals_cycle_worker"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    cycle_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("appraisal_cycles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The employee's login (none: the self step is skipped), their unit and job then.
    employee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    job_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    job_description_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # Who rates them (the manager's login) and who reviews second (the head of their unit), when known.
    manager_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    reviewer_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    stage: Mapped[str] = mapped_column(String(20), nullable=False, default=SELF, index=True)
    self_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    manager_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    review_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    hr_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    self_submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    manager_submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # The weighted score of the manager's ratings (1–5), and the rating it rounds to.
    score: Mapped[Optional[Decimal]] = mapped_column(Numeric(4, 2), nullable=True)
    computed_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # HR's calibrated rating, when it differs, with the reason; otherwise the computed one stands.
    final_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    calibration_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # What the finished appraisal led to (AP5). `compensation_revision_id` holds the salary revision's role
    # change (the request others approve; the revision itself is recorded when it is applied). The API calls
    # it `salary_change_id`.
    compensation_revision_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    bonus_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AppraisalLine(Base):
    """One thing the person is rated on, copied from their job description or a KPI target."""

    __tablename__ = "appraisal_lines"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    appraisal_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("appraisals.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # duty, kpi
    # The JD responsibility id, or the KPI code; the KPI target's id for KPI lines.
    source_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    kpi_target_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    area: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    measure: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    target: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The line's weight inside its part (duties or KPIs).
    weight: Mapped[Decimal] = mapped_column(Numeric(7, 2), nullable=False, default=Decimal("1"))
    self_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    self_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    manager_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    manager_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
