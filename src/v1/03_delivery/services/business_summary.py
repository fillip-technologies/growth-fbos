"""Projects and their costs for one organization over a period (the CEO Command Center).

Running and at-risk follow the project stats (services/stats.py) so the two screens agree.
Cost entries have no organization of their own; they belong to it through their work unit.
"""
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import OrgUnitsUnavailableError
from models.financial import CostEntry
from models.task import Task
from models.work_unit import WorkUnit, WorkUnitMember
from schemas.business_summary import (
    CategoryCost,
    ClientProjects,
    DeliveryBusinessSummary,
    DepartmentSummary,
    PartnerWork,
    Period,
    ProjectCounts,
    Workload,
)
from services.ongoing import late_project
from services.stats import RUNNING_PROJECT_STATUSES
from services.tasks import _OPEN_TASK_STATUSES
from services.performance import Period as TimeWindow
from services.time_limit_stats import clock_counter, company_resolution_clocks

DEFAULT_CURRENCY = "INR"
AT_RISK_HEALTH = ("red", "amber")
# What the client pays an associate for work is recorded as cost entries of this category.
SUBCONTRACT_CATEGORY = "subcontract"


def previous_period(from_date: date, to_date: date) -> tuple[date, date]:
    """The same number of days immediately before the period."""
    days = (to_date - from_date).days + 1
    return from_date - timedelta(days=days), from_date - timedelta(days=1)


async def delivery_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    from_date: date,
    to_date: date,
    today: Optional[date] = None,
    *,
    identity: Optional[Any] = None,
    now: Optional[datetime] = None,
) -> DeliveryBusinessSummary:
    """`identity`: also the per-department rows (`departments`), named through it."""
    today = today or date.today()
    previous_from, previous_to = previous_period(from_date, to_date)
    # Departments only when asked (identity given): it scans tasks and asks Identity for units.
    departments, departments_truncated = (
        await _departments_summary(session, org_id, from_date, to_date, identity, now=now)
        if identity is not None
        else (None, False)
    )
    currency, mixed = await _main_currency(session, org_id)
    by_category = await _costs_by_category(session, org_id, from_date, to_date)
    previous_by_category = await _costs_by_category(session, org_id, previous_from, previous_to)
    return DeliveryBusinessSummary(
        currency=currency,
        mixed_currencies=mixed,
        period=Period(from_date=from_date, to_date=to_date),
        previous_period=Period(from_date=previous_from, to_date=previous_to),
        projects=await _project_counts(session, org_id, today),
        costs=_round(sum(by_category.values(), Decimal(0))),
        costs_previous=_round(sum(previous_by_category.values(), Decimal(0))),
        costs_by_category=[
            CategoryCost(category=category, amount=_round(amount))
            for category, amount in sorted(by_category.items(), key=lambda item: -item[1])
        ],
        partners=await _partners(session, org_id, from_date, to_date),
        running_by_client=await _running_by_client(session, org_id),
        departments=departments,
        departments_truncated=departments_truncated,
    )


def _path_uuids(path: Optional[str]) -> list[uuid.UUID]:
    if not path:
        return []
    out: list[uuid.UUID] = []
    for part in path.split("/"):
        if not part:
            continue
        try:
            out.append(uuid.UUID(part))
        except ValueError:
            continue
    return out


async def _fetch_units(identity: Any, org_id: uuid.UUID, unit_ids: set[uuid.UUID]) -> Optional[dict]:
    if not unit_ids:
        return {}
    units: dict = {}
    ordered = list(unit_ids)
    for start in range(0, len(ordered), 200):
        try:
            units.update(await identity.org_units(org_id, ordered[start : start + 200]))
        except OrgUnitsUnavailableError:
            return None
    missing = {
        anc
        for u in units.values()
        for anc in _path_uuids(getattr(u, "path", None))
        if anc not in units
    }
    if missing:
        missing_list = list(missing)
        for start in range(0, len(missing_list), 200):
            try:
                units.update(await identity.org_units(org_id, missing_list[start : start + 200]))
            except OrgUnitsUnavailableError:
                return None
    return units


