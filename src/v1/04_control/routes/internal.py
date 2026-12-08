"""
Approvals raised and decided by the service that owns the subject (gap plan C4 points 1-2).

Leave, expenses and quotations are approved from their own screens: the owning service checks its
own state (balance, version), then records the decision here and changes its own status only when
this answers `request_completed`. Requests raised here are refused on the public decision route,
so nobody skips those checks. Only other FBOS services may call these routes (internal token).
"""

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, status

import services.approvals as service
from dependencies import DatabaseSession, Identity, verify_internal_caller
from schemas.approvals import (
    ApprovalRequestCreate,
    ApprovalRequestResponse,
    DecisionCreate,
    DecisionResult,
    InternalCancel,
    InternalDecisionCreate,
    InternalRequestCreate,
)
from services.approval_engine import Decider
from services.approval_notices import after_change

router = APIRouter(prefix="/internal/approvals", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.post("/requests", response_model=ApprovalRequestResponse, status_code=status.HTTP_201_CREATED)
async def raise_request(
    payload: InternalRequestCreate,
    session: DatabaseSession,
    identity: Identity,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ApprovalRequestResponse:
    """Raise an approval for the requester; its first step starts with its approvers."""
    data = ApprovalRequestCreate(**payload.model_dump(exclude={"organization_id", "requester_user_id", "decided_in"}))
    raised_via = "service" if payload.decided_in == "service" else "internal"
    req = await service.create_approval_request(
        session, identity, payload.organization_id, payload.requester_user_id, data, idempotency_key, raised_via=raised_via
    )
    await session.commit()
    await after_change(session, identity, payload.organization_id, req.id, step_started=req.status == "in_progress")
    return req


@router.post("/requests/{request_id}/decisions", response_model=DecisionResult)
async def record_decision(
    request_id: uuid.UUID,
    payload: InternalDecisionCreate,
    session: DatabaseSession,
    identity: Identity,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> DecisionResult:
    """Record a decision taken on the owning service's screen; retried with the same key, the same answer."""
    decider = Decider(
        user_id=payload.actor_user_id, holds=frozenset(payload.actor_permissions), is_superuser=payload.actor_is_superuser
    )
    data = DecisionCreate(decision=payload.decision, comment=payload.comment, subject_version=payload.subject_version)
    result = await service.make_decision(
        session, identity, payload.organization_id, decider, request_id, data, idempotency_key, via_service=True
    )
    await session.commit()
    await after_change(
        session, identity, payload.organization_id, request_id, result.step_completed and not result.request_completed
    )
    return result


@router.post("/requests/{request_id}/cancel", response_model=ApprovalRequestResponse)
async def withdraw_request(request_id: uuid.UUID, payload: InternalCancel, session: DatabaseSession) -> ApprovalRequestResponse:
    """The owning service takes its request back (the expense was changed or deleted); no-op when already closed."""
    req = await service.withdraw_for_service(session, payload.organization_id, request_id)
    await session.commit()
    return req
