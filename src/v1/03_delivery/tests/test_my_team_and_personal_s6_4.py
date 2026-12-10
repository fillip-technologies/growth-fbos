"""Tests for S6-4: My team reporting-line view (any depth); every task, a self-made one too, sits under the assignee's home team (W-S1 revised 2026-12-10)."""

import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio


async def test_my_team_reporting_line_any_depth_and_self_tasks_under_home_team(act_as, people):
    # Org structure: dept -> sales_team; outsider_team separate
    dept_id = people.add_unit("Revenue Dept")
    sales_team = people.add_unit("Inside Sales", parent_id=dept_id)
    other_team = people.add_unit("Ops")

    # Reporting chain: boss (Sales) -> lead (Sales) -> rep (Sales) -> intern (Ops, reports across teams!)
    # Unrelated peer does NOT report to boss.
    boss = people.add("Boss", sales_team)
    lead = people.add("Lead", sales_team, manager_user_id=boss.id)
    rep = people.add("Rep", sales_team, manager_user_id=lead.id)
    intern = people.add("Intern", other_team, manager_user_id=rep.id)
    peer = people.add("Peer", sales_team)

    admin = act_as(ADMIN)

    # Tasks assigned to each person in their teams
    t_lead = await ok(await admin.post(f"{BASE}/tasks", json={"title": "Lead work", "task_type_code": "task", "owning_unit_id": str(sales_team), "assignee_user_id": str(lead.id)}), 201)
    t_rep = await ok(await admin.post(f"{BASE}/tasks", json={"title": "Rep work", "task_type_code": "task", "owning_unit_id": str(sales_team), "assignee_user_id": str(rep.id)}), 201)
    t_intern = await ok(await admin.post(f"{BASE}/tasks", json={"title": "Intern cross-unit work", "task_type_code": "task", "owning_unit_id": str(other_team), "assignee_user_id": str(intern.id)}), 201)
    t_peer = await ok(await admin.post(f"{BASE}/tasks", json={"title": "Peer work", "task_type_code": "task", "owning_unit_id": str(sales_team), "assignee_user_id": str(peer.id)}), 201)

    # Manager gives Rep a teamless task -> counts under Rep's home team (`sales_team`) and visible to head & boss!
    t_given_teamless = await ok(await admin.post(f"{BASE}/tasks", json={"title": "Manager delegation", "task_type_code": "task", "assignee_user_id": str(rep.id)}), 201)
    assert t_given_teamless["owning_unit"]["id"] == str(sales_team)

    # Rep & Intern make tasks for themselves -> personal, but under their home team and seen like any of their work.
    rep_client = act_as(Actor(user_id=rep.id, organization_id=TEST_ORG_ID, user_type="employee", name="Rep", permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL})))
    t_rep_private = await ok(await rep_client.post(f"{BASE}/tasks", json={"title": "Rep dentist reminder", "task_type_code": "task"}), 201)
    assert t_rep_private["owning_unit"]["id"] == str(sales_team)
    assert t_rep_private["personal"] is True

    # Still theirs to change with only the personal-task permission.
    edited = await ok(await rep_client.patch(f"{BASE}/tasks/{t_rep_private['id']}", json={"title": "Dentist at 5"}, headers={"If-Match": '"1"'}))
    assert edited["title"] == "Dentist at 5" and edited["personal"] is True

    intern_client = act_as(Actor(user_id=intern.id, organization_id=TEST_ORG_ID, user_type="employee", name="Intern", permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL})))
    t_intern_private = await ok(await intern_client.post(f"{BASE}/tasks", json={"title": "Intern private errand", "task_type_code": "task"}), 201)
    assert t_intern_private["owning_unit"]["id"] == str(other_team)
    assert t_intern_private["personal"] is True

    # Boss has only own-records TASK_READ, no unit_scopes!
    boss_client = act_as(
        Actor(
            user_id=boss.id,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="Boss",
            permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL}),
            own_records_only=frozenset({permissions.TASK_READ}),
        )
    )
    my_team_rows = (await ok(await boss_client.get(f"{BASE}/tasks", params={"my_team": True})))["data"]
    reporting = {t_lead["id"], t_rep["id"], t_intern["id"], t_given_teamless["id"], t_rep_private["id"], t_intern_private["id"]}
    assert {r["id"] for r in my_team_rows} == reporting
    assert t_peer["id"] not in {r["id"] for r in my_team_rows}

    # Board & stats respect my_team=True identically
    board = await ok(await boss_client.get(f"{BASE}/tasks/board", params={"my_team": True}))
    board_ids = {t["id"] for col in board["columns"] for t in col["tasks"]}
    assert board_ids == reporting

    # Boss opens the depth-3 report's (intern's) tasks, the one the intern made for themselves too.
    assert (await boss_client.get(f"{BASE}/tasks/{t_intern['id']}")).status_code == 200
    assert (await boss_client.get(f"{BASE}/tasks/{t_intern_private['id']}")).status_code == 200

    # Department head (`unit_scopes={dept_id}` + team_visibility=True) sees both under the department.
    admin = act_as(ADMIN)
    settings_cur = await ok(await admin.get(f"{BASE}/settings"))
    await ok(await admin.patch(f"{BASE}/settings", json={"team_visibility": True}, headers={"If-Match": f'"{settings_cur["version"]}"'}))

    dept_head_client = act_as(
        Actor(
            user_id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="DeptHead",
            permissions=frozenset({permissions.TASK_READ}),
            unit_scopes={permissions.TASK_READ: frozenset({dept_id, sales_team})},
        )
    )
    dept_tasks = (await ok(await dept_head_client.get(f"{BASE}/tasks", params={"owning_unit_id": str(dept_id), "include_sub_units": True})))["data"]
    assert t_given_teamless["id"] in {r["id"] for r in dept_tasks}
    assert t_rep_private["id"] in {r["id"] for r in dept_tasks}

    # Caller with NO direct/indirect reports gets empty ?my_team=true cleanly
    peer_client = act_as(Actor(user_id=peer.id, organization_id=TEST_ORG_ID, user_type="employee", name="Peer", permissions=frozenset({permissions.TASK_READ}), own_records_only=frozenset({permissions.TASK_READ})))
    assert (await ok(await peer_client.get(f"{BASE}/tasks", params={"my_team": True})))["data"] == []

    # Non-superuser company-wide reader sees Rep's self-made task too
    viewer_client = act_as(Actor(user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Viewer", permissions=frozenset({permissions.TASK_READ})))
    viewer_ids = {r["id"] for r in (await ok(await viewer_client.get(f"{BASE}/tasks")))["data"]}
    assert t_given_teamless["id"] in viewer_ids
    assert t_rep_private["id"] in viewer_ids
    assert (await viewer_client.get(f"{BASE}/tasks/{t_rep_private['id']}")).status_code == 200


async def test_a_logged_call_and_its_follow_up_sit_under_the_callers_home_team(act_as, people, db_session):
    from sqlalchemy import select

    from models.task import Task

    sales_team = people.add_unit("Sales")
    caller = people.add("Caller", sales_team)
    client = act_as(Actor(user_id=caller.id, organization_id=TEST_ORG_ID, user_type="employee", name="Caller", permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL})))

    result = await ok(
        await client.post(
            f"{BASE}/internal/tasks",
            json={
                "title": "Call with Raj",
                "subject": {"type": "revenue.lead", "id": str(uuid.uuid4())},
                "completion": {"note": "Connected", "follow_up_at": "2030-01-02T10:00:00Z", "follow_up_title": "Follow up with Raj"},
            },
        ),
        201,
    )
    ids = [uuid.UUID(result["task"]["id"]), uuid.UUID(result["follow_up_task"]["id"])]
    rows = (await db_session.execute(select(Task).where(Task.id.in_(ids)))).scalars().all()
    assert len(rows) == 2
    for row in rows:
        assert row.owning_unit_id == sales_team
        assert row.personal is True
        assert row.assignee_user_id == caller.id
