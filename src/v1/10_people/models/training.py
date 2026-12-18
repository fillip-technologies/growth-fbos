"""
Training: course catalogue, scheduled sessions, employee enrolments with certificates,
and training needs (from appraisals, managers, HR, job requirements, or the person).
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import Date, DateTime, ForeignKey, Integer, JSON, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

COURSE_CATEGORIES = ("technical", "soft_skills", "compliance", "security", "onboarding", "leadership", "other")
COURSE_DELIVERIES = ("classroom", "online", "on_the_job", "external")
COURSE_ACTIVE, COURSE_RETIRED = "active", "retired"

SESSION_PLANNED, SESSION_OPEN, SESSION_IN_PROGRESS, SESSION_COMPLETED, SESSION_CANCELLED = (
    "planned",
    "open",
    "in_progress",
    "completed",
    "cancelled",
)

ENROLL_NOMINATED, ENROLL_ENROLLED, ENROLL_ATTENDED, ENROLL_COMPLETED, ENROLL_FAILED, ENROLL_NO_SHOW, ENROLL_CANCELLED = (
    "nominated",
    "enrolled",
    "attended",
    "completed",
    "failed",
    "no_show",
    "cancelled",
)
ENROLL_SOURCES = ("self", "manager", "hr", "need")

NEED_PRIORITIES = ("low", "medium", "high")
NEED_SOURCES = ("appraisal", "manager", "self", "hr", "job_requirement")
NEED_OPEN, NEED_PLANNED, NEED_DONE, NEED_DROPPED = "open", "planned", "done", "dropped"


class TrainingCourse(Base):
    """A reusable training course in the company's catalogue."""

    __tablename__ = "training_courses"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_training_courses_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    delivery: Mapped[str] = mapped_column(String(30), nullable=False)
    provider: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    duration_hours: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    # Certificate lifetime in months; null means the certificate never expires.
    validity_months: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Skill codes from Management that this course builds (hint only; never updates levels automatically).
    skill_codes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    link_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=COURSE_ACTIVE, index=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class TrainingSession(Base):
    """A scheduled run of a training course."""

    __tablename__ = "training_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    course_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("training_courses.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    trainer_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    trainer_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    capacity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Units allowed to enrol; empty list means open to everyone in the organization.
    unit_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=SESSION_PLANNED, index=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancellation_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class TrainingNeed(Base):
    """A recorded training need for an employee, linked to a course or free-text topic."""

    __tablename__ = "training_needs"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    course_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("training_courses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    topic: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="medium", index=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    appraisal_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("appraisals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    raised_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=NEED_OPEN, index=True)
    # Stored without an FK to training_enrollments to avoid a circular dependency with need_id.
    closed_by_enrollment_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    closed_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    due_by: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class TrainingEnrollment(Base):
    """One employee's enrolment, attendance, result, feedback, and certificate for one session."""

    __tablename__ = "training_enrollments"
    __table_args__ = (UniqueConstraint("session_id", "worker_id", name="uq_training_enrollments_session_worker"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("training_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    need_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("training_needs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    nominated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    feedback_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    feedback_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    certificate_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    certificate_issued_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    certificate_expires_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    certificate_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
