"""
Approvals raised and decided by the service that owns the subject (gap plan C4 points 1-2).

Leave, expenses, quotations and role changes are approved from their own screens: the owning service checks its
own state (balance, version), then records the decision here and changes its own status only when
this answers `request_completed`. Requests raised here are refused on the public decision route,
so nobody skips those checks. Only other FBOS services may call these routes (internal token).
"""

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

import services.approvals as service
import services.subject_cleanup as subject_cleanup
from dependencies import DatabaseSession, Identity, verify_internal_caller
from schemas.approvals import (
    ApprovalRequestCreate,
    ApprovalRequestResponse,
    DecisionCreate,
    DecisionResult,
    DelegationResponse,
    InternalCancel,
    InternalDecisionCreate,
    InternalDelegationCreate,
    InternalDelegationList,
    InternalEscalation,
    InternalRequestCreate,
)
from services.approval_engine import Decider
from services.approval_audit import audit_decision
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
    audit_decision(
        payload.organization_id, result, payload.decision, payload.comment, payload.actor_user_id, None, idempotency_key
    )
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


@router.post("/requests/{request_id}/escalations", response_model=ApprovalRequestResponse)
async def escalate_request(request_id: uuid.UUID, payload: InternalEscalation, session: DatabaseSession) -> ApprovalRequestResponse:
    """
    Open the waiting step to its pool as well, keeping its named approvers (a stalled role change,
    C4.5). The owning service tells people; a retry, or a closed request, changes nothing.
    """
    req = await service.escalate_for_service(session, payload.organization_id, request_id)
    await session.commit()
    return req


# --- Delegations on a user's behalf (People's role change delegations, C4.5) -------------------


@router.get("/delegations", response_model=InternalDelegationList)
async def list_delegations(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_user_id: uuid.UUID = Query(...),
    request_type: Optional[str] = Query(None, description="Only delegations that cover this kind"),
) -> InternalDelegationList:
    """The user's delegations, latest start first."""
    return InternalDelegationList(data=await service.delegations_from(session, organization_id, from_user_id, request_type))


@router.post("/delegations", response_model=DelegationResponse, status_code=status.HTTP_201_CREATED)
async def create_delegation(payload: InternalDelegationCreate, session: DatabaseSession) -> DelegationResponse:
    """Hand the user's approvals (of `request_types`, else all) to someone else for the period; the end is exclusive."""
    delegation = await service.create_delegation(session, payload.organization_id, payload.from_user_id, payload, None)
    await session.commit()
    return delegation


@router.delete("/delegations/{delegation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def end_delegation(
    delegation_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_user_id: uuid.UUID = Query(...),
) -> Response:
    """End one of the user's delegations (404 when it isn't theirs)."""
    await service.end_delegation(session, organization_id, from_user_id, delegation_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


subjects_router = APIRouter(
    prefix="/internal/subjects", tags=["internal"], dependencies=[Depends(verify_internal_caller)]
)


@subjects_router.get("/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@subjects_router.delete("/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_records(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
