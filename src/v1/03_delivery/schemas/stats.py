"""Counts over the tasks and projects someone may see, for the console's overview."""
import uuid
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field


class CountBucket(BaseModel):
    key: str
    label: Optional[str] = None
    count: int


class CurrentTaskRef(BaseModel):
    id: uuid.UUID
    code: str
    title: str


class StageCount(BaseModel):
    stage_name: str
    count: int


class PreviousTaskCounts(BaseModel):
    """
    The same counts for the window just before (compare=previous_period): `completed` in the
    `done_within_days` days before the current window; `open` and `overdue` as they stood when the
    current window began, rebuilt from the status history. Null when the history can't tell
    (tasks older than their history, or whose due date has moved since).
    """

    open: Optional[int] = None
    completed: int = 0
    overdue: Optional[int] = None


class PersonWork(BaseModel):
    """One assignee's open work per board column, what of it is late, and what they finished lately.
    `user_id` is null for the tasks nobody has taken yet."""

    user_id: Optional[uuid.UUID] = None
    todo: int = 0
    in_progress: int = 0
    in_review: int = 0
    blocked: int = 0
    on_hold: int = 0
    open: int = 0
    overdue: int = 0
    done_recent: int = 0
    # Their task in progress, the one started most recently (null: none in progress).
    current_task: Optional[CurrentTaskRef] = None


class UnitWork(BaseModel):
    """The same counts for the team that owns the tasks (`unit_id` null: tasks no team owns)."""

    unit_id: Optional[uuid.UUID] = None
    todo: int = 0
    in_progress: int = 0
    in_review: int = 0
    blocked: int = 0
    on_hold: int = 0
    open: int = 0
    overdue: int = 0
    done_recent: int = 0


class WeekFlow(BaseModel):
    week_start: date  # Monday
    created: int
    completed: int


class TaskStats(BaseModel):
    as_of: datetime
    done_within_days: int
    open: int
    overdue: int
    due_next_7_days: int
    unassigned: int
    by_column: list[CountBucket]  # to do, in progress, in review, blocked, on hold, done (recently)
    by_priority: list[CountBucket]  # open tasks
    people: list[PersonWork]  # most open work first; the unassigned row last
    units: list[UnitWork] = []  # per owning team, most open work first; tasks no team owns last
    weekly: list[WeekFlow]  # oldest first
    completed: int = 0  # done within `done_within_days` (the "done" column)
    # Open tasks per stage their workflow is in now, by stage name (tasks in no workflow left out).
    by_stage: list[StageCount] = []
    previous: Optional[PreviousTaskCounts] = None  # compare=previous_period


class ProjectRef(BaseModel):
    id: uuid.UUID
    owning_unit_id: Optional[uuid.UUID] = None
    code: str
    name: str
    health: str
    status: str
    ongoing: bool = False
    progress_pct: float
    planned_end: Optional[date] = None
    manager_user_id: Optional[uuid.UUID] = None


class ProjectStats(BaseModel):
    as_of: date
    total: int
    running: int  # planned, active or on hold
    by_status: list[CountBucket]
    by_health: list[CountBucket]  # running projects
    average_progress_pct: float  # running projects
    late: int  # running projects past their planned end
    needs_attention: list[ProjectRef]  # running projects that are red, amber or late; worst first
    units: list["UnitProjects"] = []  # per owning unit
    running_projects: list[ProjectRef] = []  # the running projects themselves, up to RUNNING_LIMIT, least done first


class UnitProjects(BaseModel):
    unit_id: Optional[uuid.UUID] = None
    total: int = 0
    running: int = 0
    completed: int = 0
    average_progress_pct: float = 0.0  # running projects
    green: int = 0
    amber: int = 0
    red: int = 0
    late: int = 0


class WeekMinutes(BaseModel):
    week_start: date
    minutes: int
    billable_minutes: int


class WhoseTime(BaseModel):
    """Minutes recorded by one person (`user_id`) or on the tasks of one team (`unit_id`)."""

    user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    minutes: int
    billable_minutes: int
    tasks: int


class TimeSummary(BaseModel):
    from_: date = Field(serialization_alias="from")
    to: date
    minutes: int
    billable_minutes: int
    by_user: list[WhoseTime]  # most time first
    by_unit: list[WhoseTime]  # per team owning the tasks, most time first
    by_week: list[WeekMinutes]  # oldest first


class ClockCounts(BaseModel):
    open_running: int = 0
    open_at_risk: int = 0
    open_breached: int = 0
    open_paused: int = 0
    met: int = 0
    missed: int = 0
    met_pct: Optional[float] = None
    no_limit: int = 0


class UnitTimeLimits(BaseModel):
    unit_id: Optional[uuid.UUID] = None
    resolution: ClockCounts
    response: ClockCounts


class TaskTypeTimeLimits(BaseModel):
    task_type_id: uuid.UUID
    code: str
    name: str
    resolution: ClockCounts


class BreachedTaskRef(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    owning_unit_id: Optional[uuid.UUID] = None
    assignee_user_id: Optional[uuid.UUID] = None
    due_at: datetime
    consumed_pct: float


class TimeLimitSummary(BaseModel):
    as_of: datetime
    from_: date = Field(serialization_alias="from")
    to: date
    truncated: bool = False
    working_hours: bool = False
    resolution: ClockCounts
    response: ClockCounts
    units: list[UnitTimeLimits] = []
    task_types: list[TaskTypeTimeLimits] = []
    breached_open: list[BreachedTaskRef] = []


ProjectStats.model_rebuild()
