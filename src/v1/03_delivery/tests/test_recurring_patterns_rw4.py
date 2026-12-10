"""Tests for RW-4: full W2 recurring schedule pattern matrix, end rules, pause/resume, permissions, and legacy compatibility."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import select

import permissions
from models.task import Task
from models.task_template import RecurringTaskRule, TaskTemplate
from services import recurring
from services.calendars import working_calendars
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import act_as
from tests.test_recurring_rw2 import FakeWorkCalendars, sessions, utc  # noqa: F401
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio


def _mon_fri():
    return {
        "mon": [["09:00", "18:00"]],
        "tue": [["09:00", "18:00"]],
        "wed": [["09:00", "18:00"]],
        "thu": [["09:00", "18:00"]],
        "fri": [["09:00", "18:00"]],
        "sat": [],
        "sun": [],
    }


async def _preview_dates(client, payload: dict) -> tuple[list[str], str]:
    res = await ok(await client.post(f"{BASE}/recurring-task-rules/preview", json=payload))
    return [d["local_date"] for d in res["dates"]], res["summary"]


async def test_w2_pattern_matrix_weekly_monthly_quarterly_yearly_and_custom(async_client):
    # Without working-day shift (keep) to verify exact RFC 5545 + dateutil expansion across every W2 picker row
    cases = [
        (
            "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-10-01T00:00:00Z",
            ["2026-10-05", "2026-10-12", "2026-10-19", "2026-10-26"],
            "Every Monday at 09:00",
        ),
        (
            "FREQ=WEEKLY;BYDAY=MO,WE;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-10-01T00:00:00Z",
            ["2026-10-05", "2026-10-07", "2026-10-12", "2026-10-14"],
            "Mon, Wed",
        ),
        (
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE,FR;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-10-05T00:00:00Z",
            ["2026-10-05", "2026-10-07", "2026-10-09", "2026-10-19"],
            "Every 2 weeks on Mon, Wed, Fri",
        ),
        (
            "FREQ=MONTHLY;BYMONTHDAY=5,20;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-10-01T00:00:00Z",
            ["2026-10-05", "2026-10-20", "2026-11-05", "2026-11-20"],
            "5th and 20th",
        ),
        (
            "FREQ=MONTHLY;BYMONTHDAY=28,29;BYSETPOS=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-01-01T00:00:00Z",
            ["2026-01-29", "2026-02-28", "2026-03-29", "2026-04-29"],
            "29th (or last day)",
        ),
        (
            "FREQ=MONTHLY;BYMONTHDAY=28,29,30;BYSETPOS=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-01-01T00:00:00Z",
            ["2026-01-30", "2026-02-28", "2026-03-30", "2026-04-30"],
            "30th (or last day)",
        ),
        (
            "FREQ=MONTHLY;BYMONTHDAY=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-01-01T00:00:00Z",
            ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30"],
            "Last day of every month",
        ),
        (
            "FREQ=MONTHLY;BYDAY=2SA,4SA;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-10-01T00:00:00Z",
            ["2026-10-10", "2026-10-24", "2026-11-14", "2026-11-28"],
            "2nd Saturday and 4th Saturday",
        ),
        (
            "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-10-01T00:00:00Z",
            ["2026-10-30", "2026-11-30", "2026-12-31", "2027-01-29"],
            "last weekday",
        ),
        (
            "FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-01-01T00:00:00Z",
            ["2026-01-01", "2026-04-01", "2026-07-01", "2026-10-01"],
            "Every quarter on the 1st",
        ),
        (
            "FREQ=MONTHLY;INTERVAL=6;BYMONTHDAY=15;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-01-01T00:00:00Z",
            ["2026-01-15", "2026-07-15", "2027-01-15", "2027-07-15"],
            "Every 6 months on the 15th",
        ),
        (
            "FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=31;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "2026-01-01T00:00:00Z",
            ["2026-03-31", "2027-03-31", "2028-03-31", "2029-03-31"],
            "Every year on March 31",
        ),
    ]
    for rrule, starts_at, expected_dates, expected_phrase in cases:
        dates, summary = await _preview_dates(
            async_client,
            {
                "rrule": rrule,
                "timezone": "Asia/Kolkata",
                "starts_at": starts_at,
                "on_non_working_day": "keep",
                "limit": 4,
            },
        )
        assert dates == expected_dates, f"Failed pattern {rrule}: got {dates}"
        assert expected_phrase in summary, f"Summary mismatch for {rrule}: {summary}"

    # Combined RRULE + custom rdates merges chronologically without duplicates
    combined, comb_summary = await _preview_dates(
        async_client,
        {
            "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "rdates": ["2026-10-05T03:30:00Z", "2026-10-08T03:30:00Z"],
            "timezone": "Asia/Kolkata",
            "starts_at": "2026-10-01T00:00:00Z",
            "on_non_working_day": "keep",
            "limit": 4,
        },
    )
    assert combined == ["2026-10-05", "2026-10-08", "2026-10-12", "2026-10-19"]
    assert "+2 custom dates" in comb_summary


async def test_last_working_day_holiday_shift_end_limits_and_pause_resume(async_client, db_session, sessions, people):
    cal_id = uuid.uuid4()
    fake = FakeWorkCalendars(
        {
            "company_calendar_id": str(cal_id),
            "calendars": [
                {
                    "id": str(cal_id),
                    "timezone": "Asia/Kolkata",
                    "weekly_hours": _mon_fri(),
                    # Oct 30 2026 is Friday (last weekday of Oct), Oct 31 is Sat, Nov 30 is Mon, Dec 31 is Thu
                    "holidays": [{"date": "2026-10-30", "name": "Closing Eve Holiday", "is_half_day": False}],
                    "working_days": [],
                }
            ],
            "unit_calendars": {},
        }
    )
    working_calendars.start(fake)
    try:
        # "Last working day": BYMONTHDAY=-1 + move_previous shifts Sat Oct 31 -> Fri Oct 30 (holiday) -> Thu Oct 29!
        dates, _ = await _preview_dates(
            async_client,
            {
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-01T00:00:00Z",
                "on_non_working_day": "move_previous",
                "limit": 3,
            },
        )
        assert dates == ["2026-10-29", "2026-11-30", "2026-12-31"]

        # End after N (COUNT=3) creates exactly 3 tasks then marks rule ended
        count_rule = await ok(
            await async_client.post(
                f"{BASE}/recurring-task-rules",
                json={
                    "blueprint": {"title": "Counted #{date}", "task_type_code": "task"},
                    "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0;COUNT=3",
                    "timezone": "Asia/Kolkata",
                    "starts_at": "2026-10-05T00:00:00Z",
                },
            ),
            201,
        )
        cid = uuid.UUID(count_rule["id"])
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 12, 4, 0)) == 1
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 19, 4, 0)) == 1
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 26, 4, 0)) == 0
        async with sessions() as session:
            assert (await session.get(RecurringTaskRule, cid)).status == "ended"
            created = list((await session.execute(select(Task).where(Task.recurring_rule_id == cid))).scalars().all())
            assert len(created) == 3

        # End on date (`ends_at`): future Monday Nov 2026 > ends_at ends rule
        dated_rule = await ok(
            await async_client.post(
                f"{BASE}/recurring-task-rules",
                json={
                    "blueprint": {"title": "Bounded #{date}", "task_type_code": "task"},
                    "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                    "timezone": "Asia/Kolkata",
                    "starts_at": "2026-10-05T00:00:00Z",
                    "ends_at": "2026-10-13T00:00:00Z",
                },
            ),
            201,
        )
        did = uuid.UUID(dated_rule["id"])
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 12, 4, 0)) == 1
        async with sessions() as session:
            assert (await session.get(RecurringTaskRule, did)).status == "ended"

        # Pause & resume skips missed occurrences (future schedule after now)
        pausable = await ok(
            await async_client.post(
                f"{BASE}/recurring-task-rules",
                json={
                    "blueprint": {"title": "Pausable #{date}", "task_type_code": "task"},
                    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                    "timezone": "Asia/Kolkata",
                    "starts_at": "2026-10-01T00:00:00Z",
                    "on_non_working_day": "keep",
                },
            ),
            201,
        )
        paused = await ok(
            await async_client.patch(
                f"{BASE}/recurring-task-rules/{pausable['id']}",
                headers={"If-Match": f'"{pausable["version"]}"'},
                json={"status": "paused"},
            )
        )
        # Running worker while paused skips
        assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 2, 4, 0)) == 0
        resumed = await ok(
            await async_client.patch(
                f"{BASE}/recurring-task-rules/{pausable['id']}",
                headers={"If-Match": f'"{paused["version"]}"'},
                json={"status": "active"},
            )
        )
        # Resuming jumps next_run_at strictly into the future (> now), skipping past Oct dates
        assert datetime.fromisoformat(resumed["next_run_at"]).replace(tzinfo=timezone.utc) > utc(2026, 10, 15, 0, 0)
    finally:
        working_calendars.start(None)


async def test_legacy_template_rules_unchanged_and_security_isolated(async_client, db_session, sessions, people, act_as):
    team = uuid.uuid4()
    people.add("Dev", team)
    client_ref = uuid.uuid4()

    tpl = await ok(
        await async_client.post(
            f"{BASE}/task-templates",
            json={
                "code": "legacy_weekly_rw4",
                "task_type_code": "task",
                "title_template": "Legacy Report {date}",
                "default_priority": "p2",
            },
        ),
        201,
    )
    assert tpl["code"] == "legacy_weekly_rw4"

    legacy_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "template_code": "legacy_weekly_rw4",
                "subject": {"type": "client", "id": str(client_ref)},
                "owning_unit_id": str(team),
                "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
            },
        ),
        201,
    )
    lid = uuid.UUID(legacy_rule["id"])
    assert legacy_rule["template_code"] == "legacy_weekly_rw4"
    assert legacy_rule["blueprint"] is None

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
    async with sessions() as session:
        rows = list((await session.execute(select(Task).where(Task.recurring_rule_id == lid))).scalars().all())
        assert len(rows) == 1
        assert rows[0].title == "Legacy Report 2026-10-05"
        assert rows[0].template_id == uuid.UUID(tpl["id"])

    # Permission check + cross-tenant isolation
    no_perm = act_as(Actor(user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="NoPerm", permissions=frozenset()))
    assert (await no_perm.post(f"{BASE}/recurring-task-rules/preview", json={"rrule": "FREQ=DAILY;BYHOUR=9", "starts_at": "2026-10-01T00:00:00Z"})).status_code == 403

    org2 = act_as(Actor(user_id=uuid.uuid4(), organization_id=uuid.uuid4(), user_type="client_admin", name="Org2", is_superuser=True))
    assert (await org2.get(f"{BASE}/recurring-task-rules/{lid}")).status_code == 404
