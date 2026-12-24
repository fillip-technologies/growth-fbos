"""
Job descriptions: what a designation (job profile) is for, what its holder does and what they need.

A job description is kept as versions. A published version never changes: editing makes a new draft,
so "what was this person's job description when they started?" always has an answer. One version per
designation is published at a time; the one before it is retired.
"""

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

DRAFT, PUBLISHED, RETIRED = "draft", "published", "retired"


class JobDescription(Base):
    __tablename__ = "job_descriptions"
    __table_args__ = (UniqueConstraint("job_profile_id", "version", name="uq_job_descriptions_profile_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    job_profile_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("job_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=DRAFT, index=True)
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # [{"id", "area", "text", "frequency", "weight_pct", "measure", "target"}]; ids stay the same across versions.
    responsibilities: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # [{"kind", "text", "years", "required"}]
    requirements: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    reports_to_job_profile_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("job_profiles.id", ondelete="SET NULL"), nullable=True
    )
    working_conditions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    change_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Set on publishing: the people holding the designation are asked to accept this version again.
    needs_reacceptance: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class CompanyJobDescriptionTemplate(Base):
    """
    A company's own reusable job description: a starting point for drafts, kept apart from any designation.
    The built-in starter templates live in code (services/job_description_templates.py); these are the
    ones a company writes, copies from a starter or saves from a published job description.
    """

    __tablename__ = "job_description_templates"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    job_family: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    job_level: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    responsibilities: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    requirements: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    working_conditions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class JobDescriptionAcknowledgement(Base):
    """An employee has read and accepted one version of their job description."""

    __tablename__ = "job_description_acknowledgements"
    __table_args__ = (UniqueConstraint("worker_id", "job_description_id", name="uq_jd_acks_worker_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_description_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("job_descriptions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_profile_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PeopleSettings(Base):
    """
    A company's People switches. Job descriptions are off until the company turns them on: HR can
    prepare them meanwhile, but nothing reaches employees.
    """

    __tablename__ = "people_settings"

    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True)
    job_descriptions_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    job_description_acceptance: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    warning_active_months: Mapped[int] = mapped_column(Integer, nullable=False, default=12, server_default="12")
    verification_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
