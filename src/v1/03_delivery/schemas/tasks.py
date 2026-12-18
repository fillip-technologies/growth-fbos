import uuid
from datetime import datetime, date
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, computed_field, field_validator, model_validator

from schemas.common import PastDate, SubjectRef, SubjectRefInput, UnitRef, UserRef

TaskStatus = Literal[
    "draft", "open", "assigned", "in_progress", "blocked", "on_hold", "submitted", "in_review", "rework", "done", "cancelled"
]
TaskPriority = Literal["p1", "p2", "p3", "p4"]
DependencyType = Literal["finish_to_start", "start_to_start", "finish_to_finish"]
TaskSource = Literal[
    "manual", "workflow", "sla_escalation", "corrective_action", "asset_renewal", "recurring", "followup", "handover", "request", "activity", "template", "automatic"
]


# --- Checklist ---------------------------------------------------------


class ChecklistItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., min_length=1, max_length=500)
    mandatory: Optional[bool] = True


class ChecklistItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    seq: int
    text: str
    mandatory: bool
    done: bool
    done_by: Optional[UserRef] = None
    done_at: Optional[datetime] = None
    # The workflow stage the item belongs to (B6); null: the task's own item.
    stage_code: Optional[str] = None


class ChecklistItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    done: bool


# --- SLA (read-only projection; see services/task_profiles.py) -----------


class TaskSla(BaseModel):
    """
    A clock: from the task type's SLA targets, response (until started) or resolution (until
    done); or a workflow stage's own limit, stage (until the task moves on from the stage).
    """

    kind: Literal["response", "resolution", "stage"] = "resolution"
    state: Literal["running", "paused", "at_risk", "breached", "met", "breached_closed"]
    due_at: datetime
    consumed_pct: float
    target_minutes: int
    paused_minutes: int = 0
    # Counted in working time on the team's calendar (the organization's `working_hours` setting).
    working_hours: bool = False


# --- Tasks ---------------------------------------------------------------


def _validate_assignee_rule(raw: Optional[dict]) -> Optional[dict]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("assignee_rule must be an object")
    rule = dict(raw)
    rule_type = rule.get("type") or rule.get("kind")
    if rule_type not in ("unit_head", "manager_of", "record_owner", "position"):
        raise ValueError("assignee_rule.type must be unit_head, manager_of, record_owner, or position")
    if rule_type == "unit_head":
        if not rule.get("unit_id"):
            raise ValueError("unit_head assignee_rule requires unit_id")
        rule["unit_id"] = str(uuid.UUID(str(rule["unit_id"])))
    elif rule_type == "manager_of":
        who = rule.get("user") or "creator"
        if who not in ("creator", "assignee"):
            raise ValueError("manager_of assignee_rule user must be 'creator' or 'assignee'")
        rule["user"] = who
    elif rule_type == "position":
        if not rule.get("position_id"):
            raise ValueError("position assignee_rule requires position_id")
        rule["position_id"] = str(uuid.UUID(str(rule["position_id"])))
    return rule


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    task_type_code: str
    subject: Optional[SubjectRefInput] = Field(
        None, description="What the task is about: a project (work.work_unit), a lead (revenue.lead), ... None for a stand-alone to-do."
    )
    owning_unit_id: Optional[uuid.UUID] = Field(
        None, description="Team that owns the task. None: the assignee's home team from the company structure (for yourself, it stays a personal task)."
    )
    assignee_user_id: Optional[uuid.UUID] = Field(None, description="Must be an active member of the owning unit.")
    assignee_rule: Optional[dict] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    priority: Optional[TaskPriority] = "p3"
    start_at: Optional[datetime] = None
    due_at: Optional[datetime] = None
    estimate_minutes: Optional[int] = None
    checklist: Optional[list[ChecklistItemInput]] = None
    labels: Optional[list[str]] = None
    parent_task_id: Optional[uuid.UUID] = None
    attributes: Optional[dict] = Field(None, description="Values for the task type's fields, and the organization's custom fields.")
    # Back-dating support: when omitted, the task is dated today.
    created_on: Optional[PastDate] = None

    @field_validator("assignee_rule")
    @classmethod
    def _check_assignee_rule(cls, v: Optional[dict]) -> Optional[dict]:
        return _validate_assignee_rule(v)

    @model_validator(mode="after")
    def _check_assignee_choice(self) -> "TaskCreate":
        if self.assignee_rule is not None and self.assignee_user_id is not None:
            rt = self.assignee_rule.get("type") or self.assignee_rule.get("kind")
            if not (rt == "manager_of" and self.assignee_rule.get("user") == "assignee"):
                raise ValueError("Choose either assignee_user_id or assignee_rule, not both.")
        return self


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    priority: Optional[TaskPriority] = None
    due_at: Optional[datetime] = None
    estimate_minutes: Optional[int] = None
    progress_pct: Optional[int] = Field(None, ge=0, le=100)
    labels: Optional[list[str]] = None
    attributes: Optional[dict] = Field(None, description="Merged into the stored ones; an empty value removes the key.")


