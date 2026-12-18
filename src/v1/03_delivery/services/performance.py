"""
Performance figures (GET /tasks/performance and /tasks/performance/team-average): how much a
person or a team finished in a period, how much on time, how much came back for rework, and
the review ratings, with the same figures for the period just before.

Who may see what is decided here, on top of the route's `delivery.task.read`:
- your own figures: everyone;
- someone else's, or a team's: `delivery.performance.read`, company-wide or within the units it
  is granted in (another person's figures then count only their tasks in those units);
- a team average: any member of the team. It returns only averages over at least
  TEAM_AVERAGE_MIN_PEOPLE people, never a task or a person, so it doesn't follow the task list's
  visibility.

On time is judged by when the work was last handed in, not when a reviewer got to it: a task handed in
by its due time is on time however late the review passes it. If the review sends it back, the work is
handed in again, and that later hand-in decides (so a late send-back makes it late). A task that never went
through review is judged by when it was finished.

A finished task is credited to whoever was assigned it when it was done
(`completed_by_assignee_id`), else, for tasks done before that was kept, to its assignee now;
those are counted in `attribution_fallbacks`. Personal tasks (no team) count only in their
owner's own figures.
"""
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import PermissionDeniedError, ValidationFailedError
from models.task import Task
from models.task_tracking import TaskReview, TaskStatusHistory
from schemas.performance import (
    PerformanceFigures,
    PerformanceScope,
    TaskPerformance,
    TeamAverage,
    TeamAverageFigures,
)
from services.calendars import working_calendars
from services.identity_client import Actor
from services.settings import working_hours
from services.task_profiles import as_utc, clock_minutes
from services.tasks import owning_unit_condition, resolve_scope_path

MAX_PERIOD_DAYS = 366
# Tasks timed one by one for the average completion time; above this the average is null.
TIMING_CAP = 5000
# Fewer people than this in a team average would let someone work out a colleague's figures.
TEAM_AVERAGE_MIN_PEOPLE = 3

REVIEW_STATUSES = ("submitted", "in_review")
# Work going back: from review to be worked again, or a finished handover reopened for rework.
_BACK_TO_WORK = ("rework", "open", "assigned", "in_progress")


@dataclass(frozen=True)
class Scope:
    kind: str  # "person" or "team"
    user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    include_sub_units: bool = False
    scope_path: Optional[str] = None
    # Another person's figures, or a team tree, read under a unit-limited grant: only tasks in these units.
    unit_ids: Optional[frozenset[uuid.UUID]] = None
    # The person's own figures include their personal tasks (no team).
    own: bool = False


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime  # exclusive

    @property
    def before(self) -> "Period":
        """The period of the same length just before this one."""
        return Period(start=self.start - (self.end - self.start), end=self.start)


def period_of(date_from: date, date_to: date) -> Period:
    if date_from > date_to:
        raise ValidationFailedError("from", "from is after to")
    if (date_to - date_from).days + 1 > MAX_PERIOD_DAYS:
        raise ValidationFailedError("to", f"A period covers at most {MAX_PERIOD_DAYS} days")
    start = datetime.combine(date_from, datetime.min.time(), tzinfo=timezone.utc)
    return Period(start=start, end=start + timedelta(days=(date_to - date_from).days + 1))


def _user_id(field: str, value: str, caller: uuid.UUID) -> uuid.UUID:
    if value == "me":
        return caller
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ValidationFailedError(field, "Use 'me' or a user id") from None


def performance_scope(
    actor: Actor,
    assignee: Optional[str],
    owning_unit_id: Optional[uuid.UUID],
    include_sub_units: bool = False,
    scope_path: Optional[str] = None,
) -> Scope:
    """Whose figures the caller asked for, if they may see them (see the module docstring)."""
    if assignee is not None and owning_unit_id is not None:
        raise ValidationFailedError("assignee", "Ask for one person or one team, not both")
    if owning_unit_id is not None:
        _may_read_unit(actor, owning_unit_id)
        return Scope(
            kind="team",
            unit_id=owning_unit_id,
            include_sub_units=include_sub_units,
            scope_path=scope_path,
            unit_ids=actor.units_for(permissions.PERFORMANCE_READ) if include_sub_units else None,
        )
    user_id = _user_id("assignee", assignee, actor.user_id) if assignee else actor.user_id
    if user_id == actor.user_id:
        return Scope(kind="person", user_id=user_id, own=True)
    if not actor.has(permissions.PERFORMANCE_READ) or actor.only_own(permissions.PERFORMANCE_READ):
        raise PermissionDeniedError(permissions.PERFORMANCE_READ)
    return Scope(kind="person", user_id=user_id, unit_ids=actor.units_for(permissions.PERFORMANCE_READ))


