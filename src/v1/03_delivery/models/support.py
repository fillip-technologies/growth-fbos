import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, false, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    # Set in Python too: MySQL (local dev) has no INSERT..RETURNING, so a server-only default
    # would be lazily loaded after the insert and fail under asyncio (MissingGreenlet).
    return datetime.now(timezone.utc)


class SupportSlaPolicy(Base):
    """Per-organization response & resolution SLA hours by ticket priority (M6)."""

    __tablename__ = "support_sla_policies"
    __table_args__ = (
        UniqueConstraint("organization_id", "priority", name="uq_support_sla_org_priority"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(20), nullable=False)  # critical | high | medium | low
    response_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    resolution_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    escalate_to_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)


class SupportTicket(Base):
    """Customer support desk ticket in Delivery next to SLA alerts; links Fixly visit by id only (G14)."""

    __tablename__ = "support_tickets"
    __table_args__ = (
        UniqueConstraint("organization_id", "ticket_no", name="uq_support_tickets_org_no"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    ticket_no: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    client_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    contact_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Linked to Fixly service visits by ID only (no Fixly data copied per G14).
    fixly_visit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # Linked AMC id (from Revenue, no cross-service FK) and its cached coverage snapshot.
    amc_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    amc_no: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    amc_covered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    amc_over_limit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    amc_usage_kind: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    assigned_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    requester_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    category: Mapped[str] = mapped_column(String(50), nullable=False, default="general")
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="medium", index=True)
    # open | acknowledged | in_progress | waiting_customer | resolved | verified | closed | reopened
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open", index=True)

    sla_response_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sla_resolution_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_by_customer_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_by_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    escalation_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    escalated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    csat_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    csat_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)


class SupportTicketComment(Base):
    """Reply or internal agent note on a support ticket."""

    __tablename__ = "support_ticket_comments"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    author_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    is_internal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
