"""
The approval engine: who approves each step of a request, and what a decision does.

Control decides *who* may approve (routing, delegation, self-approval, quorum); the service that
owns the subject decides *what* approval does (gap plan C4).

An approver rule (a policy step's `approver_selector`) is one of:

    {"kind": "users", "user_ids": ["..."]}            these people
    {"kind": "manager"}                                the requester's manager, from context.manager_user_id
    {"kind": "unit_head"}                              the head of context.unit_id, moving up while a unit
                                                       has no head or its head may not decide (A7)
    {"kind": "permission_pool", "permission": "x.y"}   anyone holding the permission (any one decides, A8)
    {"kind": "context_users", "key": "k"}             the people the raising service names in context[k]
                                                       (People's role change slots, C4.5)

plus, on any of them:

    "fallback": {another rule}       used when this one finds nobody
    "allow_self_approval": true      the requester is not barred: they decide if they hold the step's pool
                                     permission, or are a superuser (Finance's exception). They are still
                                     never chosen as an approver.

A rule that finds nobody, with no fallback that does, goes to holders of control.approval.manage,
so a request never waits on no one. Approvers are worked out when a step starts, with that day's
delegations; someone a named approver delegates to later may still decide while the delegation runs. Nobody in context.no_approve_user_ids may decide, nor anyone who approved an earlier
step, nor the requester unless the rule allows it.

A request's context may carry: amount, discount_pct, unit_id, manager_user_id, no_approve_user_ids.
Policy conditions and step skip conditions are JSON Logic over that context.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AlreadyDecidedError,
    DecideInOwningServiceError,
    InvalidStateTransitionError,
    NotAllowedToDecideError,
    NotAnApproverError,
    SelfApprovalNotAllowedError,
    StepNotActiveError,
    SubjectChangedError,
)
from models.decision import ApprovalDecision, ApprovalDelegation
from models.policy import ApprovalPolicy, ApprovalPolicyStep
from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from services import json_logic
from services.identity_client import IdentityClient
import permissions

OPEN_STATUSES = frozenset({"pending", "in_progress"})
TERMINAL_STATUSES = frozenset({"approved", "rejected", "revision_required", "cancelled", "expired"})
# Whoever may manage approvals decides when a rule finds nobody at all.
LAST_RESORT_POOL = permissions.APPROVAL_MANAGE

# A delegate's row on a step, and the decision taken through a pool (who it was is on the decision).
RESOLVED_BY_RULE = "rule"
RESOLVED_BY_DELEGATION = "delegation"
RESOLVED_BY_POOL = "pool"
RESOLVED_BY_SELF = "self"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --- Context -----------------------------------------------------------------


def _uuid(value: Any) -> Optional[uuid.UUID]:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _uuids(values: Any) -> set[uuid.UUID]:
    if not isinstance(values, list):
        return set()
    return {u for u in (_uuid(v) for v in values) if u is not None}


def condition_holds(rule: Optional[dict], context: dict) -> bool:
    """An empty condition always holds."""
    if not rule:
        return True
    return json_logic.truthy(json_logic.evaluate(rule, context))


# --- Who may not decide ------------------------------------------------------


async def earlier_approvers(session: AsyncSession, request_id: uuid.UUID) -> set[uuid.UUID]:
    rows = await session.execute(
        select(ApprovalDecision.actor_user_id).where(
            ApprovalDecision.request_id == request_id, ApprovalDecision.decision == "approve"
        )
    )
    return set(rows.scalars().all())


async def barred(session: AsyncSession, req: ApprovalRequest, rule: dict) -> set[uuid.UUID]:
    """Everyone who may not decide the request's current step."""
    context = req.context or {}
    out = _uuids(context.get("no_approve_user_ids")) | await earlier_approvers(session, req.id)
    if not rule.get("allow_self_approval"):
        out.add(req.requested_by)
    return out


async def passed_over(session: AsyncSession, req: ApprovalRequest, rule: dict) -> set[uuid.UUID]:
    """Who is never chosen as an approver: those barred, and always the requester (a head's own request goes up, A7)."""
    return await barred(session, req, rule) | {req.requested_by}


# --- Resolving a rule ----------------------------------------------------------


@dataclass
class Resolution:
    user_ids: list[uuid.UUID] = field(default_factory=list)
    pool_permission: Optional[str] = None

    @property
    def empty(self) -> bool:
        return not self.user_ids and not self.pool_permission


