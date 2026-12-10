"""Tests for S6-5: moving open role-based tasks when a holder changes (Delivery handler)."""

import uuid

import pytest
from sqlalchemy import select

from config import settings
from models.outbox import OutboxEvent
from models.settings import DeliverySettings
from models.task import Task
from models.task_assignment import TaskAssignment
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import BASE, create_project, ok

pytestmark = pytest.mark.asyncio

HANDLER_PATH = f"{BASE}/internal/place-holders/changed"


async def test_holder_change_moves_open_role_tasks_only_and_keeps_named_or_done_untouched(
    async_client, db_session, people, fake_people_hr
):
    team_id = uuid.uuid4()
    old_head = people.add("Old Head", team_id)
    new_head = people.add("New Head", team_id)
    named_worker = people.add("Named Worker", team_id)
    people.add("Creator", team_id, person_id=TEST_USER_ID)
    people.heads[team_id] = [old_head.id]

    t_role_open = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Head review open",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "unit_head", "unit_id": str(team_id)},
            },
        ),
        201,
    )
    assert t_role_open["assignee"]["id"] == str(old_head.id)

    t_role_done = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Head review done",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "unit_head", "unit_id": str(team_id)},
            },
        ),
        201,
    )
    # Mark second task done so it stays credited to old_head
    done_row = await db_session.get(Task, uuid.UUID(t_role_done["id"]))
    done_row.status = "done"

    t_manual_by_name = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Named task stays put",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_user_id": str(old_head.id),
            },
        ),
        201,
    )
    t_other_manual = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Named worker task",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_user_id": str(named_worker.id),
            },
        ),
        201,
    )

    # Seed another organization's task pointing to same unit_id to prove tenant isolation
    other_org = uuid.uuid4()
    other_task = Task(
        id=uuid.uuid4(),
        organization_id=other_org,
        code="OTH-1",
        title="Other tenant role task",
        owning_unit_id=team_id,
        assignee_user_id=old_head.id,
        assignee_rule={"type": "unit_head", "unit_id": str(team_id)},
        task_type_id=done_row.task_type_id,
        priority="p3",
        status="assigned",
        created_by=TEST_USER_ID,
    )
    db_session.add(other_task)
    await db_session.commit()

    # Now head changes in Identity -> handler runs
    people.heads[team_id] = [new_head.id]
    res = await ok(
        await async_client.post(
            HANDLER_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "place_type": "unit_head",
                "unit_id": str(team_id),
                "new_holder_user_id": str(new_head.id),
            },
        ),
        200,
    )
    assert res["moved_task_ids"] == [t_role_open["id"]]
    assert res["queued_task_ids"] == []

    # Open role task moved to new_head, assignment history recorded, done & by-name & other-tenant untouched
    moved_detail = await ok(await async_client.get(f"{BASE}/tasks/{t_role_open['id']}"))
    assert moved_detail["assignee"]["id"] == str(new_head.id)

    assignments = (
        await db_session.execute(
            select(TaskAssignment).where(TaskAssignment.task_id == uuid.UUID(t_role_open["id"]))
        )
    ).scalars().all()
    ended = [a for a in assignments if a.user_id == old_head.id]
    active = [a for a in assignments if a.user_id == new_head.id and a.ended_at is None]
    assert len(ended) == 1 and ended[0].end_reason == "role_holder_changed"
    assert len(active) == 1

    done_detail = await ok(await async_client.get(f"{BASE}/tasks/{t_role_done['id']}"))
    assert done_detail["assignee"]["id"] == str(old_head.id)
    assert done_detail["status"] == "done"

    manual_detail = await ok(await async_client.get(f"{BASE}/tasks/{t_manual_by_name['id']}"))
    assert manual_detail["assignee"]["id"] == str(old_head.id)

    other_worker_detail = await ok(await async_client.get(f"{BASE}/tasks/{t_other_manual['id']}"))
    assert other_worker_detail["assignee"]["id"] == str(named_worker.id)

    await db_session.refresh(other_task)
    assert other_task.assignee_user_id == old_head.id