def _may_read_unit(actor: Actor, unit_id: uuid.UUID) -> None:
    if not actor.has(permissions.PERFORMANCE_READ) or actor.only_own(permissions.PERFORMANCE_READ):
        raise PermissionDeniedError(permissions.PERFORMANCE_READ)
    units = actor.units_for(permissions.PERFORMANCE_READ)
    if units is not None and unit_id not in units:
        raise PermissionDeniedError(permissions.PERFORMANCE_READ)


def _handed_in_at():
    """When the work was last handed in for review before the task was finished; else when it was finished."""
    entered_review = select(func.max(TaskStatusHistory.changed_at)).where(
        TaskStatusHistory.task_id == Task.id,
        TaskStatusHistory.to_status.in_(REVIEW_STATUSES),
        # A move from submitted to in review, or back from a hold, is not a new hand-in.
        or_(TaskStatusHistory.from_status.is_(None), TaskStatusHistory.from_status.not_in((*REVIEW_STATUSES, "on_hold"))),
        TaskStatusHistory.changed_at <= Task.completed_at,
    )
    return func.coalesce(entered_review.correlate(Task).scalar_subquery(), Task.completed_at)


def _credited():
    return func.coalesce(Task.completed_by_assignee_id, Task.assignee_user_id)


def _in_scope(org_id: uuid.UUID, scope: Scope, person_column=None) -> list:
    """The tasks a scope covers, whatever their status. `person_column`: who a row is credited to."""
    conditions = [Task.organization_id == org_id]
    if scope.kind == "team":
        unit_cond = owning_unit_condition(
            scope.unit_id,
            include_sub_units=scope.include_sub_units,
            scope_path=scope.scope_path,
        )
        if unit_cond is not None:
            conditions.append(unit_cond)
        if scope.unit_ids is not None:
            conditions.append(Task.owning_unit_id.in_(scope.unit_ids))
        return conditions
    conditions.append((person_column if person_column is not None else _credited()) == scope.user_id)
    if not scope.own:
        conditions.append(Task.owning_unit_id.is_not(None))
    if scope.unit_ids is not None:
        conditions.append(Task.owning_unit_id.in_(scope.unit_ids))
    return conditions


def _pct(part: int, whole: int) -> Optional[float]:
    return round(100 * part / whole, 1) if whole else None


async def _counts(session: AsyncSession, scope_conditions: list, period: Period) -> dict:
    went_through_review = select(TaskStatusHistory.task_id).where(
        TaskStatusHistory.from_status.in_(REVIEW_STATUSES),
        TaskStatusHistory.from_status != TaskStatusHistory.to_status,  # left review, not an item added during it
    )
    has_due = Task.due_at.is_not(None)
    has_original = Task.original_due_at.is_not(None)
    row = (
        await session.execute(
            select(
                func.count(),
                func.sum(case((has_due, 1), else_=0)),
                func.sum(case((and_(has_due, _handed_in_at() <= Task.due_at), 1), else_=0)),
                func.sum(case((has_original, 1), else_=0)),
                func.sum(case((and_(has_original, _handed_in_at() <= Task.original_due_at), 1), else_=0)),
                func.sum(case((Task.id.in_(went_through_review), 1), else_=0)),
                func.sum(case((Task.review_round > 0, 1), else_=0)),
                func.sum(case((Task.completed_by_assignee_id.is_(None), 1), else_=0)),
                func.count(func.distinct(_credited())),
            ).where(*scope_conditions, *_done_in(period))
        )
    ).one()
    keys = (
        "completed", "completed_with_due_date", "on_time", "completed_with_original_due_date", "on_time_original",
        "reviewed", "reworked", "attribution_fallbacks", "people",
    )
    return {key: int(value or 0) for key, value in zip(keys, row)}


def _done_in(period: Period) -> list:
    return [Task.status == "done", Task.completed_at >= period.start, Task.completed_at < period.end]


async def _sent_back(session: AsyncSession, scope_conditions: list, period: Period) -> int:
    back_from_review = and_(
        TaskStatusHistory.from_status.in_(REVIEW_STATUSES), TaskStatusHistory.to_status.in_(_BACK_TO_WORK)
    )
    handover_reopened = and_(TaskStatusHistory.from_status == "done", TaskStatusHistory.to_status == "rework")
    count = await session.execute(
        select(func.count())
        .select_from(TaskStatusHistory)
        .join(Task, Task.id == TaskStatusHistory.task_id)
        .where(
            *scope_conditions,
            TaskStatusHistory.changed_at >= period.start,
            TaskStatusHistory.changed_at < period.end,
            or_(back_from_review, handover_reopened),
        )
    )
    return int(count.scalar_one() or 0)


async def _ratings(session: AsyncSession, org_id: uuid.UUID, scope: Scope, period: Period) -> tuple[Optional[float], int]:
    # A rating is for whoever's work was checked (the assignee then), else the task's credit.
    maker = func.coalesce(TaskReview.maker_user_id, _credited())
    row = (
        await session.execute(
            select(func.avg(TaskReview.rating), func.count(TaskReview.rating))
            .join(Task, Task.id == TaskReview.task_id)
            .where(
                *_in_scope(org_id, scope, person_column=maker),
                TaskReview.rating.is_not(None),
                TaskReview.reviewed_at >= period.start,
                TaskReview.reviewed_at < period.end,
            )
        )
    ).one()
    average, count = row
    return (round(float(average), 2) if average is not None else None), int(count or 0)


