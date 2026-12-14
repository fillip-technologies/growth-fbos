"""
How each month of an ongoing project went (GET /work-units/{id}/periods).

Per month: its tasks done, cancelled, still open (missed, once the month is over) and carried over
into the open month; and per repeating rule, how many of its tasks are done out of how many it is
expected to make that month ("9 of 12 posts"). For a month that is over, expected is what the rule
made. For the open month it is what the rule made so far plus the dates it still has before the
month ends, unless the rule or the project is paused, or the rule makes its next task only when
the last one is done (then only what it made).
"""
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from models.task_template import RecurringTaskRule, TaskTemplate
from models.work_unit import WorkUnit, WorkUnitPeriod
from schemas.work_units import PeriodResponse, PeriodRuleCounts, PeriodTaskCounts
from services.periods import FINISHED_TASK_STATUSES
from services.task_profiles import as_utc
from services.tasks import ONGOING_PAUSES_RULES, WORK_UNIT_SUBJECT, _parse_rule_rdates, adjusted_rule_occurrences

# A month holds at most 31 days; a rule repeating hourly makes far fewer than this a month.
_MAX_DATES_IN_A_MONTH = 31 * 24 * 4


async def list_periods(
    session: AsyncSession,
    work_unit: WorkUnit,
    limit: int,
    now: Optional[datetime] = None,
    month: Optional[date] = None,
    stream_id: Optional[uuid.UUID] = None,
) -> list[PeriodResponse]:
    """
    The project's months, newest first, with how their tasks went (only `month`, its 1st, when
    given). With `stream_id` (one of its workstreams), only that workstream's tasks and rules count.
    """
    now = as_utc(now or datetime.now(timezone.utc))
    query = select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == work_unit.id)
    if month is not None:
        query = query.where(WorkUnitPeriod.month == month)
    periods = (await session.execute(query.order_by(WorkUnitPeriod.month.desc()).limit(limit))).scalars().all()
    if not periods:
        return []

    period_ids = [p.id for p in periods]
    by_rule = await _counts_by_rule(session, period_ids, stream_id)
    made_by = {rule_id for (_, rule_id) in by_rule if rule_id is not None}
    rules = await _rules(session, made_by | await _active_rule_ids(session, work_unit, stream_id))
    titles = await _rule_titles(session, rules.values())
    carried_over = await _carried_over(session, work_unit.id, stream_id)
    project_paused = work_unit.status in ONGOING_PAUSES_RULES

    responses = []
    for period in periods:
        closed = period.status == "closed"
        rows = {rule_id: counts for (pid, rule_id), counts in by_rule.items() if pid == period.id}
        total = sum(c[0] for c in rows.values())
        done = sum(c[1] for c in rows.values())
        cancelled = sum(c[2] for c in rows.values())
        still_open = total - done - cancelled

        rule_counts = []
        rule_ids = set(rows) - {None}
        if not closed:
            rule_ids |= {r.id for r in rules.values() if r.status == "active"}
        for rule_id in sorted(rule_ids, key=lambda rid: titles.get(rid, "")):
            made, made_done, _ = rows.get(rule_id, (0, 0, 0))
            rule = rules.get(rule_id)
            expected = made
            if not closed and rule is not None and not project_paused:
                expected += _dates_left(rule, period, now)
            rule_counts.append(
                PeriodRuleCounts(
                    rule_id=rule_id, title=titles.get(rule_id, ""), done=made_done, made=made, expected=expected,
                    task_key=template_task_key(rule),
                )
            )

        delivery_status = (
            ("incomplete" if still_open > 0 else "completed")
            if closed
            else ("paused" if work_unit.status == "on_hold" else "in_progress")
        )
        expected_total = (total - cancelled) + sum(max(0, r.expected - r.made) for r in rule_counts)
        responses.append(
            PeriodResponse(
                id=period.id,
                month=period.month,
                label=period.month.strftime("%B %Y"),
                starts_on=period.starts_on,
                ends_on=period.ends_on,
                status=period.status,
                delivery_status=delivery_status,
                closed_at=period.closed_at,
                tasks=PeriodTaskCounts(
                    total=total,
                    done=done,
                    cancelled=cancelled,
                    open=0 if closed else still_open,
                    missed=still_open if closed else 0,
                    carried_over=0 if closed else carried_over,
                    expected_total=expected_total,
                ),
                rules=rule_counts,
            )
        )
    return responses