class TaskAssign(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignee_user_id: Optional[uuid.UUID] = None
    assignee_rule: Optional[dict] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    note: Optional[str] = None

    @field_validator("assignee_rule")
    @classmethod
    def _check_assign_rule(cls, v: Optional[dict]) -> Optional[dict]:
        return _validate_assignee_rule(v)

    @model_validator(mode="after")
    def _check_assign_target(self) -> "TaskAssign":
        if self.assignee_user_id is None and self.assignee_rule is None:
            raise ValueError("Give assignee_user_id or assignee_rule.")
        if self.assignee_user_id is not None and self.assignee_rule is not None:
            rt = self.assignee_rule.get("type") or self.assignee_rule.get("kind")
            if not (rt == "manager_of" and self.assignee_rule.get("user") == "assignee"):
                raise ValueError("Give either assignee_user_id or assignee_rule, not both.")
        return self


class TaskHold(BaseModel):
    """Put a task on hold, from any open stage: the reason is required."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A reason is required")
        return value


class TaskBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)
    blocked_by_task_id: Optional[uuid.UUID] = None
    pause_sla: Optional[bool] = Field(
        False, description="Pauses the SLA clock only if the SLA policy allows pausing on client dependency."
    )


class TaskSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = None
    deliverable_document_ids: Optional[list[uuid.UUID]] = None
    outcome: Optional[str] = Field(None, description="One of the task type's outcome codes; required when the type has outcomes.")
    attributes: Optional[dict] = Field(None, description="Field values recorded with the submission (a pull request link, call notes).")
    follow_up_at: Optional[datetime] = Field(
        None, description="Schedule the next touch for then, instead of when the outcome says."
    )
    skip_follow_up: bool = Field(False, description="Don't schedule the follow-up the outcome would.")
    reviewer_user_id: Optional[uuid.UUID] = Field(
        None, description="A personal task only: who reviews it. Required when its kind goes for review and nobody is named yet."
    )


class TaskCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)


class TaskTypeRef(BaseModel):
    """Inline object per spec (task_type is typed 'object', not a linked schema)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    discipline: str = "general"
    estimation_unit: Literal["minutes", "points", "count"] = "minutes"


CODE_PATTERN = r"^[A-Za-z0-9_\-]+$"


class TaskTemplateResponse(BaseModel):
    id: uuid.UUID
    code: str
    task_type: TaskTypeRef
    title_template: str
    description: Optional[str] = None
    checklist: list[ChecklistItemInput] = Field(default_factory=list)
    estimate_minutes: Optional[int] = None
    default_priority: TaskPriority
    version: int = Field(..., description="Send it back as If-Match when changing the template.")


class TaskTemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100, pattern=CODE_PATTERN)
    task_type_code: str
    title_template: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    checklist: list[ChecklistItemInput] = Field(default_factory=list)
    estimate_minutes: Optional[int] = Field(None, ge=1)
    default_priority: TaskPriority = "p3"


class TaskTemplateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_type_code: Optional[str] = None
    title_template: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    checklist: Optional[list[ChecklistItemInput]] = None
    estimate_minutes: Optional[int] = Field(None, ge=1)
    default_priority: Optional[TaskPriority] = None


class CustomFieldScope(BaseModel):
    """
    Which of the organization's custom fields apply to a task. A task in a project takes its
    project's vertical (none when the project has none) and no team; any other task takes its
    team, and through it the team's verticals.
    """

    unit_id: Optional[uuid.UUID] = None
    vertical_id: Optional[uuid.UUID] = None


class StageChecker(BaseModel):
    """Who checks the review stage the task is in (B2): a named person, and/or a team's pool holding `permission`."""

    user: Optional[UserRef] = None
    unit: Optional[UnitRef] = None
    permission: Optional[str] = None


class GoverningStage(BaseModel):
    code: str
    name: str
    status_category: Optional[str] = None
    # Set when the stage is a review that names its checker; null: the task's reviewer or anyone allowed to review.
    checker: Optional[StageChecker] = None
    # The stage's own time limit (B13), when it has one.
    sla: Optional[TaskSla] = None
    # What the stage's clock is measured from (target minutes, entered at, paused base); not sent.
    _clock: Optional[tuple] = PrivateAttr(default=None)


class GoverningWorkflow(BaseModel):
    """The workflow the task follows (its type's): its status moves by the workflow's steps."""

    instance_id: uuid.UUID
    definition_code: str
    stage: GoverningStage
    # A step waits for its approval: the task stays where it is until it's decided.
    waiting_approval: bool = False
    # On the stage board only: whether the caller may move the task on from its stage.
    can_move: Optional[bool] = None


class TaskStepRequest(BaseModel):
    """Take one of the workflow's steps on a task (POST /tasks/{id}/transitions)."""

    model_config = ConfigDict(extra="forbid")

    transition_code: str
    reason: Optional[str] = None


class TaskTemplateRef(BaseModel):
    """The task template (checklist) a task was made from, e.g. by a monthly rule."""

    id: uuid.UUID
    code: str
    title: str


class TaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    title: str
    description: Optional[str] = None
    status: TaskStatus
    priority: TaskPriority
    task_type: TaskTypeRef
    subject: Optional[SubjectRef] = None
    work_unit_id: Optional[uuid.UUID] = None
    # Installed from the project's template: its milestone and its stage column on that board.
    milestone_id: Optional[uuid.UUID] = None
    board_column_id: Optional[uuid.UUID] = None
    workflow: Optional[dict] = None
    owning_unit: Optional[UnitRef] = None
    # Made by someone for themselves and still theirs. It may carry their home team.
    personal: bool = False
    # Across teams (B8): where the work came from, where it is now (= owning_unit), who asked for
    # it (a request's sender), who does it now and who checks it now.
    origin_unit: Optional[UnitRef] = None
    current_unit: Optional[UnitRef] = None
    requested_by: Optional[UserRef] = None
    current_performer: Optional[UserRef] = None
    current_checker: Optional[UserRef] = None
    assignee: Optional[UserRef] = None
    assignee_rule: Optional[dict] = None
    reviewer: Optional[UserRef] = None
    parent_task_id: Optional[uuid.UUID] = None
    source: TaskSource
    link_key: Optional[str] = None
    recurring_rule_id: Optional[uuid.UUID] = None
    recurring_summary: Optional[str] = None
    start_at: Optional[datetime] = None
    due_at: Optional[datetime] = None
    # The first due date the task was given (null for tasks given one before it was kept).
    original_due_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    estimate_minutes: Optional[int] = None
    logged_minutes: int
    progress_pct: int
    review_round: int
    checklist: list[ChecklistItemResponse] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    sla: Optional[TaskSla] = None
    response_sla: Optional[TaskSla] = None
    outcome: Optional[str] = None
    follow_up_task_id: Optional[uuid.UUID] = None
    cadence_step: Optional[int] = None
    attributes: dict = Field(default_factory=dict)
    custom_field_scope: CustomFieldScope = Field(default_factory=CustomFieldScope)
    governing_workflow: Optional[GoverningWorkflow] = None
    template: Optional[TaskTemplateRef] = None
    # On the stage board only: how many tasks it still waits for (unfinished dependencies).
    dependencies_open: Optional[int] = None
    version: int
    created_by: Optional[UserRef] = None
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def project_id(self) -> Optional[uuid.UUID]:
        return self.work_unit_id