async def _resolve_one(
    identity: IdentityClient, org_id: uuid.UUID, rule: dict, context: dict, excluded: set[uuid.UUID]
) -> Resolution:
    kind = rule.get("kind")
    if kind == "users":
        return Resolution(user_ids=[u for u in _ordered_uuids(rule.get("user_ids")) if u not in excluded])
    if kind == "context_users" and isinstance(rule.get("key"), str):
        # The service that raised the request names the approvers (C4.5: role changes keep People's routing).
        return Resolution(user_ids=[u for u in _ordered_uuids(context.get(rule["key"])) if u not in excluded])
    if kind == "manager":
        manager = _uuid(context.get("manager_user_id"))
        return Resolution(user_ids=[manager] if manager and manager not in excluded else [])
    if kind == "unit_head":
        unit_id = _uuid(context.get("unit_id"))
        if unit_id is None:
            return Resolution()
        heads = [h for h in await identity.unit_heads(org_id, unit_id) if h not in excluded]
        return Resolution(user_ids=heads[:1])
    if kind == "permission_pool" and isinstance(rule.get("permission"), str) and rule["permission"]:
        return Resolution(pool_permission=rule["permission"])
    return Resolution()


def _ordered_uuids(values: Any) -> list[uuid.UUID]:
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(u for u in (_uuid(v) for v in values) if u is not None))


async def resolve(
    identity: IdentityClient, org_id: uuid.UUID, rule: dict, context: dict, excluded: set[uuid.UUID]
) -> Resolution:
    """The rule's approvers, else its fallback's (and so on), else the approvals managers' pool."""
    current: Any = rule
    seen = 0
    while isinstance(current, dict) and seen < 5:  # a fallback chain is short; never loop forever
        found = await _resolve_one(identity, org_id, current, context, excluded)
        if not found.empty:
            return found
        current = current.get("fallback")
        seen += 1
    return Resolution(pool_permission=LAST_RESORT_POOL)


# --- Delegation ----------------------------------------------------------------


def covers(delegation: ApprovalDelegation, request_type: str) -> bool:
    raw = (delegation.request_types or "*").strip()
    return raw == "*" or request_type in {t.strip() for t in raw.split(",")}


async def delegates_of(
    session: AsyncSession, org_id: uuid.UUID, user_ids: Iterable[uuid.UUID], request_type: str, at: datetime
) -> dict[uuid.UUID, uuid.UUID]:
    """{approver: delegate} for approvers away today (one level: a delegate's own delegation isn't followed)."""
    ids = list(user_ids)
    if not ids:
        return {}
    naive = at.replace(tzinfo=None)
    rows = await session.execute(
        select(ApprovalDelegation).where(
            ApprovalDelegation.organization_id == org_id,
            ApprovalDelegation.from_user_id.in_(ids),
        )
    )
    out: dict[uuid.UUID, uuid.UUID] = {}
    for d in rows.scalars().all():
        start, end = (d.valid_from.replace(tzinfo=None), d.valid_to.replace(tzinfo=None))
        if start <= naive < end and covers(d, request_type):
            out.setdefault(d.from_user_id, d.to_user_id)
    return out


async def delegators_to(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, at: datetime) -> set[uuid.UUID]:
    """Who has handed (some of) their approvals to this user at this moment."""
    naive = at.replace(tzinfo=None)
    rows = await session.execute(
        select(ApprovalDelegation).where(
            ApprovalDelegation.organization_id == org_id, ApprovalDelegation.to_user_id == user_id
        )
    )
    return {
        d.from_user_id for d in rows.scalars().all()
        if d.valid_from.replace(tzinfo=None) <= naive < d.valid_to.replace(tzinfo=None)
    }


# --- Starting steps -------------------------------------------------------------


async def _policy_step(session: AsyncSession, policy_id: uuid.UUID, seq: int) -> Optional[ApprovalPolicyStep]:
    res = await session.execute(
        select(ApprovalPolicyStep).where(ApprovalPolicyStep.policy_id == policy_id, ApprovalPolicyStep.seq == seq)
    )
    return res.scalars().first()


async def _steps(session: AsyncSession, request_id: uuid.UUID) -> list[ApprovalStep]:
    res = await session.execute(
        select(ApprovalStep).where(ApprovalStep.request_id == request_id).order_by(ApprovalStep.seq)
    )
    return list(res.scalars().all())


