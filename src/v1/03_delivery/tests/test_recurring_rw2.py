"""Tests for RW-2: blueprint worker generation, WorkCalendar day policies, and after_done mode."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.task import Task
from models.task_template import RecurringTaskRule
from services import recurring
from services.calendars import working_calendars
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


class FakeWorkCalendars:
    def __init__(self, payload: dict | None = None) -> None:
        self.payload = payload or {"company_calendar_id": None, "calendars": [], "unit_calendars": {}}

    async def work_calendars(self, organization_id: uuid.UUID) -> dict:
        return dict(self.payload)


@pytest.fixture
def sessions(test_engine):
    return async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def cal_source():
    cal_id = uuid.uuid4()
    mon_fri = {
        "mon": [["09:00", "18:00"]],
        "tue": [["09:00", "18:00"]],
        "wed": [["09:00", "18:00"]],
        "thu": [["09:00", "18:00"]],
        "fri": [["09:00", "18:00"]],
        "sat": [],
        "sun": [],
    }
    fake = FakeWorkCalendars(
        {
            "company_calendar_id": str(cal_id),
            "calendars": [
                {
                    "id": str(cal_id),
                    "timezone": "Asia/Kolkata",
                    "weekly_hours": mon_fri,
                    "holidays": [{"date": "2026-10-07", "name": "Holiday Wed", "is_half_day": False}],
                    "working_days": [],
                }
            ],
            "unit_calendars": {},
        }
    )
    working_calendars.start(fake)
    yield fake
    working_calendars.start(None)


async def _created_tasks(sessions, rule_id: uuid.UUID) -> list[Task]:
    async with sessions() as session:
        rows = await session.execute(
            select(Task)
            .where(Task.recurring_rule_id == rule_id)
            .order_by(Task.created_at, Task.id)
        )
        return list(rows.scalars().all())


async def test_worker_creates_task_from_blueprint_and_personal_rule(async_client, db_session, sessions, people):
    team_id = uuid.uuid4()
    doer = people.add("Ananya", team_id)
    reviewer = people.add("Rohan")

    # Team blueprint with placeholders, description, priority, estimate, checklist, attributes, labels, due_in_days
    team_rule_res = await async_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "blueprint": {
                "title": "SEO Audit · {month_name} {year} ({date})",
                "description": "Check core vitals and crawl errors.",
                "task_type_code": "task",
                "priority": "p1",
                "estimate_minutes": 90,
                "checklist": [
                    {"text": "Run crawl", "mandatory": True},
                    {"text": "Share report", "mandatory": False},
                ],
                "attributes": {"channel": "organic", "tier": "gold"},
                "labels": ["seo", "audit"],
            },
            "owning_unit_id": str(team_id),
            "assignee_user_id": str(doer.id),
            "reviewer_user_id": str(reviewer.id),
            "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
            "timezone": "Asia/Kolkata",
            "starts_at": "2026-10-05T00:00:00Z",
            "due_in_days": 2,
        },
    )
    team_rule = await ok(team_rule_res, 201)
    team_rule_id = uuid.UUID(team_rule["id"])

    # Personal blueprint: no owning_unit_id, no subject -> defaults to creator, no placeholders in title
    personal_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {
                    "title": "Personal weekly reset",
                    "description": "Inbox zero",
                    "task_type_code": "task",
                },
                "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
            },
        ),
        201,
    )
    personal_rule_id = uuid.UUID(personal_rule["id"])

    # Oct 5 2026 03:30 UTC is 09:00 IST on Monday Oct 5
    made = await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0))
    assert made == 2

    [team_task] = await _created_tasks(sessions, team_rule_id)
    assert team_task.title == "SEO Audit · October 2026 (2026-10-05)"
    assert team_task.description == "Check core vitals and crawl errors."
    assert team_task.priority == "p1"
    assert team_task.estimate_minutes == 90
    assert team_task.attributes == {"channel": "organic", "tier": "gold", "labels": ["seo", "audit"]}
    assert team_task.owning_unit_id == team_id
    assert team_task.assignee_user_id == doer.id
    assert team_task.reviewer_user_id == reviewer.id
    assert team_task.recurring_rule_id == team_rule_id
    assert team_task.due_at == utc(2026, 10, 5, 3, 30).replace(tzinfo=None) + (utc(2026, 10, 7) - utc(2026, 10, 5))

    task_detail = await ok(await async_client.get(f"{BASE}/tasks/{team_task.id}"))
    assert task_detail["labels"] == ["seo", "audit"]
    assert [(i["text"], i["mandatory"]) for i in task_detail["checklist"]] == [("Run crawl", True), ("Share report", False)]

    [personal_task] = await _created_tasks(sessions, personal_rule_id)
    assert personal_task.title == "Personal weekly reset · 2026-10-05"
    assert personal_task.owning_unit_id is None
    assert personal_task.assignee_user_id == TEST_USER_ID
    assert personal_task.recurring_rule_id == personal_rule_id


async def test_non_working_day_policies_and_collapsing(async_client, db_session, sessions, people, cal_source):
    team_id = uuid.uuid4()
    worker = people.add("Meera", team_id)

    # 1. Daily rule starting Friday Oct 2 with move_next:
    # Oct 2 (Fri) -> Oct 2, Oct 3 (Sat) + Oct 4 (Sun) + Oct 5 (Mon) all collapse to Oct 5 (Mon)!
    # Oct 7 (Wed holiday) moves to Oct 8 (Thu), so no duplicate task runs on Oct 7.
    move_next_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Standup {date}", "task_type_code": "task"},
                "owning_unit_id": str(team_id),
                "assignee_user_id": str(worker.id),
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-02T00:00:00Z",
                "on_non_working_day": "move_next",
            },
        ),
        201,
    )
    mn_id = uuid.UUID(move_next_rule["id"])

    # Oct 2 (Fri 09:00 IST = 03:30 UTC) runs -> creates task for Oct 2, next_run_at becomes Mon Oct 5 (Sat & Sun skip to Mon!)
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 2, 4, 0)) == 1
    assert [t.title for t in await _created_tasks(sessions, mn_id)] == ["Standup 2026-10-02"]

    async with sessions() as session:
        stored = await session.get(RecurringTaskRule, mn_id)
        assert stored.next_run_at.replace(tzinfo=timezone.utc) == utc(2026, 10, 5, 3, 30)

    # Saturday Oct 3 & Sunday Oct 4 produce 0 tasks
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 3, 4, 0)) == 0
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 4, 4, 0)) == 0

    # Monday Oct 5 creates ONE collapsed task for Oct 5
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
    assert [t.title for t in await _created_tasks(sessions, mn_id)] == ["Standup 2026-10-02", "Standup 2026-10-05"]

    # 2. Holiday (Wed Oct 7): compare move_previous, move_next, and keep
    prev_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Prev holiday {date}", "task_type_code": "task"},
                "rrule": "FREQ=WEEKLY;BYDAY=WE;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-01T00:00:00Z",
                "on_non_working_day": "move_previous",
            },
        ),
        201,
    )
    # Oct 7 Wed holiday moved back to Tue Oct 6 09:00 IST = Oct 6 03:30 UTC
    assert prev_rule["next_run_at"].startswith("2026-10-06T03:30:00")

    keep_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Keep holiday {date}", "task_type_code": "task"},
                "rrule": "FREQ=WEEKLY;BYDAY=WE;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-01T00:00:00Z",
                "on_non_working_day": "keep",
            },
        ),
        201,
    )
    assert keep_rule["next_run_at"].startswith("2026-10-07T03:30:00")


async def test_after_done_waits_for_completion_across_submit_review_and_schedule_mode(
    async_client, db_session, sessions, people, cal_source
):
    reviewer = people.add("Vikram")
    await ok(
        await async_client.post(
            f"{BASE}/task-types",
            json={"code": "review_task_rw2", "name": "Reviewed Task", "requires_review": True},
        ),
        201,
    )

    # 1. after_done with COUNT=2, reviewer present -> submit enters in_review (no 2nd task yet), review(pass) completes -> 2nd task made
    rule_res = await async_client.post(
        f"{BASE}/recurring-task-rules",
        json={
            "blueprint": {"title": "Cleanup #{date}", "task_type_code": "review_task_rw2"},
            "reviewer_user_id": str(reviewer.id),
            "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0;COUNT=2",
            "timezone": "Asia/Kolkata",
            "starts_at": "2026-10-05T00:00:00Z",
            "mode": "after_done",
            "due_in_days": 1,
        },
    )
    rule = await ok(rule_res, 201)
    rule_id = uuid.UUID(rule["id"])

    # Also test overlapping rule with mode="schedule" creates a 2nd task while 1st stays open
    sched_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Daily sync #{date}", "task_type_code": "task"},
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
                "mode": "schedule",
            },
        ),
        201,
    )
    sched_id = uuid.UUID(sched_rule["id"])

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 2
    [first] = await _created_tasks(sessions, rule_id)
    assert len(await _created_tasks(sessions, sched_id)) == 1

    # Next day: 1st after_done task is still open -> worker must NOT spawn 2nd task, whereas schedule rule DOES
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 6, 4, 0)) == 1
    assert len(await _created_tasks(sessions, rule_id)) == 1
    assert len(await _created_tasks(sessions, sched_id)) == 2

    # Start then submit task -> goes to in_review because reviewer is set; 2nd task MUST NOT spawn yet
    started = await ok(
        await async_client.post(
            f"{BASE}/tasks/{first.id}/start",
            headers={"If-Match": f'"{first.version}"'},
        )
    )
    sub_res = await async_client.post(
        f"{BASE}/tasks/{first.id}/submit",
        headers={"If-Match": f'"{started["version"]}"'},
        json={},
    )
    submitted = await ok(sub_res)
    assert submitted["status"] == "submitted"
    assert len(await _created_tasks(sessions, rule_id)) == 1

    # Start Vikram as reviewer via dependency override -> POST /tasks/{id}/reviews returns 201 and marks task done -> spawns 2nd task
    from dependencies import get_actor
    from main import app
    from services.identity_client import Actor
    import permissions

    prev_override = app.dependency_overrides[get_actor]

    async def as_reviewer():
        return Actor(
            user_id=reviewer.id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Vikram",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_REVIEW}),
        )

    app.dependency_overrides[get_actor] = as_reviewer
    try:
        rev_res = await async_client.post(
            f"{BASE}/tasks/{first.id}/reviews",
            json={"result": "pass"},
        )
    finally:
        app.dependency_overrides[get_actor] = prev_override

    await ok(rev_res, 201)
    first_after = await ok(await async_client.get(f"{BASE}/tasks/{first.id}"))
    assert first_after["status"] == "done"

    tasks_now = await _created_tasks(sessions, rule_id)
    assert len(tasks_now) == 2
    second = tasks_now[1]
    assert second.status == "assigned"

    # Now finish the 2nd task via start -> submit -> approve -> COUNT=2 reached so NO 3rd task and status="ended"
    started2 = await ok(
        await async_client.post(
            f"{BASE}/tasks/{second.id}/start",
            headers={"If-Match": f'"{second.version}"'},
        )
    )
    await ok(
        await async_client.post(
            f"{BASE}/tasks/{second.id}/submit",
            headers={"If-Match": f'"{started2["version"]}"'},
            json={},
        )
    )
    app.dependency_overrides[get_actor] = as_reviewer
    try:
        await ok(
            await async_client.post(
                f"{BASE}/tasks/{second.id}/reviews",
                json={"result": "pass"},
            ),
            201,
        )
    finally:
        app.dependency_overrides[get_actor] = prev_override

    second_after = await ok(await async_client.get(f"{BASE}/tasks/{second.id}"))
    assert second_after["status"] == "done"
    assert len(await _created_tasks(sessions, rule_id)) == 2

    async with sessions() as session:
        final_rule = await session.get(RecurringTaskRule, rule_id)
        assert final_rule.status == "ended"


async def test_after_done_direct_submit_workflow_stage_and_pause_end_guards(
    async_client, db_session, sessions, people, cal_source
):
    # 1. Direct submit (no reviewer): finishing immediately creates 2nd task; pausing stops 3rd when 2nd finishes
    direct_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Direct check", "task_type_code": "task"},
                "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
                "mode": "after_done",
                "ends_at": "2027-01-01T00:00:00Z",
            },
        ),
        201,
    )
    direct_id = uuid.UUID(direct_rule["id"])

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
    [t1] = await _created_tasks(sessions, direct_id)

    started1 = await ok(await async_client.post(f"{BASE}/tasks/{t1.id}/start", headers={"If-Match": f'"{t1.version}"'}))
    sub1 = await ok(await async_client.post(f"{BASE}/tasks/{t1.id}/submit", headers={"If-Match": f'"{started1["version"]}"'}, json={}))
    assert sub1["status"] == "done"

    tasks_after = await _created_tasks(sessions, direct_id)
    assert len(tasks_after) == 2
    t2 = tasks_after[1]

    # Pause the rule; finishing t2 now MUST NOT create t3
    mine_rules = (await ok(await async_client.get(f"{BASE}/recurring-task-rules", params={"mine": True})))["data"]
    fetched = next(r for r in mine_rules if r["id"] == str(direct_id))
    await ok(
        await async_client.patch(
            f"{BASE}/recurring-task-rules/{direct_id}",
            headers={"If-Match": f'"{fetched["version"]}"'},
            json={"status": "paused"},
        )
    )
    started2 = await ok(await async_client.post(f"{BASE}/tasks/{t2.id}/start", headers={"If-Match": f'"{t2.version}"'}))
    sub2 = await ok(await async_client.post(f"{BASE}/tasks/{t2.id}/submit", headers={"If-Match": f'"{started2["version"]}"'}, json={}))
    assert sub2["status"] == "done"
    assert len(await _created_tasks(sessions, direct_id)) == 2

    # 2. Workflow stage reaching status_category == "done" triggers after_done
    await ok(await async_client.post(f"{BASE}/workflow/templates/bug-fix/install", json={}), 201)
    wf_type = await ok(
        await async_client.post(
            f"{BASE}/task-types",
            json={"code": "wf_repeat_rw2", "name": "WF Repeat"},
        ),
        201,
    )
    await ok(
        await async_client.put(
            f"{BASE}/task-types/{wf_type['id']}/workflow",
            json={"definition_code": "bug-fix"},
        )
    )

    wf_rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "WF step item", "task_type_code": "wf_repeat_rw2"},
                "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
                "mode": "after_done",
            },
        ),
        201,
    )
    wf_rule_id = uuid.UUID(wf_rule["id"])

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 5, 4, 0)) == 1
    [wf_t1] = await _created_tasks(sessions, wf_rule_id)

    task_view = await ok(await async_client.get(f"{BASE}/tasks/{wf_t1.id}"))
    for code in ("start_fix", "ready", "verified"):
        task_view = await ok(
            await async_client.post(
                f"{BASE}/tasks/{wf_t1.id}/transitions",
                headers={"If-Match": f'"{task_view["version"]}"'},
                json={"transition_code": code},
            )
        )
    assert task_view["status"] == "done"
    assert len(await _created_tasks(sessions, wf_rule_id)) == 2