async def _departments_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    from_date: date,
    to_date: date,
    identity: Optional[Any],
    *,
    now: Optional[datetime] = None,
) -> tuple[Optional[list[DepartmentSummary]], bool]:
    """
    One row per top-level department (a `department` unit with no department above it): open and
    overdue tasks now and tasks finished in the period, counted exactly, plus the resolution clock
    (finished in time, open over the limit) from a scan capped at SCAN_LIMIT tasks. The second
    value says whether the scan was capped. None when Identity can't name the units.
    """
    now = now or datetime.now(timezone.utc)
    start = datetime.combine(from_date, time.min, tzinfo=timezone.utc)
    period = TimeWindow(start=start, end=datetime.combine(to_date + timedelta(days=1), time.min, tzinfo=timezone.utc))
    is_open = Task.status.in_(_OPEN_TASK_STATUSES)
    counts = (
        await session.execute(
            select(
                Task.owning_unit_id,
                func.min(Task.scope_path),
                func.sum(case((is_open, 1), else_=0)),
                func.sum(case((and_(is_open, Task.due_at.is_not(None), Task.due_at < now), 1), else_=0)),
                func.sum(
                    case(
                        (and_(Task.status == "done", Task.completed_at >= period.start, Task.completed_at < period.end), 1),
                        else_=0,
                    )
                ),
            )
            .where(Task.organization_id == org_id, Task.owning_unit_id.is_not(None))
            .group_by(Task.owning_unit_id)
        )
    ).all()
    counts = [(unit_id, path, int(o or 0), int(late or 0), int(done or 0)) for unit_id, path, o, late, done in counts]
    counts = [row for row in counts if row[2] or row[4]]
    clocks, truncated = await company_resolution_clocks(session, org_id, period, now=now)
    if not counts and not clocks:
        return [], truncated

    unit_ids: set[uuid.UUID] = set()
    for unit_id, path, *_ in counts:
        unit_ids.add(unit_id)
        unit_ids.update(_path_uuids(path))
    for row in clocks:
        if row.owning_unit_id is not None:
            unit_ids.add(row.owning_unit_id)
        unit_ids.update(_path_uuids(row.scope_path))
    units = await _fetch_units(identity, org_id, unit_ids)
    if units is None:
        return None, truncated

    def department_of(unit_id: Optional[uuid.UUID], scope_path: Optional[str]) -> Optional[uuid.UUID]:
        """The outermost `department` on the unit's path, root first."""
        unit = units.get(unit_id) if unit_id else None
        path = _path_uuids(unit.path if unit is not None else None) or _path_uuids(scope_path)
        return next((a for a in path if a in units and units[a].unit_type == "department"), None)

    buckets: dict[uuid.UUID, dict] = {}

    def bucket(dept_id: uuid.UUID) -> dict:
        return buckets.setdefault(dept_id, {"open": 0, "overdue": 0, "finished": 0, "counter": clock_counter()})

    for unit_id, path, open_count, overdue_count, finished_count in counts:
        dept_id = department_of(unit_id, path)
        if dept_id is None:
            continue
        b = bucket(dept_id)
        b["open"] += open_count
        b["overdue"] += overdue_count
        b["finished"] += finished_count
    for row in clocks:
        dept_id = department_of(row.owning_unit_id, row.scope_path)
        if dept_id is not None:
            bucket(dept_id)["counter"].record(row.resolution)

    summaries = []
    for dept_id, b in buckets.items():
        clock = b["counter"].to_schema()
        summaries.append(
            DepartmentSummary(
                unit_id=dept_id,
                name=units[dept_id].name,
                open=b["open"],
                overdue=b["overdue"],
                finished=b["finished"],
                met_pct=clock.met_pct,
                open_over_limit=clock.open_breached,
            )
        )
    summaries.sort(key=lambda d: (-d.overdue, d.met_pct is None, d.met_pct if d.met_pct is not None else 0.0, d.name))
    return summaries, truncated


async def workload(
    session: AsyncSession, org_id: uuid.UUID, user_ids: list[uuid.UUID], today: Optional[date] = None
) -> Workload:
    """Which of these users have work: an open task, or a place on a running project."""
    if not user_ids:
        return Workload(working_user_ids=[], running_projects=0)
    today = today or date.today()
    running = (WorkUnit.organization_id == org_id, WorkUnit.status.in_(RUNNING_PROJECT_STATUSES))
    staffed_today = and_(
        WorkUnitMember.valid_from <= today, or_(WorkUnitMember.valid_to.is_(None), WorkUnitMember.valid_to >= today)
    )
    members = (
        await session.execute(
            select(WorkUnitMember.user_id, WorkUnit.id)
            .join(WorkUnit, WorkUnit.id == WorkUnitMember.work_unit_id)
            .where(*running, WorkUnitMember.user_id.in_(user_ids), staffed_today)
        )
    ).all()
    managers = (
        await session.execute(select(WorkUnit.manager_user_id, WorkUnit.id).where(*running, WorkUnit.manager_user_id.in_(user_ids)))
    ).all()
    with_tasks = (
        await session.execute(
            select(Task.assignee_user_id)
            .where(
                Task.organization_id == org_id,
                Task.assignee_user_id.in_(user_ids),
                Task.status.in_(_OPEN_TASK_STATUSES),
            )
            .distinct()
        )
    ).scalars().all()
    on_projects = [*members, *managers]
    working = {user_id for user_id, _ in on_projects} | set(with_tasks)
    return Workload(
        working_user_ids=sorted(working, key=str),
        running_projects=len({project_id for _, project_id in on_projects}),
    )


