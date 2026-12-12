import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MeetingSeries(Base):
    """
    Recurring meeting cadence definition with standing defaults for chair, minute-taker, and attendees.
    """

    __tablename__ = "meeting_series"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    frequency: Mapped[str] = mapped_column(String(20), nullable=False)  # weekly | monthly
    interval: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    weekday: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 0=Mon..6=Sun
    day_of_month: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 1..31
    ends_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    default_chair_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    default_minute_taker_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    default_attendees: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class Meeting(Base):
    """
    Scheduled or held meeting record, optionally part of a series and linked to a client or FBOS record.
    """

    __tablename__ = "meetings"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_meetings_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    series_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("meeting_series.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="scheduled", index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    meeting_link: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    chair_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    minute_taker_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    organizer_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    client_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    related_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, index=True)
    related_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancel_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    other_business: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    history_sync: Mapped[str] = mapped_column(String(20), nullable=False, default="none", server_default="none")
    current_minutes_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class MeetingAttendee(Base):
    """
    Internal user or external guest invited to a meeting, with role and attendance status.
    """

    __tablename__ = "meeting_attendees"
    __table_args__ = (
        UniqueConstraint("meeting_id", "user_id", name="uq_meeting_attendees_meeting_user"),
        UniqueConstraint("meeting_id", "external_email", name="uq_meeting_attendees_meeting_email"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    external_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    external_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    external_company: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="member")
    attendance: Mapped[str] = mapped_column(String(20), nullable=False, default="invited")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class MeetingAgendaItem(Base):
    """
    Ordered agenda topic on a meeting, holding its discussion proceedings and series-standing flag.
    """

    __tablename__ = "meeting_agenda_items"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    presenter_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    duration_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    standing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    proceedings: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    carried_from_action_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class MeetingDecision(Base):
    """
    Formal decision recorded during a meeting, optionally linked to an agenda item.
    """

    __tablename__ = "meeting_decisions"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agenda_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("meeting_agenda_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class MeetingActionItem(Base):
    """
    Follow-up task assigned during a meeting, optionally synced to Delivery on minutes approval.
    """

    __tablename__ = "meeting_action_items"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agenda_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("meeting_agenda_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    decision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("meeting_decisions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    owner_attendee_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("meeting_attendees.id", ondelete="SET NULL"), nullable=True, index=True
    )
    due_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    priority: Mapped[str] = mapped_column(String(2), nullable=False, default="p3", server_default="p3")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", server_default="open", index=True)
    closure_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    delivery_task_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    task_sync: Mapped[str] = mapped_column(String(20), nullable=False, default="none", server_default="none")
    task_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    stale_task_link_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class MeetingMinutes(Base):
    """
    Immutable numbered Minutes of Meeting snapshot approved by the meeting chair.
    """

    __tablename__ = "meeting_minutes"
    __table_args__ = (UniqueConstraint("meeting_id", "version", name="uq_meeting_minutes_meeting_version"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    approved_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    reopen_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_to: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )
