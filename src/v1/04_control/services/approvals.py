"""Business logic for the Approvals module: requests, policies and delegations.

Who approves each step and what a decision does live in services/approval_engine.py.
Request lifecycle: pending -> in_progress (a step is active) -> approved | rejected |
revision_required | cancelled.
"""

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ApprovalRequestNotFoundError,
    CommentRequiredError,
    DelegationNotFoundError,
    DelegationOverlapError,
    DuplicateOpenRequestError,
    InvalidConditionError,
    InvalidStateTransitionError,
    NoApprovalPolicyError,
    NotRequesterError,
    ValidationFailedError,
)
from models.decision import ApprovalDelegation
from models.policy import ApprovalPolicy, ApprovalPolicyStep
from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from schemas.approvals import (
    ApprovalCancel,
    ApprovalPolicyInput,
    ApprovalPolicyResponse,
    ApprovalPolicyStepResponse,
    ApprovalRequestCreate,
    ApprovalRequestResponse,
    ApprovalStepResponse,
    DecisionCreate,
    DecisionResult,
    DelegationCreate,
    DelegationResponse,
    PolicyRef,
    StepAssigneeResponse,
)
from schemas.common import PageMeta, PageResponse, SubjectRef
from services import approval_engine as engine, json_logic
from services.default_policies import ensure_default_policy
from services.identity_client import Actor, IdentityClient
from services.pagination import paginate_by_id
from services.refs import user_ref
import permissions

_OPEN_STATUSES = engine.OPEN_STATUSES
DECISIONS = ("approve", "reject", "request_revision")


# --- Response builders -------------------------------------------------------


async def _to_request_response(session: AsyncSession, req: ApprovalRequest) -> ApprovalRequestResponse:
    policy = await session.get(ApprovalPolicy, req.policy_id)
    policy_ref = PolicyRef(code=policy.code if policy else "", version_no=req.policy_version)

    steps_res = await session.execute(
        select(ApprovalStep).where(ApprovalStep.request_id == req.id).order_by(ApprovalStep.seq)
    )
    steps = list(steps_res.scalars().all())

    steps_out = []
    for step in steps:
        assignees_res = await session.execute(
            select(ApprovalStepAssignee).where(ApprovalStepAssignee.step_id == step.id)
        )
        assignees = list(assignees_res.scalars().all())
        steps_out.append(
            ApprovalStepResponse(
                seq=step.seq,
                name=step.name,
                mode=step.mode,
                quorum=step.quorum,
                status=step.status,
                pool_permission=step.pool_permission,
                assignees=[
                    StepAssigneeResponse(
                        user=user_ref(a.approver_user_id, "Approver"),
                        status=a.status,
                        delegated_from=user_ref(a.delegated_from_user_id, "Delegator")
                        if a.delegated_from_user_id
                        else None,
                        acted_at=a.acted_at,
                    )
                    for a in assignees
                ],
            )
        )

    return ApprovalRequestResponse(
        id=req.id,
        subject=SubjectRef(type=req.subject_type, id=req.subject_id),
        subject_version=req.subject_version,
        request_type=req.request_type,
        title=req.title,
        status=req.status,
        requested_by=user_ref(req.requested_by, "Requester"),
        reason=req.reason,
        priority=req.priority,
        context=req.context or {},
        policy=policy_ref,
        steps=steps_out,
        created_at=req.created_at,
        decided_at=req.decided_at,
    )


# --- Approval requests -------------------------------------------------------


async def create_approval_request(
    session: AsyncSession,
    identity: IdentityClient,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    data: ApprovalRequestCreate,
    idempotency_key: Optional[str],
    raised_via: str = "api",
) -> ApprovalRequestResponse:
    """Raise a request under the policy that matches its context, and start its first step."""
    if idempotency_key:
        existing_res = await session.execute(
            select(ApprovalRequest).where(
                ApprovalRequest.organization_id == org_id,
                ApprovalRequest.idempotency_key == idempotency_key,
            )
        )
        existing = existing_res.scalars().first()
        if existing:
            return await _to_request_response(session, existing)

    dup_res = await session.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.organization_id == org_id,
            ApprovalRequest.subject_type == data.subject.type,
            ApprovalRequest.subject_id == data.subject.id,
            ApprovalRequest.request_type == data.request_type,
            ApprovalRequest.status.in_(_OPEN_STATUSES),
        )
    )
    if dup_res.scalars().first():
        raise DuplicateOpenRequestError()

    context = data.context or {}
    policy = await engine.match_policy(session, org_id, data.subject.type, data.request_type, context)
    if not policy and await ensure_default_policy(session, org_id, data.subject.type, data.request_type):
        policy = await engine.match_policy(session, org_id, data.subject.type, data.request_type, context)
    if not policy:
        raise NoApprovalPolicyError()

    req = ApprovalRequest(
        id=data.id or uuid.uuid4(),
        organization_id=org_id,
        policy_id=policy.id,
        subject_type=data.subject.type,
        subject_id=data.subject.id,
        subject_version=data.subject_version,
        request_type=data.request_type,
        title=data.title,
        context=context,
        requested_by=user_id,
        reason=data.reason,
        priority=data.priority,
        policy_version=policy.version_no,
        idempotency_key=idempotency_key,
        status="pending",
        raised_via=raised_via,
    )
    session.add(req)
    await session.flush()
    await engine.materialize_steps(session, req, policy)
    await engine.start_next_step(session, identity, req)
    return await _to_request_response(session, req)


