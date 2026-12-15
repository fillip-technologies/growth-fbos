"""Tests for Control internal subject impact & cleanup endpoints (DEL-5)."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.policy import ApprovalPolicy
from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from models.sla import SlaEscalation, SlaException, SlaInstance, SlaPolicy
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/control/v1/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def _seed_control_records(db: AsyncSession, org_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID):
    now = datetime.now(timezone.utc)
    policy = SlaPolicy(
        organization_id=org_id,
        code=f"pol-{uuid.uuid4().hex[:6]}",
        name="Task SLA",
        subject_type=subject_type,
        metric="completion",
        condition={},
        target_minutes=60,
        start_on="created",
        stop_on=["done"],
    )
    db.add(policy)
    await db.flush()

    app_policy = ApprovalPolicy(
        organization_id=org_id,
        code=f"app-{uuid.uuid4().hex[:6]}",
        name="Task Approval",
        subject_type=subject_type,
        request_type="completion",
    )
    db.add(app_policy)
    await db.flush()

    req1 = ApprovalRequest(
        policy_id=app_policy.id,
        organization_id=org_id,
        subject_type=subject_type,
        subject_id=subject_id,
        request_type="completion",
        title="Approve task",
        requested_by=TEST_USER_ID,
    )
    db.add(req1)
    await db.flush()

    req2 = ApprovalRequest(
        policy_id=app_policy.id,
        organization_id=org_id,
        subject_type=subject_type,
        subject_id=subject_id,
        request_type="completion",
        title="Re-approve task",
        requested_by=TEST_USER_ID,
        previous_request_id=req1.id,
    )
    db.add(req2)
    await db.flush()

    step = ApprovalStep(request_id=req1.id, seq=1, name="Manager")
    db.add(step)
    await db.flush()
    db.add(ApprovalStepAssignee(step_id=step.id, approver_user_id=TEST_USER_ID))

    sla = SlaInstance(
        policy_id=policy.id,
        organization_id=org_id,
        subject_type=subject_type,
        subject_id=subject_id,
        metric="completion",
        started_at=now,
        due_at=now + timedelta(hours=1),
        target_minutes=60,
    )
    db.add(sla)
    await db.flush()
    db.add(SlaException(instance_id=sla.id, reason_code="client_delay", description="Delay", effect="pause"))
    db.add(SlaEscalation(instance_id=sla.id, subject_type=subject_type, subject_id=subject_id, level=1, triggered_at=now))
    await db.commit()


async def test_impact_and_delete_task_with_aliases_and_org_isolation(async_client, db_session: AsyncSession):
    task_id = uuid.uuid4()
    other_org_task_id = task_id

    await _seed_control_records(db_session, TEST_ORG_ID, "delivery.task", task_id)
    await _seed_control_records(db_session, OTHER_ORG_ID, "delivery.task", other_org_task_id)

    # Query with short alias "task" -> still matches "delivery.task"
    res = await async_client.get(f"{BASE}/task/{task_id}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 200
    data = res.json()
    deletes = {row["kind"]: row["count"] for row in data["deletes"]}
    assert deletes == {"approval_requests": 2, "sla_instances": 1}
    assert data["unlinks"] == []

    del_res = await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert del_res.status_code == 204

    # Idempotent second DELETE
    del_res2 = await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert del_res2.status_code == 204

    # Target org rows deleted, child tables empty, other org untouched
    assert (await db_session.execute(select(func.count()).select_from(ApprovalRequest).where(ApprovalRequest.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(SlaInstance).where(SlaInstance.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(ApprovalRequest).where(ApprovalRequest.organization_id == OTHER_ORG_ID))).scalar_one() == 2
    assert (await db_session.execute(select(func.count()).select_from(SlaInstance).where(SlaInstance.organization_id == OTHER_ORG_ID))).scalar_one() == 1


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "secret-token")
    sid = uuid.uuid4()

    r1 = await async_client.get(f"{BASE}/task/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r1.status_code == 403

    r2 = await async_client.delete(
        f"{BASE}/task/{sid}",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "wrong"},
    )
    assert r2.status_code == 403

    r3 = await async_client.get(
        f"{BASE}/task/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "secret-token"},
    )
    assert r3.status_code == 200
