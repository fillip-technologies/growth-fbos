import uuid
from typing import Optional

from sqlalchemy import Boolean, ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class Stage(Base):
    """
    Stage node within a workflow version graph (e.g. Draft, In Review, Approved, Active, Closed).
    """

    __tablename__ = "stages"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workflow_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    stage_type: Mapped[str] = mapped_column(String(50), nullable=False, default="normal")
    owner_unit_selector: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    sla_policy_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    exit_criteria: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    allow_parallel: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # In a workflow a task type follows: the task's status while it is here (open, in_progress,
    # in_review, done or cancelled). Added by the migration `e7c2a5d8f3b1`.
    status_category: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # A review stage's checker (schemas/workflows.py ReviewerSelector): {user_id?, unit_id?,
    # permission?}. Null: the task's reviewer or anyone allowed to review, as before. B2,
    # added by the migration `a4c6e8f0b2d3`.
    reviewer_selector: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # What the stage needs before the task moves on (B6, migration `c7e9a1b3d5f6`): checklist
    # items [{text, mandatory}] made on the task when it enters, and documents [{label,
    # document_category_code, mandatory}] attached while it is here.
    checklist: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    evidence: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # The stage's own time limit (B13, migration `e9a1c3d5f7b8`): minutes the task may stay in the
    # stage, counted like its type's time limits (working time with the `working_hours` setting,
    # paused while it is blocked with the clock paused), alerted like them (`team_alerts`).
    sla_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class Transition(Base):
    """
    Directed edge connecting two stages in a workflow version graph, guarded by permissions and conditions.
    """

    __tablename__ = "transitions"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workflow_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(50), nullable=False, default="manual")
    from_stage_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("stages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    to_stage_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("stages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    condition: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    approval_policy_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    allowed_permission: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class StageTaskTemplate(Base):
    """
    Task checklist template to be instantiated automatically whenever a stage is entered.
    """

    __tablename__ = "stage_task_templates"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    stage_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("stages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_template_code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    assignee_selector: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    due_offset_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class AutomationRule(Base):
    """
    Event-driven automation rule attached to a workflow version or specific stage.
    Triggers actions (e.g. webhooks, notifications, status updates).
    """

    __tablename__ = "automation_rules"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workflow_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("stages.id", ondelete="CASCADE"), nullable=True, index=True
    )
    trigger: Mapped[str] = mapped_column(String(100), nullable=False)
    condition: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    actions: Mapped[dict] = mapped_column(JSON, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
