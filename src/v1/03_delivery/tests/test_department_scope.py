"""
Tests for S6-2: `include_sub_units` on `/tasks`, `/tasks/board`, `/tasks/stats`, `/tasks/summary`
returns a unit and everything under it via `scope_path`, while preserving exact-match default,
unit-scoped permissions, and second-company isolation.
"""
import uuid

import pytest
from sqlalchemy import update

from models.task import Task
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import act_as
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio


async def test_department_filter_includes_sub_units_only_when_requested(async_client, db_session, people):
    branch = people.add_unit("HQ", code="HQ")
    dept = people.add_unit("Marketing", code="MKT", parent_id=branch)
    other_dept = people.add_unit("Finance", code="FIN", parent_id=branch)
    team_a = people.add_unit("SEO", code="SEO", parent_id=dept)
    squad = people.add_unit("SEO Content", code="SEOC", parent_id=team_a)
    team_b = people.add_unit("Paid Ads", code="ADS", parent_id=dept)

    t_dept = await create_task(async_client, title="Dept plan", owning_unit_id=str(dept), assignee_user_id=None)
    # Simulate an older un-backfilled task directly on the department (scope_path is NULL).
    t_dept_legacy = await create_task(async_client, title="Legacy dept plan", owning_unit_id=str(dept), assignee_user_id=None)
    await db_session.execute(
        update(Task).where(Task.id == uuid.UUID(t_dept_legacy["id"])).values(scope_path=None)
    )
    await db_session.commit()

    t_seo = await create_task(async_client, title="SEO audit", owning_unit_id=str(team_a), assignee_user_id=None)
    t_squad = await create_task(async_client, title="Write blog", owning_unit_id=str(squad), assignee_user_id=None)
    t_ads = await create_task(async_client, title="Launch campaign", owning_unit_id=str(team_b), assignee_user_id=None)
    t_fin = await create_task(async_client, title="Monthly close", owning_unit_id=str(other_dept), assignee_user_id=None)
    t_personal = await create_task(async_client, title="My note", owning_unit_id=None, assignee_user_id=None)

    expected_dept_only = {t_dept["id"], t_dept_legacy["id"]}
    expected_tree = {t_dept["id"], t_dept_legacy["id"], t_seo["id"], t_squad["id"], t_ads["id"]}

    # 1. Exact-match default (list, board, stats) excludes sub-units.
    exact_list = await ok(await async_client.get(f"{BASE}/tasks", params={"owning_unit_id": str(dept)}))
    assert {r["id"] for r in exact_list["data"]} == expected_dept_only

    exact_board = await ok(await async_client.get(f"{BASE}/tasks/board", params={"owning_unit_id": str(dept)}))
    assert sum(c["count"] for c in exact_board["columns"]) == 2

    exact_stats = await ok(await async_client.get(f"{BASE}/tasks/stats", params={"owning_unit_id": str(dept)}))
    assert exact_stats["open"] == 2

    # 2. include_sub_units=true covers dept + every sub-team + legacy direct dept tasks, never siblings/personal.
    sub_list = await ok(
        await async_client.get(f"{BASE}/tasks", params={"owning_unit_id": str(dept), "include_sub_units": "true"})
    )
    returned_ids = {r["id"] for r in sub_list["data"]}
    assert returned_ids == expected_tree
    assert t_fin["id"] not in returned_ids
    assert t_personal["id"] not in returned_ids

    sub_board = await ok(
        await async_client.get(
            f"{BASE}/tasks/board", params={"owning_unit_id": str(dept), "include_sub_units": "true"}
        )
    )
    assert sum(c["count"] for c in sub_board["columns"]) == 5

    sub_stats = await ok(
        await async_client.get(
            f"{BASE}/tasks/stats", params={"owning_unit_id": str(dept), "include_sub_units": "true"}
        )
    )
    assert sub_stats["open"] == 5

    # Unknown unit falls back gracefully without failing.
    unknown_list = await ok(
        await async_client.get(
            f"{BASE}/tasks", params={"owning_unit_id": str(uuid.uuid4()), "include_sub_units": "true"}
        )
    )
    assert unknown_list["data"] == []


async def test_include_sub_units_respects_scoped_visibility_and_tenant_isolation(
    async_client, db_session, people, act_as
):
    dept = people.add_unit("Ops", code="OPS")
    team_a = people.add_unit("Alpha", code="ALP", parent_id=dept)
    team_b = people.add_unit("Beta", code="BET", parent_id=dept)

    t_a = await create_task(async_client, title="Alpha task", owning_unit_id=str(team_a), assignee_user_id=None)
    t_b = await create_task(async_client, title="Beta task", owning_unit_id=str(team_b), assignee_user_id=None)

    # Enable team visibility so unit_scopes filters what a unit-scoped reader sees.
    current_settings = await ok(await async_client.get(f"{BASE}/settings"))
    await ok(
        await async_client.patch(
            f"{BASE}/settings",
            json={"team_visibility": True},
            headers=if_match(current_settings),
        )
    )

    scoped_reader = Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Alpha Lead",
        permissions=frozenset({permissions.TASK_READ}),
        unit_scopes={permissions.TASK_READ: frozenset({team_a})},
        member_unit_ids=frozenset({team_a}),
    )
    visible = await ok(
        await act_as(scoped_reader).get(
            f"{BASE}/tasks", params={"owning_unit_id": str(dept), "include_sub_units": "true"}
        )
    )
    assert {r["id"] for r in visible["data"]} == {t_a["id"]}
    assert t_b["id"] not in {r["id"] for r in visible["data"]}

    # Second organization isolation: another org asking for dept+sub_units never sees TEST_ORG_ID's tasks.
    other_org = Actor(
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_type="employee",
        name="Other Admin",
        is_superuser=True,
        permissions=frozenset({permissions.TASK_READ}),
    )
    cross = await ok(
        await act_as(other_org).get(
            f"{BASE}/tasks", params={"owning_unit_id": str(dept), "include_sub_units": "true"}
        )
    )
    assert cross["data"] == []
