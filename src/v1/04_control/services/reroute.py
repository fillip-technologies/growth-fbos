"""
Open requests raised before the approval engine (gap plan E10, A17): their only approver was the
requester (the old stub), whom the self-approval check refuses, so nobody could decide them.

Each open request of the given kinds that nobody has decided yet starts again under the policy that
matches it today (the organization's default made if it has none): its steps are rebuilt and the
first one starts with real approvers. A request someone already decided a step of is left alone.
"""

from dataclasses import dataclass, field
from typing import Iterable

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.decision import ApprovalDecision
from models.request import ApprovalRequest, ApprovalStep
from services import approval_engine as engine
from services.default_policies import ensure_default_policy
from services.identity_client import IdentityClient


@dataclass
class RerouteReport:
    checked: int = 0
    rerouted: int = 0
    left_decided: int = 0
    no_policy: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)


async def reroute_open_requests(
    session: AsyncSession, identity: IdentityClient, subject_types: Iterable[str], apply: bool
) -> RerouteReport:
    report = RerouteReport()
    rows = await session.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.subject_type.in_(list(subject_types)),
            ApprovalRequest.status.in_(engine.OPEN_STATUSES),
        ).order_by(ApprovalRequest.created_at)
    )
    for req in rows.scalars().all():
        report.checked += 1
        decided = await session.execute(select(ApprovalDecision.id).where(ApprovalDecision.request_id == req.id).limit(1))
        if decided.first() is not None:
            report.left_decided += 1
            continue
        context = req.context or {}
        await ensure_default_policy(session, req.organization_id, req.subject_type, req.request_type)
        policy = await engine.match_policy(session, req.organization_id, req.subject_type, req.request_type, context)
        if policy is None:
            report.no_policy += 1
            continue
        report.rerouted += 1
        report.by_kind[req.subject_type] = report.by_kind.get(req.subject_type, 0) + 1
        if not apply:
            continue
        await session.execute(delete(ApprovalStep).where(ApprovalStep.request_id == req.id))
        req.policy_id, req.policy_version, req.status = policy.id, policy.version_no, "pending"
        await session.flush()
        await engine.materialize_steps(session, req, policy)
        await engine.start_next_step(session, identity, req)
    if apply:
        await session.commit()
    else:
        await session.rollback()  # default policies made while reporting are not kept
    return report