async def _counts_by_rule(
    session: AsyncSession, period_ids: list[uuid.UUID], stream_id: Optional[uuid.UUID] = None
) -> dict[tuple[uuid.UUID, Optional[uuid.UUID]], tuple[int, int, int]]:
    """(period, rule) -> (tasks, done, cancelled); only one workstream's tasks with `stream_id`."""
    of_stream = [Task.work_unit_id == stream_id] if stream_id is not None else []
    rows = (
        await session.execute(
            select(
                Task.period_id,
                Task.recurring_rule_id,
                func.count(),
                func.sum(case((Task.status == "done", 1), else_=0)),
                func.sum(case((Task.status == "cancelled", 1), else_=0)),
            )
            .where(Task.period_id.in_(period_ids), *of_stream)
            .group_by(Task.period_id, Task.recurring_rule_id)
        )
    ).all()
    return {(pid, rid): (int(total), int(done or 0), int(cancelled or 0)) for pid, rid, total, done, cancelled in rows}


async def _active_rule_ids(
    session: AsyncSession, work_unit: WorkUnit, stream_id: Optional[uuid.UUID] = None
) -> set[uuid.UUID]:
    if stream_id is not None:
        subject_ids = [stream_id]
    else:
        stream_ids = (
            await session.scalars(select(WorkUnit.id).where(WorkUnit.parent_work_unit_id == work_unit.id))
        ).all()
        subject_ids = [work_unit.id, *stream_ids]
    return set(
        (
            await session.execute(
                select(RecurringTaskRule.id).where(
                    RecurringTaskRule.organization_id == work_unit.organization_id,
                    RecurringTaskRule.subject_type == WORK_UNIT_SUBJECT,
                    RecurringTaskRule.subject_id.in_(subject_ids),
                    RecurringTaskRule.status == "active",
                )
            )
        ).scalars()
    )


# Rules made from a project template's repeating task (services/template_installs.py; not imported:
# template_installs imports work_units, which imports this module).
TEMPLATE_TASK_SOURCE = "delivery.template_task"


def template_task_key(rule: Optional[RecurringTaskRule]) -> Optional[str]:
    """The template task key in a rule's source key ("delivery.template_task:{version}:{key}:{project}")."""
    if rule is None or rule.source_type != TEMPLATE_TASK_SOURCE or not rule.source_key:
        return None
    parts = rule.source_key.split(":")
    return parts[2] if len(parts) == 4 and parts[2] else None


async def _rules(session: AsyncSession, rule_ids: set[uuid.UUID]) -> dict[uuid.UUID, RecurringTaskRule]:
    if not rule_ids:
        return {}
    found = (await session.execute(select(RecurringTaskRule).where(RecurringTaskRule.id.in_(rule_ids)))).scalars()
    return {rule.id: rule for rule in found}


async def _rule_titles(session: AsyncSession, rules) -> dict[uuid.UUID, str]:
    rules = list(rules)
    template_ids = {r.template_id for r in rules if r.template_id is not None}
    templates = (
        dict((await session.execute(select(TaskTemplate.id, TaskTemplate.title_template).where(TaskTemplate.id.in_(template_ids)))).all())
        if template_ids
        else {}
    )
    return {r.id: (r.blueprint or {}).get("title") or templates.get(r.template_id) or "" for r in rules}


async def _carried_over(session: AsyncSession, work_unit_id: uuid.UUID, stream_id: Optional[uuid.UUID] = None) -> int:
    """Tasks still open from months that are over (only one workstream's with `stream_id`)."""
    of_stream = [Task.work_unit_id == stream_id] if stream_id is not None else []
    return int(
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .join(WorkUnitPeriod, WorkUnitPeriod.id == Task.period_id)
            .where(
                WorkUnitPeriod.work_unit_id == work_unit_id,
                Task.status.notin_(FINISHED_TASK_STATUSES),
                WorkUnitPeriod.status == "closed",
                *of_stream,
            )
        )
        or 0
    )


def _dates_left(rule: RecurringTaskRule, period: WorkUnitPeriod, now: datetime) -> int:
    """The dates an active, scheduled rule still has in the month, from its next one on."""
    if rule.status != "active" or (rule.mode or "schedule") != "schedule":
        return 0
    zone = ZoneInfo(rule.timezone or "UTC")
    month_end = datetime.combine(period.ends_on + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
    next_run = as_utc(rule.next_run_at)
    if next_run >= month_end:
        return 0
    try:
        dates = adjusted_rule_occurrences(
            rule.rrule,
            _parse_rule_rdates(rule),
            as_utc(rule.series_start or rule.next_run_at),
            rule.timezone or "UTC",
            rule.on_non_working_day or "move_next",
            None,
            after_raw=next_run - timedelta(seconds=1),
            up_to_raw=month_end,
            ends_at=as_utc(rule.ends_at) if rule.ends_at else None,
            max_items=_MAX_DATES_IN_A_MONTH,
            count_from=next_run,
        )
    except ValueError:
        return 0
    return sum(1 for d in dates if next_run <= d.scheduled_at < month_end)