async def list_approval_requests(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    inbox: Optional[str],
    status_filter: Optional[str],
    request_type: Optional[str],
    subject_type: Optional[str],
    subject_id: Optional[uuid.UUID],
    limit: int,
    cursor: Optional[str],
    own_records_of: Optional[uuid.UUID] = None,
) -> PageResponse[ApprovalRequestResponse]:
    """Requests matching the filters; only `own_records_of`'s own ones when it is given."""
    query = select(ApprovalRequest).where(ApprovalRequest.organization_id == org_id)
    if own_records_of is not None:
        query = query.where(own_requests(own_records_of))

    if status_filter is not None:
        query = query.where(ApprovalRequest.status == status_filter)
    if request_type is not None:
        query = query.where(ApprovalRequest.request_type == request_type)
    if subject_type is not None:
        query = query.where(ApprovalRequest.subject_type == subject_type)
    if subject_id is not None:
        query = query.where(ApprovalRequest.subject_id == subject_id)
    if inbox == "requested_by_me":
        query = query.where(ApprovalRequest.requested_by == caller_user_id)

    rows, page = await paginate_by_id(session, query, ApprovalRequest, limit, cursor)
    data = [await _to_request_response(session, r) for r in rows]
    return PageResponse(data=data, page=page)


async def get_approval_request(
    session: AsyncSession, org_id: uuid.UUID, request_id: uuid.UUID
) -> ApprovalRequestResponse:
    req = await _get_request(session, org_id, request_id)
    return await _to_request_response(session, req)


