"""Tests for RW-3: schedule preview endpoint, 29-31 short-month guard, custom dates summary, and personal permissions."""

from datetime import datetime, timezone
import uuid

import pytest

import permissions
from models.task_template import RecurringTaskRule
from services import recurring
from services.calendars import working_calendars
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import act_as
from tests.test_recurring_rw2 import FakeWorkCalendars, sessions  # noqa: F401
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


async def test_preview_endpoint_holidays_summary_and_permissions(async_client, act_as):
    cal_id = uuid.uuid4()
    fake = FakeWorkCalendars(
        {
            "company_calendar_id": str(cal_id),
            "calendars": [
                {
                    "id": str(cal_id),
                    "timezone": "Asia/Kolkata",
                    "weekly_hours": _mon_fri(),
                    "holidays": [{"date": "2026-10-02", "name": "Gandhi Jayanti", "is_half_day": False}],
                    "working_days": [],
                }
            ],
            "unit_calendars": {},
        }
    )
    working_calendars.start(fake)
    try:
        # Daily Oct 1..Oct 6 IST with move_next -> Oct 2 (holiday) -> Oct 5 (Mon), Oct 3 (Sat) + Oct 4 (Sun) collapse to Oct 5!
        res = await ok(
            await async_client.post(
                f"{BASE}/recurring-task-rules/preview",
                json={
                    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                    "timezone": "Asia/Kolkata",
                    "starts_at": "2026-10-01T00:00:00Z",
                    "on_non_working_day": "move_next",
                    "mode": "after_done",
                    "limit": 4,
                },
            )
        )
        assert [d["local_date"] for d in res["dates"]] == ["2026-10-01", "2026-10-05", "2026-10-06", "2026-10-07"]
        assert res["dates"][1]["moved_from"] == "2026-10-02"
        assert res["dates"][1]["non_working_reason"] == "holiday"
        assert "Every day at 09:00" in res["summary"]
        assert "next starts after done" in res["summary"]

        # move_previous on Oct 7 Wed holiday vs keep -> test custom dates only too
        custom = await ok(
            await async_client.post(
                f"{BASE}/recurring-task-rules/preview",
                json={
                    "rdates": ["2026-10-02T03:30:00Z", "2026-10-10T03:30:00Z"],
                    "timezone": "Asia/Kolkata",
                    "starts_at": "2026-10-01T00:00:00Z",
                    "on_non_working_day": "move_previous",
                },
            )
        )
        assert [d["local_date"] for d in custom["dates"]] == ["2026-10-01", "2026-10-09"]
        assert "On 2 custom dates" in custom["summary"]

        # Permission denied without delivery.task.read
        no_read = act_as(
            Actor(
                user_id=uuid.uuid4(),
                organization_id=TEST_ORG_ID,
                user_type="employee",
                name="NoRead",
                permissions=frozenset(),
            )
        )
        denied = await no_read.post(
            f"{BASE}/recurring-task-rules/preview",
            json={"rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", "starts_at": "2026-10-01T00:00:00Z"},
        )
        assert denied.status_code == 403

        # Second org isolation: org2 does not share org1's holiday calendar on preview
        org2_client = act_as(
            Actor(
                user_id=uuid.uuid4(),
                organization_id=uuid.uuid4(),
                user_type="client_admin",
                name="Org2",
                is_superuser=True,
            )
        )
        # Re-use empty calendar for org2 by dynamically answering per org
        async def by_org(org_id):
            return fake.payload if org_id == TEST_ORG_ID else {"company_calendar_id": None, "calendars": [], "unit_calendars": {}}

        fake.work_calendars = by_org
        org2_res = await ok(
            await org2_client.post(
                f"{BASE}/recurring-task-rules/preview",
                json={
                    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                    "timezone": "Asia/Kolkata",
                    "starts_at": "2026-10-01T00:00:00Z",
                    "on_non_working_day": "move_next",
                    "limit": 3,
                },
            )
        )
        assert [d["local_date"] for d in org2_res["dates"]] == ["2026-10-01", "2026-10-02", "2026-10-03"]
    finally:
        working_calendars.start(None)


