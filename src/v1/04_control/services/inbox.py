"""
"Waiting for me": the approval requests whose current step the caller may decide now (gap plan C4.1,
request R4). One row per request, oldest first, with the exact total.

A step waits on the caller when they are one of its named approvers (their seat still pending,
delegates included) or hold its pool permission, and the request's rules don't bar them (the
requester, the no-approve list, someone who approved an earlier step) and they haven't decided this
step yet. The pool match is SQL; the rest is checked per request, so the total is exact.
"""

from datetime import datetime
from typing import Any, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.decision import ApprovalDecision
from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from schemas.approvals import InboxItem, InboxResponse
from schemas.common import UserRef
from services import approval_engine as engine
from services.identity_client import Actor, IdentityClient

# Where each kind is decided in the console (the owning service's own screen).
LINKS = {
    "revenue.quotation": "/quotations/{id}",
    "revenue.ad_campaign": "/marketing/campaigns/{id}",
    "people.leave_request": "/people/leaves",
    "finance.expense": "/expenses/{id}",
    "finance.bill": "/bills/{id}",
    "management.budget": "/budgets/{id}",
    "people.role_change": "/people/role-changes",
}
# Scan at most this many candidates for one inbox (an approver with more has bigger problems).
MAX_CANDIDATES = 2000


def link_for(subject_type: str, subject_id: uuid.UUID) -> str:
    template = LINKS.get(subject_type)
    return template.format(id=subject_id) if template else "/approvals"


def _amount(context: dict[str, Any]) -> Optional[float]:
    value = context.get("amount")
    return float(value) if isinstance(value, (int, float)) else None


async def _waits_on(session: AsyncSession, req: ApprovalRequest, step: ApprovalStep, actor: Actor) -> bool:
    user_id = actor.user_id
    if user_id in await engine.barred(session, req, step.approver_rule or {}):
        return False
    # A policy that allows self-approval seats only a superuser on their own request (A1); the
    # owning services refuse anyone else, so it isn't waiting on them.
    if req.requested_by == user_id and not actor.is_superuser:
        return False
    decided = await session.execute(
        select(ApprovalDecision.id).where(ApprovalDecision.step_id == step.id, ApprovalDecision.actor_user_id == user_id).limit(1)
    )
    if decided.first() is not None:
        return False
    return await _has_a_place(session, req, step, actor)


async def _has_a_place(session: AsyncSession, req: ApprovalRequest, step: ApprovalStep, actor: Actor) -> bool:
    """Named on the step, in its pool, or standing in for a named approver (their delegation covers this kind)."""
    if step.pool_permission and actor.has(step.pool_permission):
        return True
    seat = await session.execute(
        select(ApprovalStepAssignee.id).where(
            ApprovalStepAssignee.step_id == step.id,
            ApprovalStepAssignee.approver_user_id == actor.user_id,
            ApprovalStepAssignee.status == "pending",
        ).limit(1)
    )
    if seat.first() is not None:
        return True
    return await engine.stands_in_for(session, req, step, actor.user_id) is not None


async def inbox(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    subject_type: Optional[str],
    limit: int,
    offset: int,
) -> InboxResponse:
    held = actor.permissions
    delegators = await engine.delegators_to(session, actor.organization_id, actor.user_id, engine.now_utc())
    query = (
        select(ApprovalRequest, ApprovalStep)
        .join(ApprovalStep, ApprovalStep.request_id == ApprovalRequest.id)
        .where(
            ApprovalRequest.organization_id == actor.organization_id,
            ApprovalRequest.status.in_(engine.OPEN_STATUSES),
            ApprovalStep.status == "active",
            ApprovalRequest.id.in_(engine.waiting_on(actor.user_id, held, delegators)),
        )
        .order_by(ApprovalRequest.created_at.asc(), ApprovalRequest.id.asc())
        .limit(MAX_CANDIDATES)
    )
    if subject_type:
        query = query.where(ApprovalRequest.subject_type == subject_type)

    waiting: list[tuple[ApprovalRequest, ApprovalStep]] = []
    seen: set[uuid.UUID] = set()
    for req, step in (await session.execute(query)).all():
        if req.id in seen:
            continue
        if await _waits_on(session, req, step, actor):
            waiting.append((req, step))
            seen.add(req.id)

    page = waiting[offset: offset + limit]
    names = await identity.names(actor.organization_id, sorted({req.requested_by for req, _ in page}, key=str))
    data = [
        InboxItem(
            id=req.id,
            kind=req.subject_type,
            request_type=req.request_type,
            subject_id=req.subject_id,
            title=req.title,
            requested_by=UserRef(id=req.requested_by, name=names.get(req.requested_by, "Someone")),
            requested_at=req.created_at,
            amount=_amount(req.context or {}),
            currency=(req.context or {}).get("currency"),
            version=req.subject_version,
            step=step.name,
            decided_in="service" if req.raised_via == "service" else "control",
            link=link_for(req.subject_type, req.subject_id),
        )
        for req, step in page
    ]
    return InboxResponse(data=data, total=len(waiting), limit=limit, offset=offset)
