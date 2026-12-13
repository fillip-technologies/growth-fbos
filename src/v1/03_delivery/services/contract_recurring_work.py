"""
A project made from a contract gets the contract's repeating work (S-3).

An offering can say it is delivered as repeating work (Revenue `offerings.recurring_work`, S-2).
Each worker run looks at a few projects with a contract that have not been checked yet, asks
Revenue for the contract's lines with repeating work, and makes one recurring rule per line and
item on the project. Each rule carries `source_key`, so it is made once; the project is then marked
checked (`work_units.recurring_work_checked_at`) and never looked at again. Afterwards the rules are
ordinary rules: people edit, pause or end them on the project's repeating-work list. Nothing here
is billed (billing stays on contracts).

Revenue is asked outside any transaction. When it can't answer (network error, 429, 5xx) the
project waits for the next run; a 404 (the contract is gone) marks it checked with nothing to do.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
import logging
from typing import Any, Optional
import uuid

import httpx
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from exceptions import TaskTypeNotFoundError
from models.task_template import RecurringTaskRule, TaskTemplate
from models.work_unit import WorkUnit
from services.calendars import working_calendars
from services.subject_recurring import _resolve_default_task_type_code
from services.tasks import WORK_UNIT_SUBJECT, adjusted_rule_occurrences

logger = logging.getLogger("delivery.contract_recurring_work")

RECURRING_WORK_PATH = "/api/revenue/v1/internal/contracts/{contract_id}/recurring-work"
SOURCE_TYPE = "revenue.contract_term"


class _Item(BaseModel):
    code: str
    title: str
    rrule: str
    due_in_days: int = 0
    task_type_code: Optional[str] = None
    template_code: Optional[str] = None
    owning_unit_id: Optional[uuid.UUID] = None
    assignee_rule: Optional[dict[str, Any]] = None


class _Line(BaseModel):
    contract_term_id: uuid.UUID
    offering_id: uuid.UUID
    offering_name: str
    items: list[_Item]


class _ContractWork(BaseModel):
    contract_id: uuid.UUID
    start_date: date
    end_date: Optional[date] = None
    lines: list[_Line]


@dataclass
class _Project:
    id: uuid.UUID
    organization_id: uuid.UUID
    contract_id: uuid.UUID
    owning_unit_id: Optional[uuid.UUID]


def source_key(term_id: uuid.UUID, item_code: str, work_unit_id: uuid.UUID) -> str:
    return f"{SOURCE_TYPE}:{term_id}:{item_code}:{work_unit_id}"


async def _unchecked_projects(session_factory: async_sessionmaker[AsyncSession], limit: int) -> list[_Project]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(WorkUnit.id, WorkUnit.organization_id, WorkUnit.contract_id, WorkUnit.owning_unit_id)
                .where(WorkUnit.contract_id.is_not(None), WorkUnit.recurring_work_checked_at.is_(None))
                .order_by(WorkUnit.created_at.asc(), WorkUnit.id.asc())
                .limit(limit)
            )
        ).all()
    return [_Project(*row) for row in rows]


async def _fetch(
    revenue_http: httpx.AsyncClient, internal_token: str, project: _Project
) -> tuple[Optional[_ContractWork], bool]:
    """(the contract's repeating work, whether the project is settled). (None, False): ask again later."""
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    try:
        response = await revenue_http.get(
            RECURRING_WORK_PATH.format(contract_id=project.contract_id),
            params={"organization_id": str(project.organization_id)},
            headers=headers,
        )
    except httpx.HTTPError as exc:
        logger.warning("Contract repeating work for project %s not read: %s", project.id, exc)
        return None, False
    if response.status_code == 404:
        logger.info("Project %s: contract %s not found, no repeating work", project.id, project.contract_id)
        return None, True
    if response.status_code >= 400:
        logger.warning("Contract repeating work for project %s not read: HTTP %s", project.id, response.status_code)
        return None, False
    try:
        return _ContractWork.model_validate(response.json()), True
    except (ValueError, ValidationError) as exc:
        logger.warning("Contract repeating work for project %s unreadable: %s", project.id, exc)
        return None, False


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=timezone.utc)


def _day_end(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=timezone.utc)


