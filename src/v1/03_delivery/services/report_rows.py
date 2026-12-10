"""
Internal `tasks` report rows reusing Delivery's exact list-screen visibility helper (`task_view`).
"""

from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import OrgUnitsUnavailableError, PeopleNamesUnavailableError, PermissionDeniedError, ValidationFailedError
from models.task import Task
from models.task_template import TaskType
from models.work_unit import WorkUnit
import permissions
from services.identity_client import Actor, OrgUnit
from services.names import NAMES_CHUNK
from services.tasks import TaskFilters, _day_start, _filtered_tasks
from services.views import task_view

DateField = Literal["due", "created", "completed"]


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def _chunked_people_names(identity, org_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    unique = list(dict.fromkeys(user_ids))
    names: dict[uuid.UUID, str] = {}
    for start in range(0, len(unique), NAMES_CHUNK):
        chunk = unique[start : start + NAMES_CHUNK]
        try:
            names.update(await identity.people_names(org_id, chunk))
        except PeopleNamesUnavailableError:
            continue
    return names


async def _chunked_org_units(identity, org_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, OrgUnit]:
    unique = list(dict.fromkeys(unit_ids))
    units: dict[uuid.UUID, OrgUnit] = {}
    for start in range(0, len(unique), NAMES_CHUNK):
        chunk = unique[start : start + NAMES_CHUNK]
        try:
            units.update(await identity.org_units(org_id, chunk))
        except OrgUnitsUnavailableError:
            continue
    return units


async def list_task_report_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    *,
    identity,
    date_field: DateField = "due",
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    team: Optional[str] = None,
    status: Optional[str] = None,
    assignee: Optional[str] = None,
    after: Optional[str] = None,
    limit: int = 500,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    if not actor.has(permissions.TASK_READ):
        raise PermissionDeniedError(permissions.TASK_READ)
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to_date", "'to_date' must be on or after 'from_date'")

    view = await task_view(session, actor, people=identity)

    # Resolve team / assignee filter strings to IDs (only among visible records) before keyset paging.
    owning_unit_id: Optional[uuid.UUID] = None
    matching_unit_ids: Optional[list[uuid.UUID]] = None
    if team and team.strip():
        raw_team = team.strip()
        try:
            owning_unit_id = uuid.UUID(raw_team)
        except ValueError:
            base_vis = _filtered_tasks(org_id, actor.user_id, TaskFilters(view=view))
            distinct_units = [
                uid for uid in (await session.execute(base_vis.with_only_columns(Task.owning_unit_id).distinct())).scalars().all()
                if uid is not None
            ]
            unit_map = await _chunked_org_units(identity, org_id, distinct_units)
            needle = raw_team.lower()
            matching_unit_ids = [
                uid for uid, unit in unit_map.items()
                if needle in unit.name.lower() or (unit.code and needle in unit.code.lower())
            ]

    assignee_param: Optional[str] = None
    matching_assignee_ids: Optional[list[uuid.UUID]] = None
    if assignee and assignee.strip():
        raw_assignee = assignee.strip()
        try:
            assignee_param = str(uuid.UUID(raw_assignee))
        except ValueError:
            base_vis = _filtered_tasks(org_id, actor.user_id, TaskFilters(view=view))
            distinct_assignees = [
                uid for uid in (await session.execute(base_vis.with_only_columns(Task.assignee_user_id).distinct())).scalars().all()
                if uid is not None
            ]
            name_map = await _chunked_people_names(identity, org_id, distinct_assignees)
            needle = raw_assignee.lower()
            matching_assignee_ids = [uid for uid, name in name_map.items() if needle in name.lower()]

    filters = TaskFilters(
        owning_unit_id=owning_unit_id,
        assignee=assignee_param,
        statuses=[status] if status and status.strip() else None,
        due_from=from_date if date_field == "due" else None,
        due_to=to_date if date_field == "due" else None,
        view=view,
    )
    query = _filtered_tasks(org_id, actor.user_id, filters)

    if matching_unit_ids is not None:
        query = query.where(Task.owning_unit_id.in_(matching_unit_ids))
    if matching_assignee_ids is not None:
        query = query.where(Task.assignee_user_id.in_(matching_assignee_ids))

    if date_field == "created":
        if from_date is not None:
            query = query.where(Task.created_at >= _day_start(from_date))
        if to_date is not None:
            query = query.where(Task.created_at < _day_start(to_date + timedelta(days=1)))
    elif date_field == "completed":
        if from_date is not None:
            query = query.where(Task.completed_at >= _day_start(from_date))
        if to_date is not None:
            query = query.where(Task.completed_at < _day_start(to_date + timedelta(days=1)))

    if after:
        try:
            after_id = uuid.UUID(after)
        except ValueError as exc:
            raise ValidationFailedError("after", "Invalid 'after' cursor.") from exc
        query = query.where(Task.id > after_id)

    tasks = list((await session.execute(query.order_by(Task.id.asc()).limit(limit + 1))).scalars().all())
    has_more = len(tasks) > limit
    page_tasks = tasks[:limit]
    next_after = str(page_tasks[-1].id) if has_more and page_tasks else None

    if not page_tasks:
        return [], None

    work_unit_ids = {t.work_unit_id for t in page_tasks if t.work_unit_id is not None}
    project_names = (
        dict(
            (
                await session.execute(
                    select(WorkUnit.id, WorkUnit.name).where(
                        WorkUnit.organization_id == org_id, WorkUnit.id.in_(work_unit_ids)
                    )
                )
            ).all()
        )
        if work_unit_ids
        else {}
    )

    type_ids = {t.task_type_id for t in page_tasks}
    type_names = (
        dict(
            (await session.execute(select(TaskType.id, TaskType.name).where(TaskType.id.in_(type_ids)))).all()
        )
        if type_ids
        else {}
    )

    team_ids = [t.owning_unit_id for t in page_tasks if t.owning_unit_id is not None]
    teams = await _chunked_org_units(identity, org_id, team_ids) if team_ids else {}

    user_ids: list[uuid.UUID] = []
    for t in page_tasks:
        if t.assignee_user_id is not None:
            user_ids.append(t.assignee_user_id)
        if t.reviewer_user_id is not None:
            user_ids.append(t.reviewer_user_id)
    user_names = await _chunked_people_names(identity, org_id, user_ids) if user_ids else {}

    rows: list[dict[str, Any]] = []
    for t in page_tasks:
        if t.completed_at is not None and t.due_at is not None:
            on_time: Optional[bool] = _naive_utc(t.completed_at) <= _naive_utc(t.due_at)
        else:
            on_time = None
        rows.append(
            {
                "code": t.code,
                "title": t.title,
                "project_name": project_names.get(t.work_unit_id) if t.work_unit_id else None,
                "team_name": teams[t.owning_unit_id].name if t.owning_unit_id and t.owning_unit_id in teams else None,
                "assignee_name": user_names.get(t.assignee_user_id) if t.assignee_user_id else None,
                "reviewer_name": user_names.get(t.reviewer_user_id) if t.reviewer_user_id else None,
                "task_type_name": type_names.get(t.task_type_id),
                "priority": t.priority,
                "status": t.status,
                "start_at": t.start_at.isoformat() if t.start_at else None,
                "due_at": t.due_at.isoformat() if t.due_at else None,
                "completed_at": t.completed_at.isoformat() if t.completed_at else None,
                "on_time": on_time,
                "estimate_hours": round(t.estimate_minutes / 60.0, 2) if t.estimate_minutes is not None else None,
                "logged_hours": round((t.logged_minutes or 0) / 60.0, 2),
                "progress_pct": int(t.progress_pct or 0),
            }
        )
    return rows, next_after