async def _running_by_client(session: AsyncSession, org_id: uuid.UUID) -> list[ClientProjects]:
    rows = (
        await session.execute(
            select(WorkUnit.client_id, func.count())
            .where(
                WorkUnit.organization_id == org_id,
                WorkUnit.status.in_(RUNNING_PROJECT_STATUSES),
                WorkUnit.parent_work_unit_id.is_(None),
            )
            .group_by(WorkUnit.client_id)
        )
    ).all()
    return sorted((ClientProjects(client_id=client_id, count=int(count)) for client_id, count in rows), key=lambda row: -row.count)


def _round(amount: Decimal) -> float:
    return round(float(amount), 2)


async def _project_counts(session: AsyncSession, org_id: uuid.UUID, today: date) -> ProjectCounts:
    late = late_project(WorkUnit.planned_end, WorkUnit.work_unit_type_id, today)
    running, at_risk, late_count = (
        await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(case((or_(WorkUnit.health.in_(AT_RISK_HEALTH), late), 1), else_=0)), 0),
                func.coalesce(func.sum(case((late, 1), else_=0)), 0),
            ).where(
                WorkUnit.organization_id == org_id,
                WorkUnit.status.in_(RUNNING_PROJECT_STATUSES),
                # A project with workstreams is one project.
                WorkUnit.parent_work_unit_id.is_(None),
            )
        )
    ).one()
    return ProjectCounts(running=int(running), at_risk=int(at_risk), late=int(late_count))


async def _costs_by_category(
    session: AsyncSession, org_id: uuid.UUID, from_date: date, to_date: date
) -> dict[str, Decimal]:
    rows = (
        await session.execute(
            select(CostEntry.category, func.coalesce(func.sum(CostEntry.amount), 0))
            .join(WorkUnit, WorkUnit.id == CostEntry.work_unit_id)
            .where(
                WorkUnit.organization_id == org_id,
                CostEntry.occurred_on >= from_date,
                CostEntry.occurred_on <= to_date,
            )
            .group_by(CostEntry.category)
        )
    ).all()
    return {category: Decimal(str(amount)) for category, amount in rows}


async def _main_currency(session: AsyncSession, org_id: uuid.UUID) -> tuple[str, bool]:
    rows = (
        await session.execute(
            select(CostEntry.currency, func.count())
            .join(WorkUnit, WorkUnit.id == CostEntry.work_unit_id)
            .where(WorkUnit.organization_id == org_id)
            .group_by(CostEntry.currency)
        )
    ).all()
    if not rows:
        return DEFAULT_CURRENCY, False
    return max(rows, key=lambda row: row[1])[0] or DEFAULT_CURRENCY, len(rows) > 1


async def _partners(session: AsyncSession, org_id: uuid.UUID, from_date: date, to_date: date) -> list[PartnerWork]:
    projects = (
        await session.execute(
            select(WorkUnit.id, WorkUnit.partner_organization_id, WorkUnit.status).where(
                WorkUnit.organization_id == org_id, WorkUnit.partner_organization_id.is_not(None)
            )
        )
    ).all()
    if not projects:
        return []
    paid = dict(
        (
            await session.execute(
                select(CostEntry.work_unit_id, func.coalesce(func.sum(CostEntry.amount), 0))
                .where(
                    CostEntry.work_unit_id.in_([row.id for row in projects]),
                    CostEntry.category == SUBCONTRACT_CATEGORY,
                    CostEntry.occurred_on >= from_date,
                    CostEntry.occurred_on <= to_date,
                )
                .group_by(CostEntry.work_unit_id)
            )
        ).all()
    )
    by_partner: dict[uuid.UUID, dict] = {}
    for project_id, partner_id, status in projects:
        partner = by_partner.setdefault(partner_id, {"ids": [], "running": 0, "paid": Decimal(0)})
        partner["ids"].append(project_id)
        partner["running"] += status in RUNNING_PROJECT_STATUSES
        partner["paid"] += Decimal(str(paid.get(project_id, 0)))
    return sorted(
        (
            PartnerWork(
                organization_id=partner_id,
                projects=len(work["ids"]),
                running=work["running"],
                subcontract_costs=_round(work["paid"]),
                work_unit_ids=work["ids"],
            )
            for partner_id, work in by_partner.items()
        ),
        key=lambda p: -p.subcontract_costs,
    )
