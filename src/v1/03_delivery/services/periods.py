"""
Months of ongoing projects (models/work_unit.py `WorkUnitPeriod`).

- `period_for` gives the period a day falls in, opening it when it doesn't exist yet: a recurring
  rule's task on an ongoing project belongs to the month of its occurrence.
- `sync_periods` (run by the worker every few minutes) closes every open period whose month is
  over, or whose project has ended, and opens this month's period for each running ongoing
  project. Closing changes no task: an open task of a closed period is missed for that month and
  carried over into the next.
- `require_no_missed_tasks` is what completing an ongoing project needs instead of every
  milestone done: no task left open from a month that is over.

How each month went is read by services/period_summary.py.
"""
from calendar import monthrange
from datetime import date, datetime, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from exceptions import WorkUnitHasOpenItemsError
from models.task import Task
from models.work_unit import WorkUnit, WorkUnitPeriod
from models.work_unit_template import WorkUnitType
from services.ongoing import is_ongoing_type, ongoing_type_ids

logger = logging.getLogger("delivery.periods")

# Only active projects open new empty months; paused ones keep whatever month is already open.
PERIOD_STATUSES = ("active",)
ENDED_STATUSES = ("completed", "closed", "cancelled")
FINISHED_TASK_STATUSES = ("done", "cancelled")


def month_of(day: date) -> tuple[date, date]:
    """The first and last day of the calendar month a day is in."""
    return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])


def _bounds(work_unit: WorkUnit, day: date) -> tuple[date, date, date]:
    """The month of `day`, cut to the project's start and end when they fall inside it."""
    first, last = month_of(day)
    start, end = work_unit.planned_start, work_unit.planned_end
    starts_on = start if start and first < start <= day else first
    ends_on = end if end and day <= end < last else last
    return first, starts_on, ends_on


async def period_for(
    session: AsyncSession, work_unit: WorkUnit, day: date, today: Optional[date] = None
) -> Optional[WorkUnitPeriod]:
    """The period of an ongoing project that `day` falls in, made if needed (closed when its
    month is already over); None for any other project."""
    today = today or date.today()
    unit_type = await session.get(WorkUnitType, work_unit.work_unit_type_id)
    if unit_type is None or not is_ongoing_type(unit_type):
        return None
    month, starts_on, ends_on = _bounds(work_unit, day)
    existing = await _period_of_month(session, work_unit.id, month)
    if existing is not None:
        return existing
    period = WorkUnitPeriod(
        organization_id=work_unit.organization_id,
        work_unit_id=work_unit.id,
        month=month,
        starts_on=starts_on,
        ends_on=ends_on,
        status="open" if ends_on >= today else "closed",
        closed_at=None if ends_on >= today else datetime.now(timezone.utc),
    )
    try:
        # Another runner may open the same month at the same time: the unique (project, month) decides.
        async with session.begin_nested():
            session.add(period)
            await session.flush()
    except IntegrityError:
        return await _period_of_month(session, work_unit.id, month)
    return period


async def _period_of_month(session: AsyncSession, work_unit_id: uuid.UUID, month: date) -> Optional[WorkUnitPeriod]:
    return await session.scalar(
        select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == work_unit_id, WorkUnitPeriod.month == month)
    )


async def period_owner(session: AsyncSession, work_unit: WorkUnit) -> Optional[WorkUnit]:
    """The ongoing retainer whose month holds tasks for `work_unit`: check parent first so child workstreams roll up."""
    target = work_unit
    if work_unit.parent_work_unit_id is not None:
        target = await session.get(WorkUnit, work_unit.parent_work_unit_id)
        if target is None:
            return None
    unit_type = await session.get(WorkUnitType, target.work_unit_type_id)
    if unit_type is None or not is_ongoing_type(unit_type):
        return None
    return target


async def attach_project_period(
    session: AsyncSession, work_unit: WorkUnit, target_day: date, today: Optional[date] = None
) -> Optional[WorkUnitPeriod]:
    """Period for a task on `target_day`: open if active, reuse existing open period if on hold, else none."""
    owner = await period_owner(session, work_unit)
    if owner is None:
        return None
    if owner.status == "active":
        return await period_for(session, owner, target_day, today)
    if owner.status == "on_hold":
        month, _ = month_of(target_day)
        existing = await _period_of_month(session, owner.id, month)
        return existing if existing is not None and existing.status == "open" else None
    return None


async def attach_current_period(
    session: AsyncSession, work_unit: WorkUnit, target_day: date, today: Optional[date] = None
) -> Optional[WorkUnitPeriod]:
    """
    The month a manual or template task joins: never one that is over and never one ahead.
    A task dated in an earlier month joins this month (it is still to do now); one dated in a
    later month gets none yet and joins its month when that month opens (`attach_waiting_tasks`).
    """
    today = today or date.today()
    first, last = month_of(today)
    if target_day > last:
        return None
    return await attach_project_period(session, work_unit, max(target_day, first), today)


def task_day(task: Task) -> Optional[date]:
    """The day a task belongs to for its month: when it starts, else when it is due, else when it was made."""
    moment = task.start_at or task.due_at or task.created_at
    return moment.date() if moment is not None else None


async def attach_waiting_tasks(session: AsyncSession, owner: WorkUnit, period: WorkUnitPeriod) -> int:
    """
    Put the open tasks of `owner` and its workstreams that have no month yet into `period`, when
    they belong to it or to an earlier month (nothing earlier holds them). Returns how many.
    """
    if period.status != "open":
        return 0
    stream_ids = (await session.scalars(select(WorkUnit.id).where(WorkUnit.parent_work_unit_id == owner.id))).all()
    waiting = (
        await session.scalars(
            select(Task).where(
                Task.work_unit_id.in_([owner.id, *stream_ids]),
                Task.period_id.is_(None),
                Task.status.notin_(FINISHED_TASK_STATUSES),
            )
        )
    ).all()
    attached = 0
    for task in waiting:
        day = task_day(task)
        if day is not None and day <= period.ends_on:
            task.period_id = period.id
            attached += 1
    return attached


async def sync_periods(session_factory: async_sessionmaker[AsyncSession], today: Optional[date] = None) -> int:
    """Close the periods that are over and open this month's; returns how many were opened."""
    today = today or date.today()
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        ended = select(WorkUnit.id).where(WorkUnit.status.in_(ENDED_STATUSES))
        await session.execute(
            update(WorkUnitPeriod)
            .where(
                WorkUnitPeriod.status == "open",
                or_(WorkUnitPeriod.ends_on < today, WorkUnitPeriod.work_unit_id.in_(ended)),
            )
            .values(status="closed", closed_at=now)
        )
        await session.commit()

        month, _ = month_of(today)
        has_this_month = select(WorkUnitPeriod.work_unit_id).where(WorkUnitPeriod.month == month)
        due = (
            await session.execute(
                select(WorkUnit.id).where(
                    WorkUnit.work_unit_type_id.in_(ongoing_type_ids()),
                    # A workstream's tasks belong to its retainer's months, never its own.
                    WorkUnit.parent_work_unit_id.is_(None),
                    WorkUnit.status.in_(PERIOD_STATUSES),
                    or_(WorkUnit.planned_start.is_(None), WorkUnit.planned_start <= today),
                    or_(WorkUnit.planned_end.is_(None), WorkUnit.planned_end >= today),
                    WorkUnit.id.not_in(has_this_month),
                )
            )
        ).scalars().all()
        # This month may already have been opened by a repeating task: those projects still take
        # in the tasks that were waiting for this month.
        already_open = (
            await session.execute(
                select(WorkUnitPeriod.work_unit_id)
                .join(WorkUnit, WorkUnit.id == WorkUnitPeriod.work_unit_id)
                .where(
                    WorkUnitPeriod.month == month,
                    WorkUnitPeriod.status == "open",
                    WorkUnit.status.in_(PERIOD_STATUSES),
                    WorkUnit.parent_work_unit_id.is_(None),
                )
            )
        ).scalars().all()

    opened = 0
    for work_unit_id in [*due, *already_open]:
        async with session_factory() as session:
            work_unit = await session.get(WorkUnit, work_unit_id)
            period = await period_for(session, work_unit, today, today) if work_unit is not None else None
            if period is not None:
                if work_unit_id in due:
                    opened += 1
                await attach_waiting_tasks(session, work_unit, period)
            await session.commit()
    if opened:
        logger.info("Opened %d project periods", opened)
    return opened


async def require_no_missed_tasks(session: AsyncSession, work_unit_id: uuid.UUID) -> None:
    """An ongoing project can be completed when no task is left open from a month that is over."""
    missed = await session.scalar(
        select(Task.id)
        .join(WorkUnitPeriod, WorkUnitPeriod.id == Task.period_id)
        .where(
            WorkUnitPeriod.work_unit_id == work_unit_id,
            Task.status.notin_(FINISHED_TASK_STATUSES),
            WorkUnitPeriod.status == "closed",
        )
        .limit(1)
    )
    if missed is not None:
        raise WorkUnitHasOpenItemsError()