async def start_next_step(session: AsyncSession, identity: IdentityClient, req: ApprovalRequest) -> Optional[ApprovalStep]:
    """
    Start the first waiting step whose skip condition doesn't hold, with its approvers; when none is
    left, the request is approved. Returns the step started, or None.
    """
    context = req.context or {}
    moment = now_utc()
    for step in await _steps(session, req.id):
        if step.status != "pending":
            continue
        policy_step = await _policy_step(session, req.policy_id, step.seq)
        if policy_step is not None and policy_step.skip_condition and condition_holds(policy_step.skip_condition, context):
            step.status = "skipped"
            step.completed_at = moment
            continue

        rule = step.approver_rule or {}
        excluded = await passed_over(session, req, rule)
        found = await resolve(identity, req.organization_id, rule, context, excluded)
        step.status = "active"
        step.activated_at = moment
        step.pool_permission = found.pool_permission
        allow_delegation = policy_step.allow_delegation if policy_step is not None else True
        delegates = await delegates_of(session, req.organization_id, found.user_ids, req.request_type, moment) if allow_delegation else {}
        for user_id in found.user_ids:
            session.add(ApprovalStepAssignee(step_id=step.id, approver_user_id=user_id, resolved_from=RESOLVED_BY_RULE, status="pending"))
            delegate = delegates.get(user_id)
            if delegate is not None and delegate not in excluded and delegate not in found.user_ids:
                session.add(
                    ApprovalStepAssignee(
                        step_id=step.id, approver_user_id=delegate, resolved_from=RESOLVED_BY_DELEGATION,
                        delegated_from_user_id=user_id, status="pending",
                    )
                )
        if req.status == "pending":
            req.status = "in_progress"
        await session.flush()
        return step

    req.status = "approved"
    req.decided_at = moment
    await session.flush()
    return None


async def materialize_steps(session: AsyncSession, req: ApprovalRequest, policy: ApprovalPolicy) -> None:
    """Copy the policy's steps onto the request, each with its approver rule as it stands now."""
    res = await session.execute(
        select(ApprovalPolicyStep).where(ApprovalPolicyStep.policy_id == policy.id).order_by(ApprovalPolicyStep.seq)
    )
    for ps in res.scalars().all():
        session.add(
            ApprovalStep(
                request_id=req.id, seq=ps.seq, name=ps.name, mode=ps.mode, quorum=ps.quorum,
                min_approvals=ps.min_approvals, status="pending", approver_rule=dict(ps.approver_selector or {}),
            )
        )
    await session.flush()


async def match_policy(
    session: AsyncSession, org_id: uuid.UUID, subject_type: str, request_type: str, context: dict
) -> Optional[ApprovalPolicy]:
    """The highest-priority active policy for the kind whose condition holds for this context."""
    res = await session.execute(
        select(ApprovalPolicy)
        .where(
            ApprovalPolicy.organization_id == org_id,
            ApprovalPolicy.subject_type == subject_type,
            ApprovalPolicy.request_type == request_type,
            ApprovalPolicy.status == "active",
        )
        .order_by(ApprovalPolicy.priority.desc(), ApprovalPolicy.version_no.desc())
    )
    return next((p for p in res.scalars().all() if condition_holds(p.condition, context)), None)


# --- Deciding -------------------------------------------------------------------


@dataclass(frozen=True)
class Decider:
    """Who is deciding, and (for a pool step) which permissions they hold."""

    user_id: uuid.UUID
    holds: frozenset[str] = frozenset()
    is_superuser: bool = False

    def has(self, permission: str) -> bool:
        return self.is_superuser or permission in self.holds


@dataclass(frozen=True)
class Outcome:
    step_completed: bool
    request_completed: bool
    # The named approver the decider stood in for, when they decided under a delegation.
    acted_for: Optional[uuid.UUID] = None


async def _active_step(session: AsyncSession, request_id: uuid.UUID) -> Optional[ApprovalStep]:
    res = await session.execute(
        select(ApprovalStep).where(ApprovalStep.request_id == request_id, ApprovalStep.status == "active")
    )
    return res.scalars().first()


async def _replayed(session: AsyncSession, req: ApprovalRequest, idempotency_key: Optional[str]) -> Optional[Outcome]:
    """The answer a decision sent before with this key got, when there was one."""
    if not idempotency_key:
        return None
    res = await session.execute(
        select(ApprovalDecision).where(
            ApprovalDecision.request_id == req.id, ApprovalDecision.idempotency_key == idempotency_key
        )
    )
    earlier = res.scalars().first()
    if earlier is None:
        return None
    step = await session.get(ApprovalStep, earlier.step_id)
    seat = await session.get(ApprovalStepAssignee, earlier.assignee_id) if earlier.assignee_id else None
    return Outcome(
        step_completed=step is not None and step.status != "active",
        request_completed=req.status in TERMINAL_STATUSES,
        acted_for=seat.delegated_from_user_id if seat is not None else None,
    )


