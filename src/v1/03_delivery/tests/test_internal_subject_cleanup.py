"""Tests for Delivery internal subject impact & cleanup endpoints (DEL-5: client and lead deletion cascades)."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.support import SupportTicket
from models.task import Task
from models.task_template import RecurringTaskRule, TaskType
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/delivery/v1/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def _make_types(db: AsyncSession, org_id: uuid.UUID) -> tuple[WorkUnitType, TaskType]:
    wut = WorkUnitType(
        organization_id=org_id,
        code=f"proj-{uuid.uuid4().hex[:6]}",
        name="Project",
        category="project",
        requires_client=False,
    )
    tt = TaskType(
        organization_id=org_id,
        code=f"task-{uuid.uuid4().hex[:6]}",
        name="Task",
        category="operational",
    )
    db.add_all([wut, tt])
    await db.flush()
    return wut, tt


async def test_client_impact_and_delete_cascades_projects_tasks_and_unlinks_orphan_tickets(
    async_client, db_session: AsyncSession, fake_subject_cleanup
):
    now = datetime.now(timezone.utc)
    client_id = uuid.uuid4()
    wut, tt = await _make_types(db_session, TEST_ORG_ID)

    wu_root = WorkUnit(
        organization_id=TEST_ORG_ID,
        work_unit_type_id=wut.id,
        code="PRJ-1",
        name="Customer Root Project",
        client_id=client_id,
    )
    db_session.add(wu_root)
    await db_session.flush()

    wu_child = WorkUnit(
        organization_id=TEST_ORG_ID,
        work_unit_type_id=wut.id,
        code="PRJ-2",
        name="Child Stream",
        parent_work_unit_id=wu_root.id,
    )
    db_session.add(wu_child)
    await db_session.flush()

    t_proj = Task(
        organization_id=TEST_ORG_ID,
        task_type_id=tt.id,
        code="T-1",
        title="Project task",
        work_unit_id=wu_child.id,
    )
    t_direct = Task(
        organization_id=TEST_ORG_ID,
        task_type_id=tt.id,
        code="T-2",
        title="Onboarding call",
        subject_type="revenue.client",
        subject_id=client_id,
    )
    rule_client = RecurringTaskRule(
        organization_id=TEST_ORG_ID,
        subject_type="client",
        subject_id=client_id,
        next_run_at=now + timedelta(days=1),
    )
    ticket_proj = SupportTicket(
        organization_id=TEST_ORG_ID,
        ticket_no="TK-1",
        subject="Project bug",
        client_id=client_id,
        work_unit_id=wu_root.id,
        sla_response_due_at=now + timedelta(hours=4),
        sla_resolution_due_at=now + timedelta(hours=24),
    )
    ticket_orphan = SupportTicket(
        organization_id=TEST_ORG_ID,
        ticket_no="TK-2",
        subject="General billing question",
        client_id=client_id,
        sla_response_due_at=now + timedelta(hours=4),
        sla_resolution_due_at=now + timedelta(hours=24),
    )
    # Other org project for same UUID must stay untouched
    wut_o, _ = await _make_types(db_session, OTHER_ORG_ID)
    wu_other_org = WorkUnit(
        organization_id=OTHER_ORG_ID,
        work_unit_type_id=wut_o.id,
        code="PRJ-OTHER",
        name="Other Org",
        client_id=client_id,
    )
    db_session.add_all([t_proj, t_direct, rule_client, ticket_proj, ticket_orphan, wu_other_org])
    await db_session.commit()

    imp = await async_client.get(
        f"{BASE}/revenue.client/{client_id}/impact", params={"organization_id": str(TEST_ORG_ID)}
    )
    assert imp.status_code == 200
    data = imp.json()
    deletes = {r["kind"]: r["count"] for r in data["deletes"]}
    unlinks = {r["kind"]: r["count"] for r in data["unlinks"]}
    assert deletes["work_units"] == 2
    assert deletes["tasks"] == 2
    assert deletes["recurring_rules"] == 1
    assert unlinks == {"support_tickets": 1}

    # Execute delete
    res = await async_client.delete(f"{BASE}/client/{client_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 204
    # Peer cleanup calls never include "revenue" (avoid cycle back to Revenue)
    assert fake_subject_cleanup.delete_calls
    assert all(scope is not None and "revenue" not in scope for _, _, _, scope in fake_subject_cleanup.delete_calls)
    # Idempotent retry
    res2 = await async_client.delete(f"{BASE}/client/{client_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res2.status_code == 204

    assert (await db_session.execute(select(func.count()).select_from(WorkUnit).where(WorkUnit.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(Task).where(Task.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(RecurringTaskRule).where(RecurringTaskRule.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.get(SupportTicket, ticket_proj.id)) is None

    await db_session.refresh(ticket_orphan)
    assert ticket_orphan.client_id is None
    assert (await db_session.get(WorkUnit, wu_other_org.id)) is not None


async def test_client_delete_fails_closed_when_peer_cleanup_fails(
    async_client, db_session: AsyncSession, fake_subject_cleanup
):
    client_id = uuid.uuid4()
    wut, tt = await _make_types(db_session, TEST_ORG_ID)
    t = Task(
        organization_id=TEST_ORG_ID,
        task_type_id=tt.id,
        code="T-FAIL",
        title="Task",
        subject_type="client",
        subject_id=client_id,
    )
    db_session.add(t)
    await db_session.commit()

    fake_subject_cleanup.fail_on_delete_services.add("documents")
    res = await async_client.delete(f"{BASE}/client/{client_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 503
    assert (await db_session.get(Task, t.id)) is not None


async def test_lead_impact_and_delete(async_client, db_session: AsyncSession, fake_subject_cleanup):
    now = datetime.now(timezone.utc)
    lead_id = uuid.uuid4()
    _, tt = await _make_types(db_session, TEST_ORG_ID)

    t1 = Task(
        organization_id=TEST_ORG_ID,
        task_type_id=tt.id,
        code="L-1",
        title="Lead follow-up",
        subject_type="revenue.lead",
        subject_id=lead_id,
    )
    db_session.add(t1)
    await db_session.flush()
    t_sub = Task(
        organization_id=TEST_ORG_ID,
        task_type_id=tt.id,
        code="L-1A",
        title="Sub-task",
        parent_task_id=t1.id,
    )
    rule = RecurringTaskRule(
        organization_id=TEST_ORG_ID,
        subject_type="lead",
        subject_id=lead_id,
        next_run_at=now + timedelta(days=2),
    )
    db_session.add_all([t_sub, rule])
    await db_session.commit()

    imp = await async_client.get(f"{BASE}/lead/{lead_id}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert imp.status_code == 200
    deletes = {r["kind"]: r["count"] for r in imp.json()["deletes"]}
    assert deletes == {"tasks": 2, "recurring_rules": 1}

    res = await async_client.delete(f"{BASE}/revenue.lead/{lead_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 204
    assert (await db_session.execute(select(func.count()).select_from(Task).where(Task.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(RecurringTaskRule).where(RecurringTaskRule.organization_id == TEST_ORG_ID))).scalar_one() == 0


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "deliv-secret")
    sid = uuid.uuid4()
    r = await async_client.get(f"{BASE}/client/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await async_client.get(
        f"{BASE}/client/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "deliv-secret"},
    )
    assert r_ok.status_code == 200
