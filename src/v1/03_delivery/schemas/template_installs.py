"""
Installing a project template (T5): the preview a team head reviews, what they send back, and
the project's plan it makes (milestones, each with its board of stage columns and task cards).
"""
import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from schemas.common import UserRef
from schemas.tasks import TaskPriority, TaskStatus
from schemas.template_structure import TaskRepeat


class TemplateChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_code: str = Field(..., min_length=1, max_length=100)
    # Omitted: the latest published version.
    template_version_no: Optional[int] = Field(None, ge=1)


class MilestoneDates(BaseModel):
    """A milestone's dates as the team head sets them (omitted: as the template plans them)."""

    model_config = ConfigDict(extra="forbid")

    key: str
    planned_start: Optional[date] = None
    planned_date: Optional[date] = None


class TaskChoice(BaseModel):
    """
    One template task as the team head sets it. A field left out keeps what the preview
    suggested; `assignee_user_id` / `reviewer_user_id` sent as null leave it to no one.
    `repeat` changes how a task repeats; sent as null it is made once instead.
    """

    model_config = ConfigDict(extra="forbid")

    key: str
    skip: bool = False
    assignee_user_id: Optional[uuid.UUID] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    start_at: Optional[datetime] = None
    due_at: Optional[datetime] = None
    estimate_minutes: Optional[int] = Field(None, ge=1, le=1_000_000)
    priority: Optional[TaskPriority] = None
    repeat: Optional[TaskRepeat] = None


class TemplateInstall(TemplateChoice):
    milestones: list[MilestoneDates] = Field(default_factory=list, max_length=50)
    tasks: list[TaskChoice] = Field(default_factory=list, max_length=2000)

    @model_validator(mode="after")
    def _each_key_once(self) -> "TemplateInstall":
        for name, keys in (("milestones", [m.key for m in self.milestones]), ("tasks", [t.key for t in self.tasks])):
            twice = sorted({k for k in keys if keys.count(k) > 1})
            if twice:
                raise ValueError(f"Each of {name} is set once: {', '.join(twice)}")
        return self


# --- Preview -----------------------------------------------------------------------------


class PreviewTask(BaseModel):
    key: str
    title: str
    task_type_code: str
    stage_key: str
    priority: TaskPriority
    start_at: datetime
    due_at: datetime
    estimate_minutes: Optional[int] = None
    # Who the template suggests: the receiving team's head, a named person, or no one.
    assignee: Optional[UserRef] = None
    assignee_rule: Literal["none", "team_head", "person"]
    reviewer: Optional[UserRef] = None
    depends_on: list[str] = Field(default_factory=list)
    # A repeating task: how it repeats, in words, its next dates (at most three) and when it stops
    # (the milestone's due date, or none: when the project ends). `start_at` / `due_at` are its first.
    repeat: Optional[TaskRepeat] = None
    repeat_summary: Optional[str] = None
    next_dates: list[datetime] = Field(default_factory=list)
    repeat_ends_at: Optional[datetime] = None


class PreviewStage(BaseModel):
    key: str
    name: str
    wip_limit: Optional[int] = None


class PreviewMilestone(BaseModel):
    key: str
    name: str
    ongoing: bool = False
    planned_start: Optional[date] = None
    planned_date: Optional[date] = None
    weight: float
    is_billing: bool
    requires_client_acceptance: bool
    stages: list[PreviewStage]
    tasks: list[PreviewTask]


class InstallPreview(BaseModel):
    template_code: str
    template_name: str
    template_version_no: int
    project_start: date
    milestones: list[PreviewMilestone]


# --- The project's plan ------------------------------------------------------------------


class PlanTaskCard(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    status: TaskStatus
    priority: TaskPriority
    assignee: Optional[UserRef] = None
    reviewer: Optional[UserRef] = None
    start_at: Optional[datetime] = None
    due_at: Optional[datetime] = None
    estimate_minutes: Optional[int] = None
    logged_minutes: int = 0
    # Tasks it still waits for (unfinished dependencies).
    waiting_for: int = 0


class PlanColumn(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str] = None
    seq: int
    wip_limit: Optional[int] = None
    tasks: list[PlanTaskCard]


class PlanMilestone(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    seq: int
    ongoing: bool = False
    planned_start: Optional[date] = None
    planned_date: Optional[date] = None
    status: str
    weight: float
    is_billing_milestone: bool
    requires_client_acceptance: bool
    tasks_done: int
    tasks_total: int
    board_id: Optional[uuid.UUID] = None
    columns: list[PlanColumn]


class InstalledTemplate(BaseModel):
    code: str
    name: str
    version_no: int
    installed_at: Optional[datetime] = None
    installed_by: Optional[UserRef] = None


class ProjectPlan(BaseModel):
    work_unit_id: uuid.UUID
    installed: Optional[InstalledTemplate] = None
    # Whether the caller may move cards and install (managing the project, or heading its team).
    can_edit: bool = False
    milestones: list[PlanMilestone]

    @computed_field
    @property
    def project_id(self) -> uuid.UUID:
        return self.work_unit_id


class TaskBoardPlace(BaseModel):
    """Where a task card goes on its milestone's board: a column, after or before another card
    (neither: the bottom of the column)."""

    model_config = ConfigDict(extra="forbid")

    column_id: uuid.UUID
    after_task_id: Optional[uuid.UUID] = None
    before_task_id: Optional[uuid.UUID] = None
