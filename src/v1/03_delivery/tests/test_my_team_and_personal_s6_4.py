"""Tests for S6-4: My team reporting-line view (any depth) & personal task privacy vs home-team placement (W-S1)."""

import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio


async def test_my_team_reporting_line_any_depth_and_self_task_privacy(act_as, people):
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

    # Rep & Intern make PRIVATE personal tasks for themselves -> MUST stay private from boss, team head, and company readers!
    rep_client = act_as(Actor(user_id=rep.id, organization_id=TEST_ORG_ID, user_type="employee", name="Rep", permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL})))
    t_rep_private = await ok(await rep_client.post(f"{BASE}/tasks", json={"title": "Rep dentist reminder", "task_type_code": "task"}), 201)
    assert t_rep_private["owning_unit"] is None

    intern_client = act_as(Actor(user_id=intern.id, organization_id=TEST_ORG_ID, user_type="employee", name="Intern", permissions=frozenset({permissions.TASK_READ, permissions.TASK_PERSONAL})))
    t_intern_private = await ok(await intern_client.post(f"{BASE}/tasks", json={"title": "Intern private errand", "task_type_code": "task"}), 201)
    assert t_intern_private["owning_unit"] is None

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
    assert {r["id"] for r in my_team_rows} == {t_lead["id"], t_rep["id"], t_intern["id"], t_given_teamless["id"]}
    assert t_peer["id"] not in {r["id"] for r in my_team_rows}
    assert t_rep_private["id"] not in {r["id"] for r in my_team_rows}
    assert t_intern_private["id"] not in {r["id"] for r in my_team_rows}

    # Board & stats respect my_team=True identically
    board = await ok(await boss_client.get(f"{BASE}/tasks/board", params={"my_team": True}))
    board_ids = {t["id"] for col in board["columns"] for t in col["tasks"]}
    assert board_ids == {t_lead["id"], t_rep["id"], t_intern["id"], t_given_teamless["id"]}

    # Boss can open direct task detail of depth-3 report (intern) on a work task, NOT intern's private self-task!
    assert (await boss_client.get(f"{BASE}/tasks/{t_intern['id']}")).status_code == 200
    assert (await boss_client.get(f"{BASE}/tasks/{t_intern_private['id']}")).status_code == 404

    # Department head (`unit_scopes={dept_id}` + team_visibility=True) sees t_given_teamless under department, NEVER rep's self-task!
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
    assert t_rep_private["id"] not in {r["id"] for r in dept_tasks}

    # Caller with NO direct/indirect reports gets empty ?my_team=true cleanly
    peer_client = act_as(Actor(user_id=peer.id, organization_id=TEST_ORG_ID, user_type="employee", name="Peer", permissions=frozenset({permissions.TASK_READ}), own_records_only=frozenset({permissions.TASK_READ})))
    assert (await ok(await peer_client.get(f"{BASE}/tasks", params={"my_team": True})))["data"] == []

    # Non-superuser company-wide reader still CANNOT see Rep's private self-task
    viewer_client = act_as(Actor(user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Viewer", permissions=frozenset({permissions.TASK_READ})))
    viewer_ids = {r["id"] for r in (await ok(await viewer_client.get(f"{BASE}/tasks")))["data"]}
    assert t_given_teamless["id"] in viewer_ids
    assert t_rep_private["id"] not in viewer_ids
    assert (await viewer_client.get(f"{BASE}/tasks/{t_rep_private['id']}")).status_code == 404