def own_requests(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Someone's own approval requests: the ones they raised or are (or were) asked to decide."""
    asked_to_decide = (
        select(ApprovalStep.request_id)
        .join(ApprovalStepAssignee, ApprovalStepAssignee.step_id == ApprovalStep.id)
        .where(ApprovalStepAssignee.approver_user_id == user_id)
    )
    return or_(ApprovalRequest.requested_by == user_id, ApprovalRequest.id.in_(asked_to_decide))


async def ensure_own_request(
    session: AsyncSession, org_id: uuid.UUID, request_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Anyone else's request is "not found" for someone who may see only their own."""
    found = await session.execute(
        select(ApprovalRequest.id).where(
            ApprovalRequest.id == request_id, ApprovalRequest.organization_id == org_id, own_requests(user_id)
        )
    )
    if found.scalar_one_or_none() is None:
        raise ApprovalRequestNotFoundError(str(request_id))


async def _get_request(session: AsyncSession, org_id: uuid.UUID, request_id: uuid.UUID) -> ApprovalRequest:
    res = await session.execute(
        select(ApprovalRequest).where(ApprovalRequest.id == request_id, ApprovalRequest.organization_id == org_id)
    )
    req = res.scalars().first()
    if not req:
        raise ApprovalRequestNotFoundError(str(request_id))
    return req


async def make_decision(
    session: AsyncSession,
    identity: IdentityClient,
    org_id: uuid.UUID,
    decider: engine.Decider,
    request_id: uuid.UUID,
    data: DecisionCreate,
    idempotency_key: Optional[str],
    via_service: bool = False,
) -> DecisionResult:
    if data.decision not in DECISIONS:
        raise ValidationFailedError([{"field": "decision", "message": f"one of {', '.join(DECISIONS)}"}])
    if data.decision in ("reject", "request_revision") and not data.comment and not via_service:
        raise CommentRequiredError()

    req = await _get_request(session, org_id, request_id)
    outcome = await engine.decide(
        session, identity, req, decider, data.decision, data.comment,
        subject_version=data.subject_version, idempotency_key=idempotency_key, via_service=via_service,
    )
    return DecisionResult(
        request=await _to_request_response(session, req),
        step_completed=outcome.step_completed,
        request_completed=outcome.request_completed,
        acted_for=outcome.acted_for,
    )


async def cancel_approval_request(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    request_id: uuid.UUID,
    data: ApprovalCancel,
) -> ApprovalRequestResponse:
    req = await _get_request(session, org_id, request_id)
    if req.requested_by != actor.user_id and not actor.has(permissions.APPROVAL_MANAGE):
        raise NotRequesterError()
    if req.status not in _OPEN_STATUSES:
        raise InvalidStateTransitionError(req.status, "cancel")

    req.status = "cancelled"
    req.decided_at = datetime.now(timezone.utc)
    await session.flush()
    return await _to_request_response(session, req)


async def withdraw_for_service(session: AsyncSession, org_id: uuid.UUID, request_id: uuid.UUID) -> ApprovalRequestResponse:
    """
    The service that raised the request takes it back (its subject changed or is gone). A request
    already closed is left as it is, so a retry gets the same answer.
    """
    req = await _get_request(session, org_id, request_id)
    if req.status in _OPEN_STATUSES:
        req.status = "cancelled"
        req.decided_at = datetime.now(timezone.utc)
        await session.flush()
    return await _to_request_response(session, req)


async def escalate_for_service(session: AsyncSession, org_id: uuid.UUID, request_id: uuid.UUID) -> ApprovalRequestResponse:
    """
    The owning service opens a stalled step to its pool as well (People's role change escalation,
    C4.5). The named approvers keep their places; a closed request, or a step already open, is left as is.
    """
    req = await _get_request(session, org_id, request_id)
    await engine.escalate(session, req)
    return await _to_request_response(session, req)


# --- Delegations -------------------------------------------------------------


def _parse_request_types(raw: str) -> list[str]:
    if raw == "*" or not raw:
        return []
    return [t.strip() for t in raw.split(",") if t.strip()]


async def _to_delegation_response(session: AsyncSession, delegation: ApprovalDelegation) -> DelegationResponse:
    return DelegationResponse(
        id=delegation.id,
        from_user=user_ref(delegation.from_user_id, "Delegator"),
        to_user=user_ref(delegation.to_user_id, "Delegate"),
        request_types=_parse_request_types(delegation.request_types),
        valid_from=delegation.valid_from,
        valid_to=delegation.valid_to,
        reason=delegation.reason,
    )


async def list_delegations(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    limit: int,
    cursor: Optional[str],
) -> PageResponse[DelegationResponse]:
    query = select(ApprovalDelegation).where(
        ApprovalDelegation.organization_id == org_id,
        ApprovalDelegation.from_user_id == caller_user_id,
    )
    rows, page = await paginate_by_id(session, query, ApprovalDelegation, limit, cursor)
    data = [await _to_delegation_response(session, d) for d in rows]
    return PageResponse(data=data, page=page)


async def delegations_from(
    session: AsyncSession, org_id: uuid.UUID, from_user_id: uuid.UUID, request_type: Optional[str]
) -> list[DelegationResponse]:
    """A user's delegations, latest start first; with `request_type`, only those that cover it."""
    res = await session.execute(
        select(ApprovalDelegation)
        .where(ApprovalDelegation.organization_id == org_id, ApprovalDelegation.from_user_id == from_user_id)
        .order_by(ApprovalDelegation.valid_from.desc())
    )
    rows = [d for d in res.scalars().all() if request_type is None or engine.covers(d, request_type)]
    return [await _to_delegation_response(session, d) for d in rows]


async def create_delegation(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    data: DelegationCreate,
    idempotency_key: Optional[str],
) -> DelegationResponse:
    if data.to_user_id == caller_user_id:
        raise ValidationFailedError([{"field": "to_user_id", "message": "You cannot delegate to yourself"}])
    if data.valid_to <= data.valid_from:
        raise ValidationFailedError([{"field": "valid_to", "message": "Must be after the start"}])
    # Check for overlapping delegation from same user
    overlap_res = await session.execute(
        select(ApprovalDelegation).where(
            ApprovalDelegation.organization_id == org_id,
            ApprovalDelegation.from_user_id == caller_user_id,
            ApprovalDelegation.valid_from < data.valid_to,
            ApprovalDelegation.valid_to > data.valid_from,
        )
    )
    if overlap_res.scalars().first():
        raise DelegationOverlapError()

    if data.request_types is not None:
        raw_types = ",".join(data.request_types)
    else:
        raw_types = "*"

    delegation = ApprovalDelegation(
        organization_id=org_id,
        from_user_id=caller_user_id,
        to_user_id=data.to_user_id,
        request_types=raw_types,
        valid_from=data.valid_from,
        valid_to=data.valid_to,
        reason=data.reason,
        created_by=caller_user_id,
    )
    session.add(delegation)
    await session.flush()
    return await _to_delegation_response(session, delegation)


async def end_delegation(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    delegation_id: uuid.UUID,
) -> None:
    res = await session.execute(
        select(ApprovalDelegation).where(
            ApprovalDelegation.id == delegation_id,
            ApprovalDelegation.organization_id == org_id,
            ApprovalDelegation.from_user_id == caller_user_id,
        )
    )
    delegation = res.scalars().first()
    if not delegation:
        raise DelegationNotFoundError(str(delegation_id))
    await session.delete(delegation)
    await session.flush()


# --- Approval policies -------------------------------------------------------


async def _to_policy_response(session: AsyncSession, policy: ApprovalPolicy) -> ApprovalPolicyResponse:
    steps_res = await session.execute(
        select(ApprovalPolicyStep).where(ApprovalPolicyStep.policy_id == policy.id).order_by(ApprovalPolicyStep.seq)
    )
    steps = list(steps_res.scalars().all())
    return ApprovalPolicyResponse(
        code=policy.code,
        name=policy.name,
        subject_type=policy.subject_type,
        request_type=policy.request_type,
        condition=policy.condition or {},
        priority=policy.priority,
        steps=[
            ApprovalPolicyStepResponse(
                seq=s.seq,
                name=s.name,
                mode=s.mode,
                approver_selector=s.approver_selector or {},
                quorum=s.quorum,
                skip_condition=s.skip_condition,
            )
            for s in steps
        ],
        version_no=policy.version_no,
        status=policy.status,
    )


async def list_approval_policies(
    session: AsyncSession,
    org_id: uuid.UUID,
    limit: int,
    cursor: Optional[str],
) -> PageResponse[ApprovalPolicyResponse]:
    query = select(ApprovalPolicy).where(ApprovalPolicy.organization_id == org_id)
    rows, page = await paginate_by_id(session, query, ApprovalPolicy, limit, cursor)
    data = [await _to_policy_response(session, p) for p in rows]
    return PageResponse(data=data, page=page)


async def create_approval_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    data: ApprovalPolicyInput,
    idempotency_key: Optional[str],
) -> ApprovalPolicyResponse:
    rules = [data.condition] + [step.skip_condition for step in data.steps]
    unknown = set().union(*(json_logic.unknown_operators(rule) for rule in rules if rule))
    if unknown:
        raise InvalidConditionError(unknown)
    policy = ApprovalPolicy(
        organization_id=org_id,
        code=data.code,
        name=data.name,
        subject_type=data.subject_type,
        request_type=data.request_type,
        condition=data.condition,
        priority=data.priority,
        version_no=data.version_no,
        status=data.status,
    )
    session.add(policy)
    await session.flush()

    for step_input in data.steps:
        session.add(
            ApprovalPolicyStep(
                policy_id=policy.id,
                seq=step_input.seq,
                name=step_input.name,
                mode=step_input.mode,
                approver_selector=step_input.approver_selector,
                quorum=step_input.quorum,
                min_approvals=step_input.min_approvals,
                skip_condition=step_input.skip_condition,
                allow_delegation=step_input.allow_delegation,
            )
        )
    await session.flush()
    return await _to_policy_response(session, policy)


# --- Approval Requests Summary for Home/Gateway ------------------------------


async def get_approvals_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
) -> dict:
    from models.sla import SlaEscalation, SlaInstance

    # Pending approvals in the organization
    app_res = await session.execute(
        select(func.count(ApprovalRequest.id)).where(
            ApprovalRequest.organization_id == org_id,
            ApprovalRequest.status.in_(_OPEN_STATUSES),
        )
    )
    approvals_pending = int(app_res.scalar_one() or 0)

    # Open escalations
    esc_res = await session.execute(
        select(func.count(SlaEscalation.id))
        .join(SlaInstance, SlaEscalation.instance_id == SlaInstance.id)
        .where(
            SlaInstance.organization_id == org_id,
            SlaEscalation.status == "open",
        )
    )
    escalations_open = int(esc_res.scalar_one() or 0)

    return {
        "approvals_pending": approvals_pending,
        "escalations_open": escalations_open,
    }

