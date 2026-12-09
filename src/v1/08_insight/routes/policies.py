import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query, status

import permissions
from dependencies import DatabaseSession, OrgId, UserId, require_permission
from schemas.common import PageResponse
from schemas.policies import (
    PolicyAcknowledgementResponse,
    PolicyCreate,
    PolicyResponse,
    PolicyUpdate,
    PolicyVersionCreate,
)
import services.policies as service

router = APIRouter(prefix="/policies", tags=["policies"])

CAN_READ = Depends(require_permission(permissions.POLICY_READ))
CAN_ACK = Depends(require_permission(permissions.POLICY_ACKNOWLEDGE))
CAN_MANAGE = Depends(require_permission(permissions.POLICY_MANAGE))


@router.get("", response_model=PageResponse[PolicyResponse], dependencies=[CAN_READ])
async def list_policies(
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    kind: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    review_due_before: Optional[date] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[PolicyResponse]:
    """List company policies and SOPs with current version and caller acknowledgement status."""
    return await service.list_policies(
        session,
        org_id,
        user_id,
        kind=kind,
        status_=status_,
        review_due_before=review_due_before,
        q=q,
        limit=limit,
        cursor=cursor,
    )


@router.post("", response_model=PolicyResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_policy(
    payload: PolicyCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyResponse:
    """Create a Policy or SOP (optionally publishing version 1 immediately)."""
    policy = await service.create_policy(session, org_id, user_id, payload)
    await session.commit()
    return policy


@router.get("/{policy_id}", response_model=PolicyResponse, dependencies=[CAN_READ])
async def get_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyResponse:
    """Get policy or SOP detail including full version history."""
    return await service.get_policy_response(session, org_id, policy_id, user_id)


@router.patch("/{policy_id}", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def update_policy(
    policy_id: uuid.UUID,
    payload: PolicyUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyResponse:
    """Update policy/SOP metadata or edit an unpublished draft version."""
    policy = await service.update_policy(session, org_id, policy_id, user_id, payload)
    await session.commit()
    return policy


@router.post("/{policy_id}/versions", response_model=PolicyResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_policy_version(
    policy_id: uuid.UUID,
    payload: PolicyVersionCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyResponse:
    """Create a new version (optionally publishing immediately and superseding prior version)."""
    policy = await service.create_version(session, org_id, policy_id, user_id, payload)
    await session.commit()
    return policy


@router.post("/{policy_id}/publish", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def publish_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyResponse:
    """Publish the latest draft version and mark prior published versions superseded."""
    policy = await service.publish_policy(session, org_id, policy_id, user_id)
    await session.commit()
    return policy


@router.post("/{policy_id}/retire", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def retire_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyResponse:
    """Retire a policy or SOP so no further acknowledgements are requested."""
    policy = await service.retire_policy(session, org_id, policy_id, user_id)
    await session.commit()
    return policy


@router.post("/{policy_id}/acknowledge", response_model=PolicyAcknowledgementResponse, dependencies=[CAN_ACK])
async def acknowledge_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> PolicyAcknowledgementResponse:
    """Record current user's acknowledgement of the active policy/SOP version idempotently."""
    ack = await service.acknowledge_policy(session, org_id, policy_id, user_id)
    await session.commit()
    return ack


@router.get("/{policy_id}/acknowledgements", response_model=list[PolicyAcknowledgementResponse], dependencies=[CAN_READ])
async def list_policy_acknowledgements(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    version_no: Optional[int] = Query(None),
) -> list[PolicyAcknowledgementResponse]:
    """List employee acknowledgements for a policy/SOP (optionally filtered by version)."""
    return await service.list_acknowledgements(session, org_id, policy_id, version_no)
