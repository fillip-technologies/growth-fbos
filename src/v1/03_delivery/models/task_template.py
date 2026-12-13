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
    Recurrence schedule generator (RRULE and/or RDATE list) that periodically spawns tasks from
    either a checklist template (`template_id`) or a direct task blueprint (`blueprint`). The worker
    creates one at each occurrence (services/recurring.py), or on task completion in `after_done` mode.
    """

    __tablename__ = "recurring_task_rules"
    # MySQL allows many NULLs in a unique index, so rules without a source don't clash.
    __table_args__ = (UniqueConstraint("organization_id", "source_key", name="uq_recurring_task_rules_org_source_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    template_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("task_templates.id", ondelete="CASCADE"), nullable=True, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    subject_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    owning_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    rrule: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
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
    # W2/RW-1 (added by `a1b2c3d4e5f1`): direct task blueprint, custom dates, non-working-day move policy,
    # completion-triggered mode (`schedule` | `after_done`), org-structure assignee rule (W6), and creator.
    blueprint: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    assignee_rule: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    on_non_working_day: Mapped[str] = mapped_column(
        String(20), nullable=False, default="move_next", server_default="move_next"
    )
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="schedule", server_default="schedule")
    rdates: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # S-3: where an automatic rule came from, e.g. a project template's repeating task; null for a
    # rule someone made by hand. `source_key` (unique per organization) makes each one once;
    # `source_label` names the source when the rule was made, for display ("From template: ...").
    source_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    source_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    source_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # A rule made from a template's repeating task (retainer plan A6): the milestone and stage
    # column its tasks are put in, at the end of the column. Null: its tasks are on no board.
    milestone_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("milestones.id", ondelete="SET NULL"), nullable=True, index=True
    )
    board_column_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("board_columns.id", ondelete="SET NULL"), nullable=True
    )
    # Optimistic concurrency for edits (If-Match).
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