async def _seat(
    session: AsyncSession, req: ApprovalRequest, step: ApprovalStep, decider: Decider
) -> ApprovalStepAssignee:
    """
    The caller's pending place on the step: named, delegated to, or a pool's (made now). A superuser
    deciding their own request takes a place when the rule allows self-approval (Finance's exception).
    """
    res = await session.execute(
        select(ApprovalStepAssignee).where(
            ApprovalStepAssignee.step_id == step.id,
            ApprovalStepAssignee.approver_user_id == decider.user_id,
            ApprovalStepAssignee.status == "pending",
        )
    )
    assignee = res.scalars().first()
    if assignee is not None:
        return assignee
    own_by_superuser = (
        decider.user_id == req.requested_by and decider.is_superuser and (step.approver_rule or {}).get("allow_self_approval")
    )
    standing_in = await _delegated_seat(session, req, step, decider.user_id)
    if standing_in is not None:
        return standing_in
    if own_by_superuser or (step.pool_permission and decider.has(step.pool_permission)):
        assignee = ApprovalStepAssignee(
            step_id=step.id, approver_user_id=decider.user_id,
            resolved_from=RESOLVED_BY_SELF if own_by_superuser else RESOLVED_BY_POOL, status="pending",
        )
        session.add(assignee)
        await session.flush()
        return assignee
    raise NotAnApproverError()


async def stands_in_for(
    session: AsyncSession, req: ApprovalRequest, step: ApprovalStep, user_id: uuid.UUID
) -> Optional[uuid.UUID]:
    """
    The named approver of the step who has handed this kind of approval to the user today, if any.
    A delegation counts on the day of the decision, not only when the step began (C4.5, as People's
    role changes always worked).
    """
    policy_step = await _policy_step(session, req.policy_id, step.seq)
    if policy_step is not None and not policy_step.allow_delegation:
        return None
    res = await session.execute(
        select(ApprovalStepAssignee.approver_user_id).where(
            ApprovalStepAssignee.step_id == step.id,
            ApprovalStepAssignee.resolved_from == RESOLVED_BY_RULE,
            ApprovalStepAssignee.status == "pending",
        )
    )
    named = list(res.scalars().all())
    delegates = await delegates_of(session, req.organization_id, named, req.request_type, now_utc())
    return next((approver for approver in named if delegates.get(approver) == user_id), None)


async def _delegated_seat(
    session: AsyncSession, req: ApprovalRequest, step: ApprovalStep, user_id: uuid.UUID
) -> Optional[ApprovalStepAssignee]:
    """A place for someone a named approver handed their approvals to after the step started."""
    owner = await stands_in_for(session, req, step, user_id)
    if owner is None:
        return None
    seat = ApprovalStepAssignee(
        step_id=step.id, approver_user_id=user_id, resolved_from=RESOLVED_BY_DELEGATION,
        delegated_from_user_id=owner, status="pending",
    )
    session.add(seat)
    await session.flush()
    return seat


def first_pool(rule: Any) -> str:
    """The first pool along a rule's fallback chain, else the approvals managers'."""
    current, seen = rule, 0
    while isinstance(current, dict) and seen < 5:
        if current.get("kind") == "permission_pool" and isinstance(current.get("permission"), str) and current["permission"]:
            return current["permission"]
        current = current.get("fallback")
        seen += 1
    return LAST_RESORT_POOL


async def escalate(session: AsyncSession, req: ApprovalRequest) -> Optional[ApprovalStep]:
    """
    Open the active step to its rule's pool as well (a named approver stalled; C4.5 keeps People's
    role change escalation). The named approvers keep their places. None when nothing is waiting.
    """
    if req.status not in OPEN_STATUSES:
        return None
    step = await _active_step(session, req.id)
    if step is None:
        return None
    if not step.pool_permission:
        step.pool_permission = first_pool(step.approver_rule or {})
        await session.flush()
    return step