async def test_holder_vacant_queues_task_and_notifies_head_and_handles_position_manager_owner(
    async_client, db_session, people, fake_people_hr, fake_revenue
):
    team_id = uuid.uuid4()
    head = people.add("Head", team_id)
    people.heads[team_id] = [head.id]

    old_mgr = people.add("Old Mgr", team_id)
    new_mgr = people.add("New Mgr", team_id)
    creator = people.add("Creator", team_id, person_id=TEST_USER_ID, manager_user_id=old_mgr.id)

    pos_id = uuid.uuid4()
    pos_old = people.add("Pos Old", team_id)
    fake_people_hr.holders[pos_id] = [pos_old.id]

    proj_old = people.add("PM Old", team_id)
    proj_new = people.add("PM New", team_id)
    proj = await create_project(
        async_client,
        name="Client Site",
        owning_unit_id=str(team_id),
        manager_user_id=str(proj_old.id),
    )

    t_pos = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Position duty",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "position", "position_id": str(pos_id)},
            },
        ),
        201,
    )
    assert t_pos["assignee"]["id"] == str(pos_old.id)

    t_mgr = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Manager check",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "assignee_rule": {"type": "manager_of", "user": "creator"},
            },
        ),
        201,
    )
    assert t_mgr["assignee"]["id"] == str(old_mgr.id)

    t_owner = await ok(
        await async_client.post(
            f"{BASE}/tasks",
            json={
                "title": "Owner signoff",
                "task_type_code": "task",
                "owning_unit_id": str(team_id),
                "subject": {"type": "work.work_unit", "id": proj["id"]},
                "assignee_rule": {"type": "record_owner"},
            },
        ),
        201,
    )
    assert t_owner["assignee"]["id"] == str(proj_old.id)

    # 1. Position becomes vacant (empty holders) -> returned to open team queue & head notified
    fake_people_hr.holders[pos_id] = []
    vacant_res = await ok(
        await async_client.post(
            HANDLER_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "place_type": "position",
                "position_id": str(pos_id),
            },
        ),
        200,
    )
    assert vacant_res["moved_task_ids"] == []
    assert vacant_res["queued_task_ids"] == [t_pos["id"]]

    pos_detail = await ok(await async_client.get(f"{BASE}/tasks/{t_pos['id']}"))
    assert pos_detail["assignee"] is None
    assert pos_detail["status"] == "open"

    events = (await db_session.execute(select(OutboxEvent))).scalars().all()
    assert any(
        e.event_type == "delivery.task.unassigned_place.v1"
        and (e.payload.get("subject") or {}).get("id") == t_pos["id"]
        and e.payload.get("unit_heads") == {"unit_id": str(team_id), "skip": 0}
        for e in events
    )

    # 2. Manager changes (live lookup without passing new_holder_user_id)
    people.everyone = [p for p in people.everyone if p.id != TEST_USER_ID]
    people.members[team_id] = [p for p in people.members.get(team_id, []) if p.id != TEST_USER_ID]
    people.add("Creator", team_id, person_id=TEST_USER_ID, manager_user_id=new_mgr.id)
    mgr_res = await ok(
        await async_client.post(
            HANDLER_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "place_type": "manager_of",
                "subject_user_id": str(TEST_USER_ID),
            },
        ),
        200,
    )
    assert mgr_res["moved_task_ids"] == [t_mgr["id"]]
    assert (await ok(await async_client.get(f"{BASE}/tasks/{t_mgr['id']}")))["assignee"]["id"] == str(new_mgr.id)

    # 3. Record owner changes -> explicit new_holder moves owner signoff task
    owner_res = await ok(
        await async_client.post(
            HANDLER_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "place_type": "record_owner",
                "subject_type": "work.work_unit",
                "subject_id": proj["id"],
                "new_holder_user_id": str(proj_new.id),
            },
        ),
        200,
    )
    assert owner_res["moved_task_ids"] == [t_owner["id"]]
    assert (await ok(await async_client.get(f"{BASE}/tasks/{t_owner['id']}")))["assignee"]["id"] == str(proj_new.id)

    # 4. If team_assignment_only=True and explicit new holder is NOT in the team, task goes to queue instead
    db_session.add(DeliverySettings(organization_id=TEST_ORG_ID, team_assignment_only=True))
    outsider = people.add("Outsider", uuid.uuid4())
    await db_session.commit()
    restricted_res = await ok(
        await async_client.post(
            HANDLER_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "place_type": "position",
                "position_id": str(pos_id),
                "new_holder_user_id": str(outsider.id),
            },
        ),
        200,
    )
    assert restricted_res["moved_task_ids"] == []

    # 5. Once a team member fills the position, the queued task moves from open -> assigned
    pos_new = people.add("Pos New", team_id)
    filled_res = await ok(
        await async_client.post(
            HANDLER_PATH,
            json={
                "organization_id": str(TEST_ORG_ID),
                "place_type": "position",
                "position_id": str(pos_id),
                "new_holder_user_id": str(pos_new.id),
            },
        ),
        200,
    )
    assert filled_res["moved_task_ids"] == [t_pos["id"]]
    filled_detail = await ok(await async_client.get(f"{BASE}/tasks/{t_pos['id']}"))
    assert filled_detail["status"] == "assigned"
    assert filled_detail["assignee"]["id"] == str(pos_new.id)


async def test_holder_change_internal_token_and_validation(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "top-secret")
    body = {"organization_id": str(TEST_ORG_ID), "place_type": "unit_head", "unit_id": str(uuid.uuid4())}

    assert (await async_client.post(HANDLER_PATH, json=body)).status_code == 403
    assert (
        await async_client.post(HANDLER_PATH, json=body, headers={"X-FBOS-Internal-Token": "bad"})
    ).status_code == 403

    missing_unit = await async_client.post(
        HANDLER_PATH,
        json={"organization_id": str(TEST_ORG_ID), "place_type": "unit_head"},
        headers={"X-FBOS-Internal-Token": "top-secret"},
    )
    assert missing_unit.status_code == 422

    ok_res = await async_client.post(
        HANDLER_PATH,
        json=body,
        headers={"X-FBOS-Internal-Token": "top-secret"},
    )
    assert ok_res.status_code == 200
