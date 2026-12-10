import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import Date, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    # Set in Python too: MySQL (local dev) has no INSERT..RETURNING, so a server-only default
    # would be lazily loaded after the insert and fail under asyncio (MissingGreenlet).
    return datetime.now(timezone.utc)


class DevSprint(Base):
    """Software delivery iteration (sprint) optionally attached to a Delivery project (M7)."""

    __tablename__ = "dev_sprints"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    goal: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    # planned | active | completed | cancelled
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="planned", index=True)
    velocity_points: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)


class DevRequirement(Base):
    """Product requirement, story, bug, or chore in the engineering backlog with sprint & PR link (M7)."""

    __tablename__ = "dev_requirements"
    __table_args__ = (
        UniqueConstraint("organization_id", "req_key", name="uq_dev_requirements_org_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sprint_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("dev_sprints.id", ondelete="SET NULL"), nullable=True, index=True
    )
    req_key: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # requirement | story | bug | chore
    item_type: Mapped[str] = mapped_column(String(30), nullable=False, default="requirement")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    acceptance_criteria: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="medium")
    story_points: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    pr_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    pr_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)  # open | merged | closed
    # backlog | ready | in_progress | in_review | done | cancelled
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="backlog", index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)


class DevRelease(Base):
    """Software release candidate or deployment to an environment (`dev|staging|uat|production`) with PR links (M7)."""

    __tablename__ = "dev_releases"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sprint_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("dev_sprints.id", ondelete="SET NULL"), nullable=True, index=True
    )
    version_tag: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    environment: Mapped[str] = mapped_column(String(30), nullable=False, default="staging", index=True)
    release_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pr_links: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # draft | candidate | released | rolled_back | cancelled
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    deployed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    deployed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
