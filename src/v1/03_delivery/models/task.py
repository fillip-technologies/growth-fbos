import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, event, false, ForeignKey, func, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Task(Base):
    """
    Team-owned or user-assigned executable task.
    Supports hierarchy, handovers, effort logging, workflow linkage, and review cycles.
    """

    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_tasks_org_code"),
        UniqueConstraint("organization_id", "link_key", name="uq_tasks_org_link_key"),
        # The list, board and queue: someone's own tasks, a team's queue, and work by due date.
        Index("ix_tasks_org_assignee_status", "organization_id", "assignee_user_id", "status"),
        Index("ix_tasks_org_unit_status", "organization_id", "owning_unit_id", "status"),
        Index("ix_tasks_org_status_due", "organization_id", "status", "due_at"),
        # Performance figures: the tasks finished in a period.
        Index("ix_tasks_org_completed", "organization_id", "completed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    # Self-reference for sub-tasks
    parent_task_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)

    # Polymorphic domain context linkage
    subject_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    # Cross-service linkages (work and workflow services)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    workflow_instance_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    stage_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    recurring_rule_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("recurring_task_rules.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # A project task installed from its template (T4, migration `d4f6b8c0e2a3`): its milestone,
    # and its card on that milestone's board (the stage column, and its place there: a rank key,
    # services/ranks.py). The column is a planning stage, separate from the task's status.
    milestone_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("milestones.id", ondelete="SET NULL"), nullable=True, index=True
    )
    board_column_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("board_columns.id", ondelete="SET NULL"), nullable=True, index=True
    )
    board_rank: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # The month of an ongoing project a recurring rule made it in (models/work_unit.py
    # `WorkUnitPeriod`). Still open after that month closes: carried over, missed for that month.
    period_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_unit_periods.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Cross-service linkage & idempotency key for event-created tasks (T5-1)
    link_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source: Mapped[str] = mapped_column(String(50), nullable=False, default="manual")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Ownership and assignment
    owning_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # The team the work came from (B8): the team asking for it (a request's from_unit_id), else
    # the team owning it when it was made. It stays when the task moves to other teams. Null for
    # tasks made before the migration `d8f0b2c4e6a7`.
    origin_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    scope_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    # Made by someone for themselves (migration `d4e5f6a7b8c4`). Such a task still takes its
    # assignee's home team when it has none, so the team no longer tells it apart. Cleared when
    # the task moves to another team (handover, workflow stage).
    personal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    assignee_rule: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    reviewer_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    # Classification & template
    task_type_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("task_types.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    priority: Mapped[str] = mapped_column(String(50), nullable=False, default="p3")
    template_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("task_templates.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Lifecycle & review state
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="open", index=True)
    review_round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Schedule & effort tracking
    start_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Performance (migration `b7c9e1f3a5d6`): who was assigned the task when it was done, so a
    # task reassigned afterwards stays credited to whoever finished it; and the first due date it
    # was given, kept when the due date moves (see `_keep_first_due_date`). Null for tasks done or
    # given a due date before the migration, unless the backfill could tell.
    completed_by_assignee_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    original_due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    estimate_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    logged_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    progress_pct: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Custom attributes & metadata
    attributes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now(), onupdate=func.now(), nullable=False
    )


@event.listens_for(Task.due_at, "set")
def _keep_first_due_date(task: Task, value: Optional[datetime], _old, _initiator) -> None:
    """The first due date a task gets, by any path (created, edited, SLA, workflow, recurring), is
    its original one; moving or clearing the due date later leaves it as it was."""
    if value is not None and task.original_due_at is None:
        task.original_due_at = value


class TaskDependency(Base):
    """
    Precedence dependencies between tasks (e.g. Finish-to-Start, blocks/blocked-by).
    """

    __tablename__ = "task_dependencies"

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    depends_on_task_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    dependency_type: Mapped[str] = mapped_column(String(20), nullable=False, default="FS")


class ChecklistItem(Base):
    """
    Sub-task item or definition of done verification item on a task.
    """

    __tablename__ = "checklist_items"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(String(500), nullable=False)
    mandatory: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    done_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # A workflow stage's own item (B6): made when the task entered that stage, for that stage run;
    # it must be done before the task moves on from the stage. Null: the task's own item.
    # Added by the migration `c7e9a1b3d5f6`.
    stage_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    stage_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)


class TaskWatcher(Base):
    """
    Stakeholders or collaborators subscribed to notifications on a task.
    """

    __tablename__ = "task_watchers"

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True)
