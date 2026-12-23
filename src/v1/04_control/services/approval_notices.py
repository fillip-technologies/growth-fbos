"""
Telling approvers a request has reached them (decision A15), in-app through communication.

Sent after the change is committed, whenever a step starts: named approvers and their delegates,
or, for a pool step, everyone holding the pool permission today (E8; whoever is given it later can
still decide). Nobody who may not decide is told. Never fails the action that started the step.
"""

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ApproverLookupUnavailableError
from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from services import approval_engine as engine
from services.identity_client import IdentityClient
from services.notification_client import notification_client

logger = logging.getLogger("control.notifications")

EVENT_TYPE = "approval.waiting"
ACTION_URL = "/approvals"


async def recipients(session: AsyncSession, identity: IdentityClient, req: ApprovalRequest) -> list[uuid.UUID]:
    """Who may decide the request's active step now; empty when no step is active."""
    step = (
        await session.execute(
            select(ApprovalStep).where(ApprovalStep.request_id == req.id, ApprovalStep.status == "active")
        )
    ).scalars().first()
    if step is None:
        return []
    named = await session.execute(
        select(ApprovalStepAssignee.approver_user_id).where(
            ApprovalStepAssignee.step_id == step.id, ApprovalStepAssignee.status == "pending"
        )
    )
    people = set(named.scalars().all())
    if step.pool_permission:
        people |= set(await identity.holders_of(req.organization_id, step.pool_permission))
    return sorted(people - await engine.barred(session, req, step.approver_rule or {}), key=str)


async def tell_approvers(session: AsyncSession, identity: IdentityClient, req: ApprovalRequest) -> None:
    try:
        people = await recipients(session, identity, req)
    except ApproverLookupUnavailableError:
        logger.warning("Approvers of request %s not told: identity could not be asked", req.id)
        return
    notification_client.notify(
        req.organization_id,
        [],
        roles={"approvers": people},
        data={"request_title": req.title, "reason": req.reason or "", "link": ACTION_URL},
        event_type=EVENT_TYPE,
        title=f"Waiting for your approval: {req.title}",
        body=req.reason or "A request is waiting for your decision.",
        action_url=ACTION_URL,
        subject_type=req.subject_type,
        subject_id=req.subject_id,
    )


async def after_change(
    session: AsyncSession, identity: IdentityClient, org_id: uuid.UUID, request_id: uuid.UUID, step_started: bool
) -> None:
    """After a commit: when a step has just started, tell its approvers."""
    if not step_started:
        return
    req = await session.get(ApprovalRequest, request_id)
    if req is None or req.organization_id != org_id or req.status not in engine.OPEN_STATUSES:
        return
    await tell_approvers(session, identity, req)
