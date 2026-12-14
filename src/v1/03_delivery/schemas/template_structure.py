"""
The structure of a project template version (version 2): milestones, each with its stages (the
milestone board's columns), each stage with the tasks that start in it. Everything a task needs is
set ahead of time (type, checklist, priority, when it starts and how long it takes from its
milestone's start, estimate, who does it and who reviews it); the team head who installs the
template on a project confirms or changes it (services/template_installs.py).

Keys (`key`) name a milestone, stage or task inside the template so tasks can depend on each
other; they are unique within the whole template. Days are calendar days from the project's start
(a milestone) or from the milestone's start (a task).

A task may repeat (`repeat`): installing the template then makes a repeating rule for it instead of
one task, and the rule's tasks land in the task's stage on its milestone's board. A repeating task
can't wait for other tasks, and no task can wait for it. Left out, the task is made once, as
before, so versions saved without it read the same.

Versions saved before this shape (`{ phases, milestones, packages }`, no `schema_version`) stay
readable and are still copied onto projects made from them; new versions must be this shape.
"""
import uuid
from datetime import datetime, timezone
from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.tasks import ChecklistItemInput, TaskPriority
from services.rrules import series

STRUCTURE_VERSION = 2
KEY_PATTERN = r"^[a-z0-9][a-z0-9_\-]{0,49}$"
MAX_DAYS = 3650


class NoAssignee(BaseModel):
    """The installing team head picks someone (or leaves it to the team's queue)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["none"] = "none"


class TeamHeadAssignee(BaseModel):
    """Whoever heads the team the project was handed to, at install."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["team_head"]


class PersonAssignee(BaseModel):
    """A named person (checked against the receiving team at install)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["person"]
    user_id: uuid.UUID


DefaultAssignee = Union[NoAssignee, TeamHeadAssignee, PersonAssignee]


class TaskRepeat(BaseModel):
    """
    How a template task repeats once installed: its RRULE and/or extra dates, from its start (its
    milestone's start plus `start_offset_days`), in `timezone`. Each task is due `due_in_days`
    after its date. It stops at its milestone's due date or when the project ends (`until`; left
    out: the milestone for a normal project, the project for an ongoing one). `after_done` makes
    the next task only when the last one is done.
    """

    model_config = ConfigDict(extra="forbid")

    rrule: Optional[str] = Field(None, min_length=1, max_length=500, description="RFC 5545 recurrence rule.")
    rdates: list[datetime] = Field(default_factory=list, max_length=200)
    timezone: Optional[str] = Field(None, max_length=100)
    due_in_days: Optional[int] = Field(None, ge=0, le=366)
    until: Optional[Literal["milestone_end", "project_end"]] = None
    mode: Literal["schedule", "after_done"] = "schedule"

    @field_validator("rrule")
    @classmethod
    def _readable(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            series(value, datetime(2026, 1, 1, tzinfo=timezone.utc), "UTC")
        return value

    @model_validator(mode="after")
    def _some_dates(self) -> "TaskRepeat":
        if not self.rrule and not self.rdates:
            raise ValueError("A repeating task needs an RRULE or dates")
        if self.timezone:
            series(self.rrule or "FREQ=DAILY;COUNT=1", datetime(2026, 1, 1, tzinfo=timezone.utc), self.timezone)
        return self


class TemplateTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=KEY_PATTERN)
    title: str = Field(..., min_length=1, max_length=255)
    task_type_code: str = Field("task", min_length=1, max_length=100)
    description: Optional[str] = Field(None, max_length=10000)
    checklist: list[ChecklistItemInput] = Field(default_factory=list, max_length=100)
    priority: TaskPriority = "p3"
    start_offset_days: int = Field(0, ge=0, le=MAX_DAYS, description="Days after its milestone starts")
    duration_days: int = Field(1, ge=0, le=MAX_DAYS, description="Days from its start to its due date")
    estimate_minutes: Optional[int] = Field(None, ge=1, le=1_000_000)
    default_assignee: DefaultAssignee = Field(default_factory=NoAssignee, discriminator="kind")
    reviewer_user_id: Optional[uuid.UUID] = None
    depends_on: list[str] = Field(default_factory=list, max_length=50, description="Keys of tasks that finish first")
    # Left out: made once at install.
    repeat: Optional[TaskRepeat] = None


class TemplateStage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=KEY_PATTERN)
    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=2000)
    wip_limit: Optional[int] = Field(None, ge=1, le=1000)
    tasks: list[TemplateTask] = Field(default_factory=list, max_length=200)


class TemplateMilestone(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., pattern=KEY_PATTERN)
    name: str = Field(..., min_length=1, max_length=255)
    ongoing: bool = False
    start_offset_days: Optional[int] = Field(0, ge=0, le=MAX_DAYS, description="Days after the project starts")
    duration_days: Optional[int] = Field(1, ge=1, le=MAX_DAYS)
    weight: float = Field(0, ge=0, le=100, description="Share of the project's progress, in percent")
    is_billing: bool = False
    requires_client_acceptance: bool = False
    stages: list[TemplateStage] = Field(..., min_length=1, max_length=20)

    @model_validator(mode="after")
    def _check_schedule(self) -> "TemplateMilestone":
        if self.ongoing:
            self.start_offset_days = None
            self.duration_days = None
            self.weight = 0
            self.is_billing = False
            self.requires_client_acceptance = False
            return self
        if self.start_offset_days is None or self.duration_days is None:
            raise ValueError("A milestone needs start_offset_days and duration_days")
        return self


class TemplateStructure(BaseModel):
    """A template version's structure (version 2); see the module docstring."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = STRUCTURE_VERSION
    milestones: list[TemplateMilestone] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _keys_and_dependencies(self) -> "TemplateStructure":
        keys = [m.key for m in self.milestones]
        keys += [s.key for m in self.milestones for s in m.stages]
        task_keys = [t.key for t in self.tasks()]
        keys += task_keys
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        if duplicates:
            raise ValueError(f"Keys must be unique in the template: {', '.join(duplicates)}")
        known = set(task_keys)
        for task in self.tasks():
            unknown = [k for k in task.depends_on if k not in known]
            if unknown:
                raise ValueError(f"Task '{task.key}' depends on tasks the template doesn't have: {', '.join(unknown)}")
            if task.key in task.depends_on:
                raise ValueError(f"Task '{task.key}' can't depend on itself")
        repeating = {t.key for t in self.tasks() if t.repeat is not None}
        for task in self.tasks():
            if task.repeat is not None and task.depends_on:
                raise ValueError(f"Repeating task '{task.key}' can't wait for other tasks")
            waits_for = sorted(repeating & set(task.depends_on))
            if waits_for:
                raise ValueError(f"Task '{task.key}' can't wait for a repeating task: {', '.join(waits_for)}")
        for milestone in self.milestones:
            if not milestone.ongoing:
                continue
            for stage in milestone.stages:
                for task in stage.tasks:
                    if task.repeat is not None and task.repeat.until == "milestone_end":
                        raise ValueError(
                            f"Repeating task '{task.key}' in ongoing stream '{milestone.key}' cannot stop at 'milestone_end'"
                        )
        cycle = _dependency_cycle({t.key: t.depends_on for t in self.tasks()})
        if cycle:
            raise ValueError(f"Tasks depend on each other in a circle: {' → '.join(cycle)}")
        return self

    def tasks(self) -> list[TemplateTask]:
        return [t for m in self.milestones for s in m.stages for t in s.tasks]

    def task_type_codes(self) -> set[str]:
        return {t.task_type_code for t in self.tasks()}


def _dependency_cycle(graph: dict[str, list[str]]) -> Optional[list[str]]:
    """A circle of tasks each waiting for the next, or None."""
    state: dict[str, int] = {}  # 1: on the current path, 2: done
    path: list[str] = []

    def visit(key: str) -> Optional[list[str]]:
        state[key] = 1
        path.append(key)
        for after in graph.get(key, []):
            if state.get(after) == 1:
                return path[path.index(after):] + [after]
            if state.get(after) is None:
                found = visit(after)
                if found:
                    return found
        path.pop()
        state[key] = 2
        return None

    for key in graph:
        if state.get(key) is None:
            found = visit(key)
            if found:
                return found
    return None


def is_structure_v2(structure: object) -> bool:
    """Whether a saved structure is version 2 (else it is the older phases/milestones/packages shape)."""
    return isinstance(structure, dict) and structure.get("schema_version") == STRUCTURE_VERSION
