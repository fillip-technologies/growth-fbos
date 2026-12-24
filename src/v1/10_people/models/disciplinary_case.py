"""Disciplinary cases: reporting an incident, asking for an explanation, replying, deciding and withdrawing."""

import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class DisciplinaryCase(Base):
    """
    One disciplinary case for one employee.

    Lifecycle: reported -> awaiting_reply -> replied -> decided, or withdrawn from any stage.
    Expiry is computed from `warning_issued_at` and `active_until`, never stored.
    """

    __tablename__ = "disciplinary_cases"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_disciplinary_cases_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    category: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    incident_date: Mapped[date] = mapped_column(Date, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    internal_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="reported", index=True)
    reported_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)

    reply_due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notice_issued_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    notice_issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    reply_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    replied_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reply_recorded_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)

    decision: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    decision_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    active_months: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    warning_issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    active_until: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)

    withdrawn_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    withdraw_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
