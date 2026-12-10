"""Tests for S6-3: assignee_rule resolution on tasks & recurring rules, vacant role queue+alert, and cross-service helpers."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import select

import permissions
from models.outbox import OutboxEvent
from models.task import Task
from services import recurring
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import act_as
from tests.test_recurring_rw2 import sessions  # noqa: F401
from tests.test_smoke import BASE, create_project, ok

pytestmark = pytest.mark.asyncio


async def test_task_assignee_rules_unit_head_manager_record_owner_and_position(
    async_client, db_session, people, fake_revenue, fake_people_hr
):
    team_id = uuid.uuid4()
    head = people.add("Head Priya", team_id)
    people.heads[team_id] = [head.id]

    creator_mgr = people.add("Manager Amit", team_id)
    creator = people.add("Creator", team_id, person_id=TEST_USER_ID, manager_user_id=creator_mgr.id)
    dev_mgr = people.add("Lead Dev", team_id)
    dev = people.add("Dev Neha", team_id, manager_user_id=dev_mgr.id)

    proj_owner = people.add("PM Rohan", team_id)
    proj = await create_project(
        async_client,
        name="Website Revamp",
        owning_unit_id=str(team_id),
        manager_user_id=str(proj_owner.id),
    )

    lead_id = uuid.uuid4()
    lead_owner = people.add("Sales Tara", team_id)
    fake_revenue.owners[("lead", lead_id)] = lead_owner.id

    pos_id = uuid.uuid4()
    pos_holder = people.add("SEO Specialist Sam", team_id)
    fake_people_hr.holders[pos_id] = [pos_holder.id]

    # 1. unit_head
    t_head = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Approve sprint",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "unit_head", "unit_id": str(team_id)},
            },
        ),
        201,
    )
    assert t_head["assignee"]["id"] == str(head.id)
    assert t_head["status"] == "assigned"
    assert t_head["assignee_rule"] == {"type": "unit_head", "unit_id": str(team_id)}

    # 2. manager_of creator & manager_of assignee
    t_mgr_creator = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Review creator leave",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "manager_of", "user": "creator"},
            },
        ),
        201,
    )
    assert t_mgr_creator["assignee"]["id"] == str(creator_mgr.id)

    t_mgr_dev = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Sign off PR",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_user_id": str(dev.id),
                "assignee_rule": {"type": "manager_of", "user": "assignee"},
            },
        ),
        201,
    )
    assert t_mgr_dev["assignee"]["id"] == str(dev_mgr.id)

    # 3. record_owner (project manager & revenue lead owner)
    t_proj = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Project kick-off",
                "task_type_code": "task",
                "subject": {"type": "work.work_unit", "id": proj["id"]},
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "record_owner"},
            },
        ),
        201,
    )
    assert t_proj["assignee"]["id"] == str(proj_owner.id)

    t_lead = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Follow up lead",
                "task_type_code": "task",
                "subject": {"type": "revenue.lead", "id": str(lead_id)},
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "record_owner"},
            },
        ),
        201,
    )
    assert t_lead["assignee"]["id"] == str(lead_owner.id)

    # 4. position holder
    t_pos = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Monthly technical audit",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "position", "position_id": str(pos_id)},
            },
        ),
        201,
    )
    assert t_pos["assignee"]["id"] == str(pos_holder.id)

    # Reassigning explicitly by name clears assignee_rule; assigning by role stores the rule
    by_name = await ok(
        await async_client.post(
            f"{BASE}/tasks/{t_pos['id']}/assign",
            headers={"If-Match": f'"{t_pos["version"]}"'},
            json={"assignee_user_id": str(creator.id)},
        )
    )
    assert by_name["assignee"]["id"] == str(creator.id)
    assert by_name["assignee_rule"] is None


async def test_vacant_role_leaves_task_in_team_queue_and_notifies_head(
    async_client, db_session, people, fake_people_hr
):
    team_id = uuid.uuid4()
    worker = people.add("Regular Member", team_id)
    # Turn on round_robin policy on team_id so we verify vacant role does NOT randomly round-robin!
    await ok(
        await async_client.put(
            f"{BASE}/assignment-policies/{team_id}",
            json={"policy": "round_robin"},
            headers={"If-Match": '"0"'},
        )
    )

    vacant_pos = uuid.uuid4()
    created = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Vacant position task",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "position", "position_id": str(vacant_pos)},
            },
        ),
        201,
    )
    assert created["status"] == "open"
    assert created["assignee"] is None
    assert created["assignee_rule"] == {"type": "position", "position_id": str(vacant_pos)}

    # Outbox notification queued for the team head about the vacant role!
    events = (
        await db_session.execute(
            select(OutboxEvent).where(
                OutboxEvent.organization_id == TEST_ORG_ID,
                OutboxEvent.event_type == "delivery.task.unassigned_place.v1",
            )
        )
    ).scalars().all()
    assert len(events) == 1
    assert events[0].payload["unit_heads"] == {"unit_id": str(team_id), "skip": 0}
    assert events[0].payload["subject"]["id"] == created["id"]
    assert worker.id != TEST_USER_ID


async def test_recurring_rule_resolves_place_holder_at_each_occurrence(
    async_client, sessions, people, fake_people_hr
):
    team_id = uuid.uuid4()
    pos_id = uuid.uuid4()
    holder1 = people.add("Holder 1", team_id)
    holder2 = people.add("Holder 2", team_id)
    fake_people_hr.holders[pos_id] = [holder1.id]

    rule = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "blueprint": {"title": "Position duty {date}", "task_type_code": "task"},
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "position", "position_id": str(pos_id)},
                "rrule": "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
                "timezone": "Asia/Kolkata",
                "starts_at": "2026-10-05T00:00:00Z",
            },
        ),
        201,
    )
    rid = uuid.UUID(rule["id"])

    # Week 1: Holder 1 holds the position -> task #1 assigned to Holder 1
    assert await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, 5, 4, 0, tzinfo=timezone.utc), people_hr=fake_people_hr) == 1

    # Position changes holder before Week 2 -> task #2 resolves dynamically to Holder 2!
    fake_people_hr.holders[pos_id] = [holder2.id]
    assert await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, 12, 4, 0, tzinfo=timezone.utc), people_hr=fake_people_hr) == 1

    # Week 3: position becomes vacant -> task #3 goes unassigned ("open") + team head notified
    fake_people_hr.holders[pos_id] = []
    assert await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, 19, 4, 0, tzinfo=timezone.utc), people_hr=fake_people_hr) == 1

    async with sessions() as session:
        tasks = list(
            (await session.execute(select(Task).where(Task.recurring_rule_id == rid).order_by(Task.created_at, Task.id)))
            .scalars()
            .all()
        )
    assert [(t.assignee_user_id, t.status) for t in tasks] == [
        (holder1.id, "assigned"),
        (holder2.id, "assigned"),
        (None, "open"),
    ]
    assert all(t.assignee_rule == {"type": "position", "position_id": str(pos_id)} for t in tasks)


async def test_assignee_rule_validation_and_personal_permission_guard(async_client, act_as):
    # Invalid rule rejected 422
    bad = await async_client.post(
        f"{BASE}/tasks",
        json={"title": "Bad", "task_type_code": "task", "assignee_rule": {"type": "bogus"}},
    )
    assert bad.status_code == 422

    # Employee with only TASK_PERSONAL cannot create task with assignee_rule
    emp = act_as(
        Actor(
            user_id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Emp",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL}),
        )
    )
    denied = await emp.post(
        f"{BASE}/tasks",
        json={"title": "Manager task", "task_type_code": "task", "assignee_rule": {"type": "manager_of", "user": "creator"}},
    )
    assert denied.status_code == 403
