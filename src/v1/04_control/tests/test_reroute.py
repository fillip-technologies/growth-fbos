"""The one-off reroute of requests stuck on the old stub approver (gap plan E10)."""
import uuid

import pytest
from sqlalchemy import select

from models.policy import ApprovalPolicy, ApprovalPolicyStep
from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from services.reroute import reroute_open_requests
from tests.conftest import FakeIdentity, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _stuck_budget(db_session, requester: uuid.UUID, unit: uuid.UUID | None) -> ApprovalRequest:
    """A request as the old code left it: step 1 active, the requester its only approver."""
    policy = ApprovalPolicy(organization_id=TEST_ORG_ID, code=f"OLD-{uuid.uuid4().hex[:6]}", name="Old", subject_type="management.budget",
                            request_type="budget", priority=0, version_no=1, status="retired")
    db_session.add(policy)
    await db_session.flush()
    db_session.add(ApprovalPolicyStep(policy_id=policy.id, seq=1, name="Old", approver_selector={"role": "x"}))
    req = ApprovalRequest(organization_id=TEST_ORG_ID, policy_id=policy.id, subject_type="management.budget", subject_id=uuid.uuid4(),
                          request_type="budget", title="Budget", requested_by=requester, status="in_progress",
                          context={"unit_id": str(unit)} if unit else {})
    db_session.add(req)
    await db_session.flush()
    step = ApprovalStep(request_id=req.id, seq=1, name="Old", status="active")
    db_session.add(step)
    await db_session.flush()
    db_session.add(ApprovalStepAssignee(step_id=step.id, approver_user_id=requester, status="pending"))
    await db_session.flush()
    return req


async def test_stuck_requests_get_real_approvers(db_session, fake_identity: FakeIdentity):
    unit, head, requester = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    scoped = await _stuck_budget(db_session, requester, unit)
    org_wide = await _stuck_budget(db_session, requester, None)
    await db_session.commit()

    report = await reroute_open_requests(db_session, fake_identity, ["management.budget"], apply=False)
    assert (report.checked, report.rerouted) == (2, 2)

    report = await reroute_open_requests(db_session, fake_identity, ["management.budget"], apply=True)
    assert report.rerouted == 2
    steps = {s.request_id: s for s in (await db_session.execute(select(ApprovalStep).where(ApprovalStep.status == "active"))).scalars()}
    named = (await db_session.execute(select(ApprovalStepAssignee.approver_user_id).where(ApprovalStepAssignee.step_id == steps[scoped.id].id))).scalars().all()
    assert named == [head]
    assert steps[org_wide.id].pool_permission == "management.budget.approve"