async def test_short_month_guard_and_clamped_30th_or_last_day(async_client):
    # 1. Bare 29 / 30 / 31 monthly rules refused with 422 unless skip_short_months=True
    for day in (29, 30, 31):
        res_prev = await async_client.post(
            f"{BASE}/recurring-task-rules/preview",
            json={"rrule": f"FREQ=MONTHLY;BYMONTHDAY={day};BYHOUR=9;BYMINUTE=0", "starts_at": "2026-01-01T00:00:00Z"},
        )
        assert res_prev.status_code == 422

        res_create = await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": f"Day {day}", "task_type_code": "task"},
                "rrule": f"FREQ=MONTHLY;BYMONTHDAY={day};BYHOUR=9;BYMINUTE=0",
                "starts_at": "2026-01-01T00:00:00Z",
            },
        )
        assert res_create.status_code == 422

    # 2. Explicit skip_short_months=True allows bare BYMONTHDAY=31 and skips Feb/Apr
    allowed_skip = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules/preview",
            json={
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=31;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "starts_at": "2026-01-01T00:00:00Z",
                "skip_short_months": True,
                "on_non_working_day": "keep",
                "limit": 4,
            },
        )
    )
    assert [d["local_date"] for d in allowed_skip["dates"]] == ["2026-01-31", "2026-03-31", "2026-05-31", "2026-07-31"]

    # 3. "30th or last day" clamping (BYMONTHDAY=28,29,30;BYSETPOS=-1) passes WITHOUT skip_short_months -> Feb 28 / leap Feb 29 / Mar 30!
    clamped = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules/preview",
            json={
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=28,29,30;BYSETPOS=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "starts_at": "2026-01-01T00:00:00Z",
                "on_non_working_day": "keep",
                "limit": 4,
            },
        )
    )
    assert [d["local_date"] for d in clamped["dates"]] == ["2026-01-30", "2026-02-28", "2026-03-30", "2026-04-30"]
    assert "30th (or last day)" in clamped["summary"]

    # Leap year Feb 2028 produces 2028-02-29!
    leap = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules/preview",
            json={
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=28,29,30;BYSETPOS=-1;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "starts_at": "2028-01-01T00:00:00Z",
                "on_non_working_day": "keep",
                "limit": 3,
            },
        )
    )
    assert [d["local_date"] for d in leap["dates"]] == ["2028-01-30", "2028-02-29", "2028-03-30"]


async def test_rule_get_task_recurring_summary_and_personal_permissions(async_client, act_as, sessions, people):
    emp_id = uuid.uuid4()
    other_id = uuid.uuid4()
    team_id = uuid.uuid4()
    emp_client = act_as(
        Actor(
            user_id=emp_id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Neha",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL}),
        )
    )

    # Personal employee CANNOT create team rule -> 403
    team_denied = await emp_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "blueprint": {"title": "Team sync", "task_type_code": "task"},
            "owning_unit_id": str(team_id),
            "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0",
            "starts_at": "2026-10-05T00:00:00Z",
        },
    )
    assert team_denied.status_code == 403

    # Personal employee CAN create & pause their own personal rule
    created = await ok(
        await emp_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "My check-in", "task_type_code": "task"},
                "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
            },
        ),
        201,
    )
    assert "Every Monday at 09:00" in created["summary"]

    got = await ok(await emp_client.get(f"{BASE}/recurring-task-rules/{created['id']}"))
    assert got["id"] == created["id"]
    assert got["summary"] == created["summary"]

    # Another regular employee CANNOT view Neha's private personal rule -> 404
    other_client = act_as(
        Actor(
            user_id=other_id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Other",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL}),
        )
    )
    assert (await other_client.get(f"{BASE}/recurring-task-rules/{created['id']}")).status_code == 404
    assert (
        await other_client.patch(
            f"{BASE}/recurring-task-rules/{created['id']}",
            headers={"If-Match": f'"{created["version"]}"'},
            json={"status": "paused"},
        )
    ).status_code == 403

    # Run worker -> re-switch actor back to Neha (since act_as mutates shared app override) -> task includes recurring_summary!
    assert await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, 5, 4, 0, tzinfo=timezone.utc)) == 1
    emp_client = act_as(
        Actor(
            user_id=emp_id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Neha",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL}),
        )
    )
    mine_tasks = (await ok(await emp_client.get(f"{BASE}/tasks", params={"assignee": "me"})))["data"]
    assert len(mine_tasks) == 1
    assert mine_tasks[0]["recurring_rule_id"] == created["id"]
    assert "Every Monday at 09:00" in (mine_tasks[0]["recurring_summary"] or "")
