"""Tests for DEL-4: client-admin deletion of task templates and project templates."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from models.task_template import RecurringTaskRule, TaskTemplate, TaskType
from models.work_unit import WorkUnit
from models.work_unit_template import WorkTemplate, WorkTemplateVersion, WorkUnitType
import permissions
from services.audit_client import audit_client
from tests.conftest import TEST_ORG_ID
from tests.test_permissions import client_as  # noqa: F811 — pytest fixture

pytestmark = pytest.mark.asyncio

BASE = "/api/delivery/v1"


async def test_task_template_impact_and_delete(async_client, db_session: AsyncSession, monkeypatch):
    task_type = TaskType(
        organization_id=TEST_ORG_ID, code=f"tt-{uuid.uuid4().hex[:6]}", name="General", category="general"
    )
    db_session.add(task_type)
    await db_session.flush()

    tpl = TaskTemplate(
        organization_id=TEST_ORG_ID,
        task_type_id=task_type.id,
        code=f"TPL-{uuid.uuid4().hex[:6]}",
        title_template="Weekly review",
    )
    db_session.add(tpl)
    await db_session.flush()

    rule = RecurringTaskRule(
        organization_id=TEST_ORG_ID,
        template_id=tpl.id,
        rrule="FREQ=WEEKLY",
        next_run_at=datetime.now(timezone.utc),
    )
    db_session.add(rule)
    await db_session.flush()

    task_from_tpl = Task(
        organization_id=TEST_ORG_ID,
        code=f"TSK-{uuid.uuid4().hex[:6]}",
        title="Task from template",
        task_type_id=task_type.id,
        template_id=tpl.id,
        recurring_rule_id=rule.id,
        status="open",
        version=1,
    )
    db_session.add(task_from_tpl)
    await db_session.commit()

    impact = await async_client.get(f"{BASE}/task-templates/{tpl.id}/deletion-impact")
    assert impact.status_code == 200, impact.text
    body = impact.json()
    assert body["subject_type"] == "task_template"
    assert body["name"] == "Weekly review"
    assert body["can_delete"] is True
    assert body["deletes"] == [{"kind": "recurring_rules", "label": "Recurring task rules", "count": 1}]
    assert body["unlinks"] == [{"kind": "tasks", "label": "Tasks", "count": 1}]

    recorded_audit: list[dict] = []
    monkeypatch.setattr(audit_client, "record", lambda org_id, **kw: recorded_audit.append({"org_id": org_id, **kw}))

    res = await async_client.delete(f"{BASE}/task-templates/{tpl.id}")
    assert res.status_code == 204, res.text

    assert (await db_session.get(TaskTemplate, tpl.id)) is None
    assert (await db_session.get(RecurringTaskRule, rule.id)) is None

    kept_task = await db_session.get(Task, task_from_tpl.id)
    assert kept_task is not None
    assert kept_task.template_id is None
    assert kept_task.recurring_rule_id is None

    assert len(recorded_audit) == 1
    assert recorded_audit[0]["event_type"] == "task_template.deleted"
    assert (await async_client.delete(f"{BASE}/task-templates/{tpl.id}")).status_code == 404


async def test_work_template_impact_and_delete(async_client, db_session: AsyncSession, monkeypatch):
    unit_type = WorkUnitType(
        organization_id=TEST_ORG_ID,
        code=f"wt-{uuid.uuid4().hex[:6]}",
        name="Web Project",
        category="project",
        requires_client=False,
        default_template_code="WEB-STD",
    )
    db_session.add(unit_type)
    await db_session.flush()

    tpl = WorkTemplate(
        organization_id=TEST_ORG_ID,
        work_unit_type_id=unit_type.id,
        code="WEB-STD",
        name="Standard Website",
    )
    db_session.add(tpl)
    await db_session.flush()

    v1 = WorkTemplateVersion(template_id=tpl.id, version_no=1, status="published", structure={})
    v2 = WorkTemplateVersion(template_id=tpl.id, version_no=2, status="draft", structure={})
    db_session.add_all([v1, v2])
    await db_session.flush()

    project = WorkUnit(
        organization_id=TEST_ORG_ID,
        code=f"PRJ-{uuid.uuid4().hex[:6]}",
        name="Client Site",
        work_unit_type_id=unit_type.id,
        template_version_id=v1.id,
        installed_template_version_id=v1.id,
        status="active",
        version=1,
    )
    db_session.add(project)
    await db_session.commit()

    impact = await async_client.get(f"{BASE}/templates/{tpl.id}/deletion-impact")
    assert impact.status_code == 200, impact.text
    body = impact.json()
    assert body["subject_type"] == "work_template"
    assert body["name"] == "Standard Website"
    assert body["can_delete"] is True
    assert body["deletes"] == [{"kind": "template_versions", "label": "Template versions", "count": 2}]
    assert body["unlinks"] == [{"kind": "projects", "label": "Projects", "count": 1}]

    recorded_audit: list[dict] = []
    monkeypatch.setattr(audit_client, "record", lambda org_id, **kw: recorded_audit.append({"org_id": org_id, **kw}))

    res = await async_client.delete(f"{BASE}/templates/{tpl.id}")
    assert res.status_code == 204, res.text

    assert (await db_session.get(WorkTemplate, tpl.id)) is None
    assert (
        await db_session.execute(select(WorkTemplateVersion).where(WorkTemplateVersion.template_id == tpl.id))
    ).scalars().all() == []

    kept_project = await db_session.get(WorkUnit, project.id)
    assert kept_project is not None
    assert kept_project.template_version_id is None
    assert kept_project.installed_template_version_id is None

    refreshed_type = await db_session.get(WorkUnitType, unit_type.id)
    assert refreshed_type is not None
    assert refreshed_type.default_template_code is None

    assert len(recorded_audit) == 1
    assert recorded_audit[0]["event_type"] == "work_template.deleted"
    assert (await async_client.delete(f"{BASE}/templates/{tpl.id}")).status_code == 404


async def test_template_delete_other_org_is_404(async_client, db_session: AsyncSession):
    other_org = uuid.uuid4()
    tt = TaskType(organization_id=other_org, code="other-tt", name="Other", category="general")
    wt = WorkUnitType(
        organization_id=other_org, code="other-wt", name="Other", category="project", requires_client=False
    )
    db_session.add_all([tt, wt])
    await db_session.flush()
    task_tpl = TaskTemplate(organization_id=other_org, task_type_id=tt.id, code="T1", title_template="T1")
    work_tpl = WorkTemplate(organization_id=other_org, work_unit_type_id=wt.id, code="W1", name="W1")
    db_session.add_all([task_tpl, work_tpl])
    await db_session.commit()

    assert (await async_client.get(f"{BASE}/task-templates/{task_tpl.id}/deletion-impact")).status_code == 404
    assert (await async_client.delete(f"{BASE}/task-templates/{task_tpl.id}")).status_code == 404
    assert (await async_client.get(f"{BASE}/templates/{work_tpl.id}/deletion-impact")).status_code == 404
    assert (await async_client.delete(f"{BASE}/templates/{work_tpl.id}")).status_code == 404


async def test_template_delete_non_admin_is_403(client_as, db_session: AsyncSession):  # noqa: F811
    tt = TaskType(organization_id=TEST_ORG_ID, code="own-tt", name="Own", category="general")
    wt = WorkUnitType(
        organization_id=TEST_ORG_ID, code="own-wt", name="Own", category="project", requires_client=False
    )
    db_session.add_all([tt, wt])
    await db_session.flush()
    task_tpl = TaskTemplate(organization_id=TEST_ORG_ID, task_type_id=tt.id, code="T2", title_template="T2")
    work_tpl = WorkTemplate(organization_id=TEST_ORG_ID, work_unit_type_id=wt.id, code="W2", name="W2")
    db_session.add_all([task_tpl, work_tpl])
    await db_session.commit()

    all_perms = [v for k, v in vars(permissions).items() if k.isupper() and isinstance(v, str)]
    non_admin = client_as(uuid.uuid4(), *all_perms)

    for path in (
        f"{BASE}/task-templates/{task_tpl.id}/deletion-impact",
        f"{BASE}/templates/{work_tpl.id}/deletion-impact",
    ):
        r = await non_admin.get(path)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"

    for path in (f"{BASE}/task-templates/{task_tpl.id}", f"{BASE}/templates/{work_tpl.id}"):
        r = await non_admin.delete(path)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"