class AssignmentResponse(BaseModel):
    """Someone the task was given to, as assignee or reviewer, and until when."""

    id: uuid.UUID
    user: Optional[UserRef] = None
    unit: Optional[UnitRef] = None
    role: Literal["assignee", "reviewer"]
    assigned_by: Optional[UserRef] = None
    assigned_at: datetime
    ended_at: Optional[datetime] = None
    end_reason: Optional[str] = None


class DependencyResponse(BaseModel):
    """A task linked to this one: one it waits for, or one waiting for it."""

    task_id: uuid.UUID
    code: str
    title: str
    status: TaskStatus
    dependency_type: DependencyType


class BoardStep(BaseModel):
    """A step out of a stage column (group_by=stage): taken with POST /tasks/{id}/transitions."""

    code: str
    name: str
    to_stage: str
    sends_back: bool = False


class BoardColumn(BaseModel):
    key: str
    label: Optional[str] = None
    statuses: list[TaskStatus] = Field(default_factory=list)
    count: int
    tasks: list[TaskResponse] = Field(default_factory=list)
    has_more: bool = False
    # A workflow stage's column (group_by=stage, B5): its order, status, team, checker, SLA
    # policy and steps; next_cursor pages this column alone (column=<key>&cursor=<it>).
    seq: Optional[int] = None
    status_category: Optional[str] = None
    team: Optional[UnitRef] = None
    checker: Optional[StageChecker] = None
    sla: Optional[str] = None
    steps: list[BoardStep] = Field(default_factory=list)
    next_cursor: Optional[str] = None


class BoardResponse(BaseModel):
    group_by: Literal["status", "assignee", "priority", "task_type", "stage"]
    # The workflow whose stages are the columns (group_by=stage).
    workflow: Optional[str] = None
    columns: list[BoardColumn]


class QueueResponse(BaseModel):
    """The next tasks to work, most urgent first, and how many there are in all."""

    data: list[TaskResponse]
    total: int


class TaskHistoryItemResponse(BaseModel):
    at: datetime
    from_status: Optional[str] = None
    to_status: str
    by: Optional[UserRef] = None
    reason: Optional[str] = None


class TaskEditChange(BaseModel):
    field: str
    from_value: Any = Field(None, alias="from")
    to_value: Any = Field(None, alias="to")

    model_config = ConfigDict(populate_by_name=True)


class TaskEditResponse(BaseModel):
    """One edit of the task's details: who, when, and what each field was and became."""

    id: uuid.UUID
    at: datetime
    by: Optional[UserRef] = None
    changes: list[TaskEditChange]


# --- Reviews ---------------------------------------------------------------


class ReviewCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    result: Literal["pass", "fail"]
    rating: Optional[int] = Field(None, ge=1, le=5)
    feedback: Optional[str] = None
    # Back-dating support: when omitted, the review is dated now.
    reviewed_on: Optional[PastDate] = None


class ReviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    round: int
    reviewer: UserRef
    # Whose work was checked (the assignee then); null for reviews made before this was kept.
    maker: Optional[UserRef] = None
    result: Literal["pass", "fail"]
    rating: Optional[int] = None
    feedback: Optional[str] = None
    reviewed_at: datetime


# --- Time entries ------------------------------------------------------


class TimeEntryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_date: date
    minutes: int = Field(..., ge=1, le=1440)
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    billable: Optional[bool] = True
    note: Optional[str] = None


class TimeEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    task_id: uuid.UUID
    user: UserRef
    work_date: date
    minutes: int
    billable: bool
    note: Optional[str] = None
    source: Literal["manual", "timer", "import"]
    created_at: datetime