async def _make_rules(
    session: AsyncSession, project: _Project, work: _ContractWork, calendars, now: datetime
) -> int:
    existing_keys = set(
        (
            await session.execute(
                select(RecurringTaskRule.source_key).where(
                    RecurringTaskRule.organization_id == project.organization_id,
                    RecurringTaskRule.subject_type == WORK_UNIT_SUBJECT,
                    RecurringTaskRule.subject_id == project.id,
                    RecurringTaskRule.source_key.is_not(None),
                )
            )
        ).scalars().all()
    )
    series_start = max(now, _day_start(work.start_date)).replace(microsecond=0)
    ends_at = _day_end(work.end_date) if work.end_date else None
    made = 0
    for line in work.lines:
        for item in line.items:
            key = source_key(line.contract_term_id, item.code, project.id)
            if key in existing_keys:
                continue
            unit_id = item.owning_unit_id or project.owning_unit_id
            cal = calendars.for_unit(unit_id) if calendars else None
            try:
                occurrences = adjusted_rule_occurrences(
                    item.rrule, [], series_start, "UTC", "move_next", cal, ends_at=ends_at, max_items=5
                )
            except ValueError as exc:
                logger.warning("Project %s: repeating item %s has a bad rule (%s), skipped", project.id, item.code, exc)
                continue
            if not occurrences:
                continue

            template_id: Optional[uuid.UUID] = None
            blueprint: Optional[dict[str, Any]] = None
            if item.template_code:
                template_id = await session.scalar(
                    select(TaskTemplate.id).where(
                        TaskTemplate.organization_id == project.organization_id,
                        TaskTemplate.code == item.template_code,
                    )
                )
                if template_id is None:
                    logger.warning(
                        "Project %s: checklist template %s not found, repeating item %s skipped",
                        project.id, item.template_code, item.code,
                    )
                    continue
            else:
                try:
                    task_type_code = item.task_type_code or await _resolve_default_task_type_code(
                        session, project.organization_id
                    )
                except TaskTypeNotFoundError:
                    logger.warning("Project %s: no task type for repeating item %s, skipped", project.id, item.code)
                    continue
                blueprint = {
                    "title": item.title[:255],
                    "task_type_code": task_type_code,
                    "priority": "p3",
                    "checklist": [],
                    "attributes": {"recurring_item": item.code},
                    "labels": ["offering", item.code],
                    "owning_unit_id": str(unit_id) if unit_id else None,
                    "assignee_rule": item.assignee_rule,
                    "subject": {"type": WORK_UNIT_SUBJECT, "id": str(project.id)},
                }

            session.add(
                RecurringTaskRule(
                    id=uuid.uuid4(),
                    template_id=template_id,
                    organization_id=project.organization_id,
                    subject_type=WORK_UNIT_SUBJECT,
                    subject_id=project.id,
                    owning_unit_id=unit_id,
                    rrule=item.rrule,
                    rdates=None,
                    timezone="UTC",
                    series_start=series_start,
                    next_run_at=occurrences[0].scheduled_at,
                    ends_at=ends_at,
                    status="active",
                    assignee_rule=item.assignee_rule,
                    due_in_days=item.due_in_days,
                    labels=["offering", item.code],
                    blueprint=blueprint,
                    on_non_working_day="move_next",
                    mode="schedule",
                    created_by=None,
                    version=1,
                    source_type=SOURCE_TYPE,
                    source_id=line.contract_term_id,
                    source_key=key,
                    source_label=line.offering_name[:255],
                )
            )
            existing_keys.add(key)
            made += 1
    return made


async def _mark_checked(session: AsyncSession, project: _Project, now: datetime) -> None:
    unit = await session.get(WorkUnit, project.id)
    if unit is not None:
        unit.recurring_work_checked_at = now


async def sync_contract_recurring_work(
    session_factory: async_sessionmaker[AsyncSession],
    revenue_http: httpx.AsyncClient,
    internal_token: str,
    *,
    limit: int = 20,
) -> int:
    """Make the repeating-work rules of up to `limit` unchecked projects; returns the rules made."""
    made = 0
    for project in await _unchecked_projects(session_factory, limit):
        work, settled = await _fetch(revenue_http, internal_token, project)
        if not settled:
            continue
        calendars = await working_calendars.of(project.organization_id) if work and work.lines else None
        now = datetime.now(timezone.utc)
        async with session_factory() as session:
            try:
                count = await _make_rules(session, project, work, calendars, now) if work else 0
                await _mark_checked(session, project, now)
                await session.commit()
            except IntegrityError:
                # Another worker made the same rules first: theirs stand.
                await session.rollback()
                logger.info("Project %s: repeating work already made by another run", project.id)
                continue
        made += count
    return made
