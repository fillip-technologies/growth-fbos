"""
A retainer ending (Revenue's "End retainer", retainer plan B7): the projects made from the
contract stop on its last day.

Each project's planned end moves to that day (never later than it was), and its repeating work
(rules on the project) runs no further: no occurrence after the day, the rule ended when nothing
is left. Tasks already made are kept; the month periods close as usual once the day has passed.
"""
from datetime import date, datetime, time, timezone
import uuid

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.task_template import RecurringTaskRule
from models.work_unit import WorkUnit
from services.tasks import WORK_UNIT_SUBJECT

FINISHED = ("completed", "closed", "cancelled")


class ContractWorkEnd(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    end_date: date


class ContractWorkEnded(BaseModel):
    project_ids: list[uuid.UUID]
    rules_ended: int
    rules_shortened: int


async def end_contract_work(session: AsyncSession, contract_id: uuid.UUID, payload: ContractWorkEnd) -> ContractWorkEnded:
    projects = (await session.execute(
        select(WorkUnit).where(
            WorkUnit.organization_id == payload.organization_id,
            WorkUnit.contract_id == contract_id,
            WorkUnit.status.not_in(FINISHED),
        )
    )).scalars().all()
    for project in projects:
        if project.planned_end is None or project.planned_end > payload.end_date:
            project.planned_end = payload.end_date
            project.version = (project.version or 0) + 1

    last_moment = datetime.combine(payload.end_date, time(23, 59, 59), tzinfo=timezone.utc)
    rules = (await session.execute(
        select(RecurringTaskRule).where(
            RecurringTaskRule.organization_id == payload.organization_id,
            RecurringTaskRule.subject_type == WORK_UNIT_SUBJECT,
            RecurringTaskRule.subject_id.in_([p.id for p in projects]),
            RecurringTaskRule.status != "ended",
        )
    )).scalars().all() if projects else []
    ended = shortened = 0
    for rule in rules:
        ends_at = rule.ends_at.replace(tzinfo=timezone.utc) if rule.ends_at and rule.ends_at.tzinfo is None else rule.ends_at
        if ends_at is not None and ends_at <= last_moment:
            continue
        next_run = rule.next_run_at.replace(tzinfo=timezone.utc) if rule.next_run_at.tzinfo is None else rule.next_run_at
        rule.ends_at = last_moment
        rule.version = (rule.version or 1) + 1
        if next_run > last_moment:
            rule.status = "ended"
            ended += 1
        else:
            shortened += 1
    await session.flush()
    return ContractWorkEnded(project_ids=[p.id for p in projects], rules_ended=ended, rules_shortened=shortened)