# --- Comments ------------------------------------------------------------


class CommentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(..., min_length=1, description="Markdown subset; HTML is stripped.")
    mention_user_ids: Optional[list[uuid.UUID]] = None


class CommentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    author: UserRef
    body: str
    mentions: list[UserRef] = Field(default_factory=list)
    created_at: datetime
    edited_at: Optional[datetime] = None


# --- Dependencies ------------------------------------------------------


class DependencyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    depends_on_task_id: uuid.UUID
    dependency_type: Optional[DependencyType] = "finish_to_start"


# --- Handovers -------------------------------------------------------------


class HandoverCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: SubjectRefInput
    from_unit_id: uuid.UUID
    to_unit_id: uuid.UUID
    reason: str = Field(..., min_length=1)
    notes: Optional[str] = None
    attach_document_ids: Optional[list[uuid.UUID]] = None
    mode: Literal["move", "link"] = Field(
        "move",
        description="move: the task goes to the receiving team. link (tasks only): they get a child task; you keep yours and verify their result.",
    )
    due_at: Optional[datetime] = Field(None, description="link: when the receiving team's task is due.")


class HandoverResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    subject: SubjectRef
    from_unit: UnitRef
    to_unit: UnitRef
    status: Literal["requested", "accepted", "rejected", "returned", "cancelled", "completed"]
    requested_by: UserRef
    reason: str
    notes: Optional[str] = None
    responded_by: Optional[UserRef] = None
    responded_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    created_at: datetime
    mode: Literal["move", "link"] = "move"
    due_at: Optional[datetime] = None
    # link: the receiving team's task, and where its result stands for the sender.
    child_task_id: Optional[uuid.UUID] = None
    result_status: Optional[Literal["in_progress", "awaiting_verification", "verified"]] = None
    verified_by: Optional[UserRef] = None
    verified_at: Optional[datetime] = None
    result_note: Optional[str] = None


class HandoverAccept(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = None
    assignee_user_id: Optional[uuid.UUID] = Field(
        None, description="For a task: who in the receiving team takes it on at once. Omitted: it waits in their queue."
    )


class HandoverCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)


class HandoverReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)


