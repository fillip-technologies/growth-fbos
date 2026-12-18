import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, JSON, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class WorkUnitStakeholder(Base):
    """Internal FBOS user or external contact who is a stakeholder on a project."""

    __tablename__ = "work_unit_stakeholders"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # Cross-service reference to Revenue's client_contacts.id (no DB FK across services).
    client_contact_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    organisation: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    role: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    influence: Mapped[str] = mapped_column(String(20), nullable=False, default="medium", server_default="medium")
    interest: Mapped[str] = mapped_column(String(20), nullable=False, default="medium", server_default="medium")
    how_to_keep_informed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cadence: Mapped[str] = mapped_column(String(30), nullable=False, default="monthly", server_default="monthly")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class WorkUnitLesson(Base):
    """Lesson learned captured during or at closure of a project."""

    __tablename__ = "work_unit_lessons"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    what_happened: Mapped[str] = mapped_column(Text, nullable=False)
    what_to_do_next_time: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(30), nullable=False, default="other", server_default="other", index=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="went_well", server_default="went_well", index=True)
    tags: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    author_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )
