import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class TaskType(Base):
    """
    Catalog of task categories (e.g. bug, feature, review, maintenance, client_request).
    Defines defaults like review requirements and default time estimates.

    Built-in types (see services/builtins.py) have no organization and are shared by all;
    an organization's own types sit next to them and may not reuse a built-in code.
    """

    __tablename__ = "task_types"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_task_types_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(100), nullable=False)
    requires_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_estimate_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class TaskTemplate(Base):
    """
    Reusable task definition including title template, checklist, and default estimates.
    """

    __tablename__ = "task_templates"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_task_templates_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    task_type_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("task_types.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    title_template: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    checklist: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    estimate_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    default_priority: Mapped[str] = mapped_column(String(50), nullable=False, default="p3")
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class RecurringTaskRule(Base):
    """
    Recurrence schedule generator (RRULE) that periodically spawns tasks from a template: the
    worker creates one at each occurrence (services/recurring.py), moving `next_run_at` on.
    """

    __tablename__ = "recurring_task_rules"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("task_templates.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    subject_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    owning_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    rrule: Mapped[str] = mapped_column(String(255), nullable=False)
    timezone: Mapped[str] = mapped_column(String(100), nullable=False, default="UTC")
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ends_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active", index=True)
    # Where the series begins (the RRULE's DTSTART, so INTERVAL and COUNT keep their place);
    # rules made before it was kept start from their `next_run_at`. Added by `d4b9f2a7c6e1`.
    series_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the worker last created a task from the rule.
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # B9 (added by `e7a1c3f5b9d2`): who does and who checks each task the rule makes, when it is
    # due (days after the occurrence) and its labels. All optional: a rule without them makes
    # tasks as before (the team's policy gives them out, no reviewer, no due date).
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    reviewer_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    due_in_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    labels: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Optimistic concurrency for edits (If-Match).
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
