"""
Recurring tasks: each active rule (models/task_template.py `RecurringTaskRule`) makes a task from
its template at each occurrence of its RRULE (services/rrules.py). The worker runs this, so only
the live server makes them.

- Each occurrence makes one task: the rule's `next_run_at` moves on with a conditional update
  (WHERE next_run_at = the value read) in the transaction that saves the task, so a second runner
  finds nothing left to move.
- Missed occurrences (the worker was off) aren't made up one by one: the latest one makes a task
  when it is under a day old, older ones are skipped, and the rule moves to its first occurrence
  after now.
- A rule about a project follows it: while the project is on hold its dates pass and make no
  task; once the project has ended (completed, closed, cancelled) the rule ends.
- A rule whose series is over, or past its `ends_at`, ends. A rule that can't be read any more
  (its time zone was removed) ends too, and says so in the log.
"""
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.task import Task
from models.task_template import RecurringTaskRule
from services.assignees import PeopleDirectory
from services.calendars import working_calendars
from services.task_profiles import as_utc
from services.tasks import (
    PROJECT_ENDS_RULES,
    PROJECT_PAUSES_RULES,
    adjusted_rule_occurrences,
    create_recurring_task,
    rule_project_status,
)

logger = logging.getLogger("delivery.recurring")

# The latest missed occurrence still makes a task when it is at most this old.
CATCH_UP = timedelta(hours=24)
BATCH_SIZE = 100


async def _move(
    session: AsyncSession, rule: RecurringTaskRule, read_next: datetime, following: Optional[datetime], ran_at: Optional[datetime]
) -> bool:
    """Moves the rule on (or ends it), unless another runner already did: whether this one did."""
    values: dict = {"next_run_at": following or read_next, "status": "active" if following else "ended"}
    if ran_at is not None:
        values["last_run_at"] = ran_at
    moved = await session.execute(
        update(RecurringTaskRule)
        .where(
            RecurringTaskRule.id == rule.id,
            RecurringTaskRule.status == "active",
            RecurringTaskRule.next_run_at == read_next,
        )
        .values(**values)
    )
    return moved.rowcount == 1


async def _run_rule(
    session: AsyncSession,
    people: PeopleDirectory,
    rule: RecurringTaskRule,
    now: datetime,
    *,
    revenue=None,
    people_hr=None,
) -> bool:
    now = as_utc(now)
    read_next = rule.next_run_at
    ends = as_utc(rule.ends_at) if rule.ends_at else None
    project_status = await rule_project_status(session, rule)
    if project_status in PROJECT_ENDS_RULES:
        await _move(session, rule, read_next, None, None)
        return False
    project_paused = project_status in PROJECT_PAUSES_RULES

    # In after_done mode, never spawn a task while any earlier task for this rule is still open.
    if (rule.mode or "schedule") == "after_done":
        if ends is not None and now > ends:
            await _move(session, rule, read_next, None, None)
            return False
        open_task = await session.scalar(
            select(Task.id).where(
                Task.organization_id == rule.organization_id,
                Task.recurring_rule_id == rule.id,
                Task.status.notin_(("done", "cancelled")),
            ).limit(1)
        )
        if open_task is not None:
            return False

    tz_name = rule.timezone or "UTC"
    series_start = as_utc(rule.series_start or rule.next_run_at)
    raw_rdates = [as_utc(datetime.fromisoformat(d)) if isinstance(d, str) else as_utc(d) for d in (rule.rdates or [])]
    calendars = await working_calendars.of(rule.organization_id)
    cal = calendars.for_unit(rule.owning_unit_id) if calendars else None
    policy = rule.on_non_working_day or "move_next"

    try:
        read_next_utc = as_utc(read_next)
        scan_from = max(series_start, min(read_next_utc, now) - timedelta(days=45))
        window = adjusted_rule_occurrences(
            rule.rrule,
            raw_rdates,
            series_start,
            tz_name,
            policy,
            cal,
            after_raw=scan_from,
            ends_at=ends,
            max_items=200,
            # Only what can still be made (the latest within CATCH_UP) and the next date count.
            count_from=max(read_next_utc, now - CATCH_UP),
        )
    except ValueError as exc:
        logger.warning("Recurring rule %s can't be read and is ended: %s", rule.id, exc)
        await _move(session, rule, read_next, None, None)
        return False

    due = [adj.scheduled_at for adj in window if read_next_utc <= adj.scheduled_at <= now]
    latest = due[-1] if due else None
    future = [adj.scheduled_at for adj in window if adj.scheduled_at > now]
    following = future[0] if future else None
    if following is not None and ends is not None and following > ends:
        following = None
    make = latest is not None and now - latest <= CATCH_UP and (ends is None or latest <= ends) and not project_paused

    if not await _move(session, rule, read_next, following, now if make else None):
        return False
    if not make:
        return False
    assert latest is not None
    zone = ZoneInfo(tz_name)
    local_day = latest.astimezone(zone).date()
    return (
        await create_recurring_task(
            session, people, rule, latest, local_day, now, revenue=revenue, people_hr=people_hr
        )
        is not None
    )


async def run_due_rules(
    session_factory: async_sessionmaker[AsyncSession],
    people: PeopleDirectory,
    now: Optional[datetime] = None,
    *,
    revenue=None,
    people_hr=None,
) -> int:
    """One run over the rules that are due; each in its own short transaction. Returns how many tasks were made."""
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        due_rows = (
            await session.execute(
                select(RecurringTaskRule.id, RecurringTaskRule.organization_id)
                .where(RecurringTaskRule.status == "active", RecurringTaskRule.next_run_at <= now)
                .order_by(RecurringTaskRule.next_run_at, RecurringTaskRule.id)
                .limit(BATCH_SIZE)
            )
        ).all()

    # Warm calendars outside database transactions so `_run_rule` never waits on HTTP inside a transaction.
    for org_id in {row[1] for row in due_rows}:
        await working_calendars.of(org_id)

    made = 0
    for rule_id, _ in due_rows:
        async with session_factory() as session:
            rule = await session.get(RecurringTaskRule, rule_id)
            if rule is None or rule.status != "active":
                continue
            if await _run_rule(session, people, rule, now, revenue=revenue, people_hr=people_hr):
                made += 1
            await session.commit()
    if made:
        logger.info("Made %d recurring tasks", made)
    return made
