"""Tests for PD-4: team-owned project detail categories create linked tasks and auto-close when required fields are filled."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import func, select

from models.task import Task
from tests.conftest import TEST_ORG_ID
from tests.test_smoke import BASE, create_project, ok

pytestmark = pytest.mark.asyncio


async def test_team_category_creates_linked_task_at_project_create_and_closes_when_required_filled(
    async_client, db_session, people
):
    pm_team = people.add_unit("PM Team")
    seo_team = people.add_unit("SEO Team")
    pm = people.add("PM Nina", pm_team)
    seo_head = people.add("SEO Head Zara", seo_team)
    people.heads[seo_team] = [seo_head.id]

    people.set_form(
        "work.work_unit",
        categories=[
            {
                "key": "seo_access",
                "label": "SEO access",
                "description": "Grant analytics access.",
                "show_for_kinds": ["internal"],
                "team_unit_id": str(seo_team),
            },
            {
                "key": "other_kind_only",
                "label": "Legal setup",
                "show_for_kinds": ["retainer_other"],
                "team_unit_id": str(seo_team),
            },
            {
                "key": "already_filled",
                "label": "Briefing",
                "team_unit_id": str(seo_team),
            },
            {
                "key": "no_team_cat",
                "label": "General",
            },
        ],
        fields=[
            {"key": "ga4_id", "label": "GA4 ID", "type": "text", "required": True, "category": "seo_access"},
            {"key": "gsc_url", "label": "GSC URL", "type": "text", "required": False, "category": "seo_access"},
            {"key": "nda_ref", "label": "NDA ref", "type": "text", "required": True, "category": "other_kind_only"},
            {"key": "brief_summary", "label": "Brief summary", "type": "text", "required": True, "category": "already_filled"},
            {"key": "general_note", "label": "Note", "type": "text", "category": "no_team_cat"},
        ],
    )

    project = await create_project(
        async_client,
        name="Alpha Launch",
        owning_unit_id=str(pm_team),
        manager_user_id=str(pm.id),
        attributes={"brief_summary": "Pre-filled brief"},
    )
    pid = uuid.UUID(project["id"])

    tasks = (
        await db_session.execute(
            select(Task).where(Task.organization_id == TEST_ORG_ID, Task.work_unit_id == pid)
        )
    ).scalars().all()

    # Only 'seo_access' spawns a task: other_kind_only doesn't apply, already_filled has required populated, no_team_cat has no team.
    assert len(tasks) == 1
    cat_task = tasks[0]
    assert cat_task.title == "Fill SEO access for Alpha Launch"
    assert cat_task.link_key == f"delivery.project:{pid}:category:seo_access"
    assert cat_task.assignee_user_id == seo_head.id
    assert cat_task.owning_unit_id == seo_team
    assert cat_task.status == "assigned"
    assert cat_task.due_at is not None

    # Saving only optional field keeps task open
    p1 = await ok(
        await async_client.patch(
            f"{BASE}/work-units/{pid}/attribute-categories/seo_access",
            json={"values": {"gsc_url": "https://alpha.example.com"}},
            headers={"If-Match": f'"{project["version"]}"'},
        ),
        200,
    )
    await db_session.refresh(cat_task)
    assert cat_task.status == "assigned"

    # Saving required field (ga4_id) closes the task cleanly
    await ok(
        await async_client.patch(
            f"{BASE}/work-units/{pid}/attribute-categories/seo_access",
            json={"values": {"ga4_id": "G-ALPHA123"}},
            headers={"If-Match": f'"{p1["version"]}"'},
        ),
        200,
    )
    await db_session.refresh(cat_task)
    assert cat_task.status == "done"
    assert (cat_task.attributes or {}).get("outcome") == "category_filled"
    assert cat_task.completed_at is not None


async def test_handover_triggers_team_category_task_and_respects_automatic_setting_toggle(
    async_client, db_session, people
):
    sales_team = people.add_unit("Sales Team")
    ops_team = people.add_unit("Ops Team")
    mgr = people.add("Manager Sam", sales_team)
    ops_head = people.add("Ops Head Lee", ops_team)
    people.heads[ops_team] = [ops_head.id]

    # Create project first before category form is configured
    project = await create_project(
        async_client,
        name="Handover Site",
        owning_unit_id=str(sales_team),
        manager_user_id=str(mgr.id),
    )
    pid = uuid.UUID(project["id"])

    # Now configure a team-owned category for Ops Team
    people.set_form(
        "work.work_unit",
        categories=[{"key": "ops_setup", "label": "Ops onboarding", "team_unit_id": str(ops_team)}],
        fields=[{"key": "server_host", "label": "Host", "type": "text", "required": True, "category": "ops_setup"}],
    )

    ho = await ok(
        await async_client.post(
            f"{BASE}/handovers",
            json={
                "subject": {"type": "work.work_unit", "id": str(pid)},
                "from_unit_id": str(sales_team),
                "to_unit_id": str(ops_team),
                "mode": "move",
                "reason": "Ready for ops setup",
            },
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/handovers/{ho['id']}/accept",
            json={"note": "Accepted by ops"},
            headers={"If-Match": '"1"'},
        ),
        200,
    )

    tasks = (
        await db_session.execute(
            select(Task).where(
                Task.organization_id == TEST_ORG_ID,
                Task.link_key == f"delivery.project:{pid}:category:ops_setup",
            )
        )
    ).scalars().all()
    assert len(tasks) == 1
    assert tasks[0].title == "Fill Ops onboarding for Handover Site"
    assert tasks[0].assignee_user_id == ops_head.id

    # Verify automatic setting switch-off stops future PD-4 category task creation
    cur_settings = await ok(await async_client.get(f"{BASE}/settings"), 200)
    await ok(
        await async_client.patch(
            f"{BASE}/settings",
            json={"automatic_tasks": {"delivery.project.category": {"enabled": False}}},
            headers={"If-Match": f'"{cur_settings["version"]}"'},
        ),
        200,
    )
    p_off = await create_project(
        async_client,
        name="Off Project",
        owning_unit_id=str(sales_team),
        manager_user_id=str(mgr.id),
    )
    off_count = (
        await db_session.execute(
            select(func.count(Task.id)).where(
                Task.organization_id == TEST_ORG_ID,
                Task.work_unit_id == uuid.UUID(p_off["id"]),
            )
        )
    ).scalar_one()
    assert off_count == 0