async def _quorum_met(session: AsyncSession, step: ApprovalStep) -> bool:
    """`all`: every named approver approved (themselves or through their delegate). Otherwise any one."""
    if step.quorum != "all" or step.pool_permission:
        return True
    res = await session.execute(select(ApprovalStepAssignee).where(ApprovalStepAssignee.step_id == step.id))
    seats: dict[uuid.UUID, bool] = {}
    for a in res.scalars().all():
        owner = a.delegated_from_user_id or a.approver_user_id
        seats[owner] = seats.get(owner, False) or a.status == "approve"
    return all(seats.values())


async def _close_seats(session: AsyncSession, step: ApprovalStep, moment: datetime) -> None:
    """Approvers who didn't act on a finished step are no longer waited on."""
    res = await session.execute(
        select(ApprovalStepAssignee).where(
            ApprovalStepAssignee.step_id == step.id, ApprovalStepAssignee.status == "pending"
        )
    )
    for a in res.scalars().all():
        a.status = "not_needed"
        a.acted_at = moment


async def decide(
    session: AsyncSession,
    identity: IdentityClient,
    req: ApprovalRequest,
    decider: Decider,
    decision: str,
    comment: Optional[str],
    *,
    subject_version: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    via_service: bool = False,
) -> Outcome:
    replay = await _replayed(session, req, idempotency_key)
    if replay is not None:
        return replay

    if req.raised_via == "service" and not via_service:
        raise DecideInOwningServiceError(req.subject_type)
    if req.status not in OPEN_STATUSES:
        raise InvalidStateTransitionError(req.status, "decide")
    if subject_version is not None and req.subject_version is not None and subject_version != req.subject_version:
        raise SubjectChangedError(req.subject_version, subject_version)

    step = await _active_step(session, req.id)
    if step is None:
        raise StepNotActiveError()

    not_allowed = await barred(session, req, step.approver_rule or {})
    if decider.user_id in not_allowed:
        if decider.user_id == req.requested_by:
            raise SelfApprovalNotAllowedError()
        raise NotAllowedToDecideError()

    already = await session.execute(
        select(ApprovalDecision.id).where(
            ApprovalDecision.step_id == step.id, ApprovalDecision.actor_user_id == decider.user_id
        )
    )
    if already.first() is not None:
        raise AlreadyDecidedError()
    assignee = await _seat(session, req, step, decider)

    moment = now_utc()
    session.add(
        ApprovalDecision(
            request_id=req.id, step_id=step.id, assignee_id=assignee.id, actor_user_id=decider.user_id,
            decision=decision, comment=comment, acted_at=moment, idempotency_key=idempotency_key,
        )
    )
    assignee.status = decision
    assignee.acted_at = moment
    await session.flush()

    if decision == "approve":
        if not await _quorum_met(session, step):
            return Outcome(step_completed=False, request_completed=False)
        step.status = "approved"
        step.completed_at = moment
        await _close_seats(session, step, moment)
        await session.flush()
        await start_next_step(session, identity, req)
        return Outcome(
            step_completed=True, request_completed=req.status in TERMINAL_STATUSES, acted_for=assignee.delegated_from_user_id
        )

    final = "rejected" if decision == "reject" else "revision_required"
    step.status = final
    step.completed_at = moment
    await _close_seats(session, step, moment)
    req.status = final
    req.decided_at = moment
    await session.flush()
    return Outcome(step_completed=True, request_completed=True, acted_for=assignee.delegated_from_user_id)


def waiting_on(user_id: uuid.UUID, held: Iterable[str], delegators: Iterable[uuid.UUID] = ()):
    """
    SQL: active steps the user may decide now, by name or through a pool permission they hold, or
    named to someone in `delegators` (who handed their approvals to the user today). A delegation
    limited to some kinds is checked per request (`stands_in_for`).
    """
    named = select(ApprovalStepAssignee.step_id).where(
        ApprovalStepAssignee.approver_user_id == user_id, ApprovalStepAssignee.status == "pending"
    )
    held = list(held)
    conditions = [ApprovalStep.id.in_(named)]
    delegators = list(delegators)
    if delegators:
        stand_in = select(ApprovalStepAssignee.step_id).where(
            ApprovalStepAssignee.approver_user_id.in_(delegators),
            ApprovalStepAssignee.resolved_from == RESOLVED_BY_RULE,
            ApprovalStepAssignee.status == "pending",
        )
        conditions.append(ApprovalStep.id.in_(stand_in))
    if held:
        conditions.append(ApprovalStep.pool_permission.in_(held))
    return select(ApprovalStep.request_id).where(ApprovalStep.status == "active", or_(*conditions))
