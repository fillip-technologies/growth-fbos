"""
Rules that repeat often (hourly, or several times a day) keep running.

The worker and `_next_occurrence_for_rule` read back 45 days so a date moved forward off a run of
holidays is not lost; those older dates must not use up the cap on how many dates are read, or the
rule finds no next date and is ended (an hourly rule has 1,080 dates in 45 days).
"""
from datetime import timedelta
import uuid

import pytest
from sqlalchemy import select

from models.task import Task
from models.task_template import RecurringTaskRule
from services import recurring
from services.tasks import _next_occurrence_for_rule
from tests.test_recurring_rw2 import sessions, utc  # noqa: F401
from tests.test_smoke import BASE, ok


def test_next_occurrence_of_frequent_rules_started_long_ago():
    now = utc(2026, 12, 10, 10, 0)

    twice_daily = _next_occurrence_for_rule(
        "FREQ=DAILY;BYHOUR=9,17;BYMINUTE=0;BYSECOND=0", [], now - timedelta(days=30), "Asia/Kolkata", now,
        strictly_after=True, policy="keep",
    )
    # 10:00 UTC is 15:30 in Kolkata, so the next one is 17:00 there (11:30 UTC).
    assert twice_daily == utc(2026, 12, 10, 11, 30)

    hourly = _next_occurrence_for_rule(
        "FREQ=HOURLY", [], now - timedelta(days=3), "UTC", now, strictly_after=True, policy="keep",
    )
    assert hourly == utc(2026, 12, 10, 11, 0)


@pytest.mark.asyncio
async def test_worker_keeps_an_hourly_rule_running(async_client, sessions, people):  # noqa: F811
    rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Hourly check {date}", "task_type_code": "task"},
                "rrule": "FREQ=HOURLY;BYMINUTE=0;BYSECOND=0",
                "timezone": "UTC",
                "starts_at": "2026-11-10T00:00:00Z",
                "on_non_working_day": "keep",
            },
        ),
        201,
    )
    rule_id = uuid.UUID(rule["id"])

    # A month after the start: the latest hour is made, and the rule stays active for the next one.
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 12, 10, 10, 5)) == 1
    async with sessions() as session:
        saved = await session.get(RecurringTaskRule, rule_id)
        assert saved.status == "active"
        assert saved.next_run_at.replace(tzinfo=None) == utc(2026, 12, 10, 11, 0).replace(tzinfo=None)

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 12, 10, 11, 5)) == 1
    async with sessions() as session:
        made = (await session.execute(select(Task).where(Task.recurring_rule_id == rule_id))).scalars().all()
        assert len(made) == 2
        assert (await session.get(RecurringTaskRule, rule_id)).status == "active"