class HandoverVerify(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = None


class HandoverResultReject(BaseModel):
    """The sender sends the receiving team's result back: their task reopens with the note."""

    model_config = ConfigDict(extra="forbid")

    note: str = Field(..., min_length=1)


# --- Recurring task rules ----------------------------------------------


RecurringNonWorkingDayPolicy = Literal["move_next", "move_previous", "keep"]
RecurringMode = Literal["schedule", "after_done"]


class RecurringBlueprint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    task_type_code: str = Field(..., min_length=1, max_length=100)
    priority: TaskPriority = "p3"
    estimate_minutes: Optional[int] = Field(None, ge=1)
    checklist: list[ChecklistItemInput] = Field(default_factory=list)
    attributes: dict = Field(default_factory=dict)
    labels: list[str] = Field(default_factory=list, max_length=20)
    owning_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    assignee_rule: Optional[dict] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    subject: Optional[SubjectRefInput] = None

    @field_validator("assignee_rule")
    @classmethod
    def _check_bp_assignee_rule(cls, v: Optional[dict]) -> Optional[dict]:
        return _validate_assignee_rule(v)


class RecurringRuleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_code: Optional[str] = None
    blueprint: Optional[RecurringBlueprint] = None
    subject: Optional[SubjectRefInput] = None
    owning_unit_id: Optional[uuid.UUID] = None
    rrule: Optional[str] = Field(None, min_length=1, max_length=500, description="RFC 5545 recurrence rule.")
    rdates: list[datetime] = Field(default_factory=list, max_length=200)
    timezone: Optional[str] = "UTC"
    starts_at: datetime
    ends_at: Optional[datetime] = None
    # For each task the rule makes (all optional; without them the team's policy gives it out).
    assignee_user_id: Optional[uuid.UUID] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    assignee_rule: Optional[dict] = None
    on_non_working_day: RecurringNonWorkingDayPolicy = "move_next"

    @field_validator("assignee_rule")
    @classmethod
    def _check_create_rule_assignee(cls, v: Optional[dict]) -> Optional[dict]:
        return _validate_assignee_rule(v)
    mode: RecurringMode = "schedule"
    skip_short_months: bool = False
    due_in_days: Optional[int] = Field(None, ge=0, le=366, description="Due this many days after each occurrence.")
    labels: list[str] = Field(default_factory=list, max_length=20)


class RecurringRuleUpdate(BaseModel):
    """
    A change to a rule (send its `version` as If-Match). Only the fields sent change; send null
    to clear an optional one. `status`: pause or resume it, or end it for good (`ended`).
    A new `rrule`, `rdates`, or `timezone` starts the series again from now.
    """

    model_config = ConfigDict(extra="forbid")

    template_code: Optional[str] = None
    blueprint: Optional[RecurringBlueprint] = None
    subject: Optional[SubjectRefInput] = None
    status: Optional[Literal["active", "paused", "ended"]] = None
    rrule: Optional[str] = Field(None, min_length=1, max_length=500)
    rdates: Optional[list[datetime]] = Field(None, max_length=200)
    timezone: Optional[str] = None
    ends_at: Optional[datetime] = None
    owning_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    reviewer_user_id: Optional[uuid.UUID] = None
    assignee_rule: Optional[dict] = None
    on_non_working_day: Optional[RecurringNonWorkingDayPolicy] = None

    @field_validator("assignee_rule")
    @classmethod
    def _check_upd_rule_assignee(cls, v: Optional[dict]) -> Optional[dict]:
        return _validate_assignee_rule(v)
    mode: Optional[RecurringMode] = None
    skip_short_months: bool = False
    due_in_days: Optional[int] = Field(None, ge=0, le=366)
    labels: Optional[list[str]] = Field(None, max_length=20)


class RecurringRulePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rrule: Optional[str] = Field(None, min_length=1, max_length=500)
    rdates: Optional[list[datetime]] = Field(None, max_length=200)
    timezone: str = "UTC"
    starts_at: datetime
    ends_at: Optional[datetime] = None
    owning_unit_id: Optional[uuid.UUID] = None
    on_non_working_day: RecurringNonWorkingDayPolicy = "move_next"
    mode: RecurringMode = "schedule"
    skip_short_months: bool = False
    limit: int = Field(6, ge=1, le=20)


class RecurringPreviewOccurrence(BaseModel):
    scheduled_at: datetime
    original_at: datetime
    local_date: date
    moved_from: Optional[date] = None
    non_working_reason: Optional[Literal["holiday", "weekly_off"]] = None
    was_kept: bool = False


class RecurringRulePreviewResponse(BaseModel):
    summary: str
    dates: list[RecurringPreviewOccurrence] = Field(default_factory=list)
    timezone: str


class RuleSource(BaseModel):
    """Where an automatic rule came from (S-3): its source type, id and display name."""

    type: str
    id: uuid.UUID
    label: Optional[str] = None


class RecurringRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    template_code: Optional[str] = None
    blueprint: Optional[RecurringBlueprint] = None
    subject: Optional[SubjectRef] = None
    owning_unit: Optional[UnitRef] = None
    rrule: Optional[str] = None
    rdates: list[datetime] = Field(default_factory=list)
    timezone: str
    next_run_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    status: Literal["active", "paused", "ended"]
    # When the worker last made a task from the rule.
    last_run_at: Optional[datetime] = None
    assignee: Optional[UserRef] = None
    reviewer: Optional[UserRef] = None
    assignee_rule: Optional[dict] = None
    on_non_working_day: RecurringNonWorkingDayPolicy = "move_next"
    mode: RecurringMode = "schedule"
    due_in_days: Optional[int] = None
    labels: list[str] = Field(default_factory=list)
    summary: Optional[str] = None
    created_by: Optional[UserRef] = None
    # Set only for a rule made automatically, e.g. from a project template's repeating task.
    source: Optional[RuleSource] = None
    version: int = 1