async def _avg_completion_hours(
    session: AsyncSession, org_id: uuid.UUID, scope_conditions: list, period: Period
) -> Optional[float]:
    rows = (
        await session.execute(
            select(Task.start_at, Task.created_at, Task.completed_at, Task.owning_unit_id)
            .where(*scope_conditions, *_done_in(period))
            .limit(TIMING_CAP + 1)
        )
    ).all()
    if not rows or len(rows) > TIMING_CAP:
        return None
    calendars = None
    if await working_hours(session, org_id):
        calendars = await working_calendars.of(org_id)
        if calendars is None:
            return None  # working hours are asked for but the calendars can't be read now
    total = 0.0
    for start_at, created_at, completed_at, unit_id in rows:
        calendar = calendars.for_unit(unit_id) if calendars is not None else None
        start, end = as_utc(start_at or created_at), as_utc(completed_at)
        total += max(0.0, clock_minutes(start, end, calendar))
    return round(total / len(rows) / 60, 1)


async def figures(session: AsyncSession, org_id: uuid.UUID, scope: Scope, period: Period) -> tuple[PerformanceFigures, int]:
    """The figures for one period, and how many people finished the work."""
    conditions = _in_scope(org_id, scope)
    counts = await _counts(session, conditions, period)
    average_rating, rating_count = await _ratings(session, org_id, scope, period)
    result = PerformanceFigures(
        completed=counts["completed"],
        completed_with_due_date=counts["completed_with_due_date"],
        on_time=counts["on_time"],
        on_time_pct=_pct(counts["on_time"], counts["completed_with_due_date"]),
        completed_with_original_due_date=counts["completed_with_original_due_date"],
        on_time_original=counts["on_time_original"],
        on_time_original_pct=_pct(counts["on_time_original"], counts["completed_with_original_due_date"]),
        avg_completion_hours=await _avg_completion_hours(session, org_id, conditions, period),
        reviewed=counts["reviewed"],
        reworked=counts["reworked"],
        rework_rate_pct=_pct(counts["reworked"], counts["reviewed"]),
        sent_back=await _sent_back(session, conditions, period),
        average_rating=average_rating,
        rating_count=rating_count,
        attribution_fallbacks=counts["attribution_fallbacks"],
    )
    return result, counts["people"]


async def task_performance(
    session: AsyncSession, actor: Actor, assignee: Optional[str], owning_unit_id: Optional[uuid.UUID],
    date_from: date, date_to: date, compare: bool,
    include_sub_units: bool = False, people=None,
) -> TaskPerformance:
    scope_path = (
        await resolve_scope_path(people, actor.organization_id, owning_unit_id)
        if include_sub_units and owning_unit_id is not None
        else None
    )
    scope = performance_scope(
        actor, assignee, owning_unit_id, include_sub_units=include_sub_units, scope_path=scope_path
    )
    period = period_of(date_from, date_to)
    current, _ = await figures(session, actor.organization_id, scope, period)
    previous = (await figures(session, actor.organization_id, scope, period.before))[0] if compare else None
    return TaskPerformance(
        **current.model_dump(),
        scope=PerformanceScope(kind=scope.kind, user_id=scope.user_id, unit_id=scope.unit_id, date_from=date_from, date_to=date_to),
        previous=previous,
    )


def _team_average(result: PerformanceFigures, people: int) -> TeamAverageFigures:
    if people < TEAM_AVERAGE_MIN_PEOPLE:
        return TeamAverageFigures(people_counted=0, reason="too_few_people")
    return TeamAverageFigures(
        people_counted=people,
        completed_per_person=round(result.completed / people, 1),
        on_time_pct=result.on_time_pct,
        on_time_original_pct=result.on_time_original_pct,
        avg_completion_hours=result.avg_completion_hours,
        rework_rate_pct=result.rework_rate_pct,
        average_rating=result.average_rating,
    )


async def team_average(
    session: AsyncSession, actor: Actor, owning_unit_id: uuid.UUID, date_from: date, date_to: date, compare: bool
) -> TeamAverage:
    """A team's figures per person, for its own members (or anyone who may read the team's figures)."""
    if owning_unit_id not in actor.member_unit_ids and not actor.is_superuser:
        _may_read_unit(actor, owning_unit_id)
    scope = Scope(kind="team", unit_id=owning_unit_id)
    period = period_of(date_from, date_to)
    current = _team_average(*await figures(session, actor.organization_id, scope, period))
    previous = _team_average(*await figures(session, actor.organization_id, scope, period.before)) if compare else None
    return TeamAverage(
        **current.model_dump(), unit_id=owning_unit_id, date_from=date_from, date_to=date_to, previous=previous
    )
