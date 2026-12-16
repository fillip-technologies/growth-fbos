"""Time-limit (SLA) summary over open tasks and tasks finished in a period (GET /tasks/time-limits/summary)."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from models.task_template import TaskType
from schemas.stats import (
    BreachedTaskRef,
    ClockCounts,
    TaskTypeTimeLimits,
    TimeLimitSummary,
    UnitTimeLimits,
)
from services.calendars import OrgCalendars, working_calendars
from services.performance import Period, period_of
from services.settings import working_hours
from services.task_profiles import Profile, load_profiles, resolution_sla, responded_at_of, response_sla
from services.tasks import _OPEN_TASK_STATUSES, TaskFilters, _filtered_tasks

SCAN_LIMIT = 5000
BREACHED_OPEN_LIMIT = 20
_CLOSED_STATES = ("met", "breached_closed")
# A clock that ran but ended outside the period: counted nowhere (not as "no time limit").
_OUTSIDE_PERIOD = {"state": "outside_period", "working_hours": False}


class _ClockCounter:
    __slots__ = ("open_running", "open_at_risk", "open_breached", "open_paused", "met", "missed", "no_limit")

    def __init__(self) -> None:
        self.open_running = 0
        self.open_at_risk = 0
        self.open_breached = 0
        self.open_paused = 0
        self.met = 0
        self.missed = 0
        self.no_limit = 0

    def record(self, sla: Optional[dict]) -> None:
        if sla is None:
            self.no_limit += 1
            return
        if sla is _OUTSIDE_PERIOD:
            return
        state = sla["state"]
        if state == "running":
            self.open_running += 1
        elif state == "at_risk":
            self.open_at_risk += 1
        elif state == "breached":
            self.open_breached += 1
        elif state == "paused":
            self.open_paused += 1
        elif state == "met":
            self.met += 1
        elif state == "breached_closed":
            self.missed += 1

    def to_schema(self) -> ClockCounts:
        closed = self.met + self.missed
        met_pct = round(100 * self.met / closed, 1) if closed else None
        return ClockCounts(
            open_running=self.open_running,
            open_at_risk=self.open_at_risk,
            open_breached=self.open_breached,
            open_paused=self.open_paused,
            met=self.met,
            missed=self.missed,
            met_pct=met_pct,
            no_limit=self.no_limit,
        )


def _worst_first_key(counts: ClockCounts) -> tuple:
    return (
        -counts.open_breached,
        counts.met_pct is None,
        counts.met_pct if counts.met_pct is not None else 0.0,
        -counts.missed,
        -counts.open_at_risk,
    )


async def _fetch_tasks_for_limits(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    filters: TaskFilters,
    period: Period,
) -> tuple[list[Task], bool]:
    query = (
        _filtered_tasks(org_id, caller_user_id, filters)
        .where(
            or_(
                Task.status.in_(_OPEN_TASK_STATUSES),
                and_(Task.status == "done", Task.completed_at >= period.start, Task.completed_at < period.end),
            )
        )
        .order_by(case((Task.status.in_(_OPEN_TASK_STATUSES), 0), else_=1), Task.created_at.asc(), Task.id.asc())
        .limit(SCAN_LIMIT + 1)
    )
    rows = list((await session.execute(query)).scalars().all())
    truncated = len(rows) > SCAN_LIMIT
    if truncated:
        rows = rows[:SCAN_LIMIT]
    return rows, truncated


async def _prepare_sla_context(
    session: AsyncSession, org_id: uuid.UUID, rows: list[Task]
) -> tuple[Optional[OrgCalendars], dict[uuid.UUID, Profile], dict[uuid.UUID, TaskType]]:
    calendars: Optional[OrgCalendars] = None
    if await working_hours(session, org_id):
        calendars = await working_calendars.of(org_id)
    type_ids = {t.task_type_id for t in rows}
    profiles = await load_profiles(session, type_ids)
    task_types_by_id: dict[uuid.UUID, TaskType] = {}
    if type_ids:
        task_types_by_id = {
            row.id: row
            for row in (await session.execute(select(TaskType).where(TaskType.id.in_(type_ids)))).scalars().all()
        }
    return calendars, profiles, task_types_by_id


@dataclass(frozen=True)
class TaskLimitRow:
    owning_unit_id: Optional[uuid.UUID]
    scope_path: Optional[str]
    resolution: Optional[dict]


def clock_counter() -> _ClockCounter:
    return _ClockCounter()


async def company_resolution_clocks(
    session: AsyncSession, org_id: uuid.UUID, period: Period, now: Optional[datetime] = None
) -> tuple[list[TaskLimitRow], bool]:
    """
    The resolution clock of every task company-wide that is open now or was finished in `period`
    (no visibility applied: for company-wide summaries behind delivery.summary.read). Capped at
    SCAN_LIMIT, oldest open first; the second value says whether the cap was hit.
    """
    now = now or datetime.now(timezone.utc)
    # No filter names a person, so the caller id is never read.
    rows, truncated = await _fetch_tasks_for_limits(session, org_id, uuid.UUID(int=0), TaskFilters(), period)
    if not rows:
        return [], False
    calendars, profiles, _ = await _prepare_sla_context(session, org_id, rows)
    out: list[TaskLimitRow] = []
    for task in rows:
        calendar = calendars.for_unit(task.owning_unit_id) if calendars is not None else None
        out.append(
            TaskLimitRow(
                owning_unit_id=task.owning_unit_id,
                scope_path=task.scope_path,
                resolution=resolution_sla(task, profiles[task.task_type_id], now, calendar),
            )
        )
    return out, truncated


async def time_limit_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    filters: TaskFilters,
    date_from: date,
    date_to: date,
    now: Optional[datetime] = None,
) -> TimeLimitSummary:
    period = period_of(date_from, date_to)
    now = now or datetime.now(timezone.utc)
    if filters.view is not None:
        filters = replace(filters, view=filters.view.for_writing())

    rows, truncated = await _fetch_tasks_for_limits(session, org_id, caller_user_id, filters, period)
    calendars, profiles, task_types_by_id = await _prepare_sla_context(session, org_id, rows)

    total_res = _ClockCounter()
    total_resp = _ClockCounter()
    by_unit: dict[Optional[uuid.UUID], tuple[_ClockCounter, _ClockCounter]] = {}
    by_type: dict[uuid.UUID, _ClockCounter] = {}
    breached_open: list[BreachedTaskRef] = []
    used_working_hours = False

    for task in rows:
        profile = profiles[task.task_type_id]
        calendar = calendars.for_unit(task.owning_unit_id) if calendars is not None else None
        res_sla = resolution_sla(task, profile, now, calendar)
        resp_sla = response_sla(task, profile, now, calendar)
        if resp_sla is not None and resp_sla["state"] in _CLOSED_STATES:
            # A response counts in the period it happened: an open task picked up months ago is
            # neither this period's response nor open on the response clock.
            responded_at = responded_at_of(task)
            if responded_at is None or not (period.start <= responded_at < period.end):
                resp_sla = _OUTSIDE_PERIOD

        if (res_sla and res_sla["working_hours"]) or (resp_sla and resp_sla["working_hours"]):
            used_working_hours = True

        total_res.record(res_sla)
        total_resp.record(resp_sla)

        unit_res, unit_resp = by_unit.setdefault(task.owning_unit_id, (_ClockCounter(), _ClockCounter()))
        unit_res.record(res_sla)
        unit_resp.record(resp_sla)

        by_type.setdefault(task.task_type_id, _ClockCounter()).record(res_sla)

        if res_sla is not None and res_sla["state"] == "breached" and task.status in _OPEN_TASK_STATUSES:
            breached_open.append(
                BreachedTaskRef(
                    id=task.id,
                    code=task.code,
                    title=task.title,
                    owning_unit_id=task.owning_unit_id,
                    assignee_user_id=task.assignee_user_id,
                    due_at=res_sla["due_at"],
                    consumed_pct=res_sla["consumed_pct"],
                )
            )

    unit_rows = [
        UnitTimeLimits(unit_id=unit_id, resolution=res_counter.to_schema(), response=resp_counter.to_schema())
        for unit_id, (res_counter, resp_counter) in by_unit.items()
    ]
    unit_rows.sort(key=lambda u: (_worst_first_key(u.resolution), u.unit_id is None, str(u.unit_id or "")))

    type_rows = []
    for type_id, counter in by_type.items():
        tt = task_types_by_id.get(type_id)
        type_rows.append(
            TaskTypeTimeLimits(
                task_type_id=type_id,
                code=tt.code if tt else "",
                name=tt.name if tt else "",
                resolution=counter.to_schema(),
            )
        )
    type_rows.sort(key=lambda t: (_worst_first_key(t.resolution), t.code))

    breached_open.sort(key=lambda item: (-item.consumed_pct, item.due_at, str(item.id)))

    if not rows and calendars is not None:
        used_working_hours = calendars.company is not None or any(c is not None for c in calendars.units.values())

    return TimeLimitSummary(
        as_of=now,
        from_=date_from,
        to=date_to,
        truncated=truncated,
        working_hours=used_working_hours,
        resolution=total_res.to_schema(),
        response=total_resp.to_schema(),
        units=unit_rows,
        task_types=type_rows,
        breached_open=breached_open[:BREACHED_OPEN_LIMIT],
    )
