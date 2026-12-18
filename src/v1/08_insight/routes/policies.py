from datetime import date
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Body, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, OrgId, get_identity_client, require_permission
import permissions
from schemas.common import PageResponse
from schemas.policies import (
    PolicyAcknowledgementResponse,
    PolicyAcknowledgementStatusResponse,
    PolicyCreate,
    PolicyLinkInput,
    PolicyResponse,
    PolicyUpdate,
    PolicyVersionCreate,
)
from services.identity_client import IdentityClient
import services.policies as service

router = APIRouter(prefix="/policies", tags=["policies"])

CAN_READ = Depends(require_permission(permissions.POLICY_READ))
CAN_ACK = Depends(require_permission(permissions.POLICY_ACKNOWLEDGE))
CAN_MANAGE = Depends(require_permission(permissions.POLICY_MANAGE))

IdentityDep = Annotated[IdentityClient, Depends(get_identity_client)]


@router.get("", response_model=PageResponse[PolicyResponse], dependencies=[CAN_READ])
async def list_policies(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityDep,
    kind: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    review_due_before: Optional[date] = Query(None),
    q: Optional[str] = Query(None),
    for_me: bool = Query(False),
    task_type_id: Optional[uuid.UUID] = Query(None),
    workflow_definition_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[PolicyResponse]:
    """List company policies and SOPs with current version and caller acknowledgement status."""
    return await service.list_policies(
        session,
        org_id,
        actor,
        identity,
        kind=kind,
        status_=status_,
        review_due_before=review_due_before,
        q=q,
        for_me=for_me,
        task_type_id=task_type_id,
        workflow_definition_id=workflow_definition_id,
        limit=limit,
        cursor=cursor,
    )


@router.post("", response_model=PolicyResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_policy(
    payload: PolicyCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PolicyResponse:
    """Create a Policy or SOP (optionally publishing version 1 immediately)."""
    policy = await service.create_policy(session, org_id, actor, payload)
    await session.commit()
    return policy


@router.get("/{policy_id}", response_model=PolicyResponse, dependencies=[CAN_READ])
async def get_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PolicyResponse:
    """Get policy or SOP detail including version history (for managers and owners)."""
    return await service.get_policy_response(session, org_id, policy_id, actor)


@router.patch("/{policy_id}", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def update_policy(
    policy_id: uuid.UUID,
    payload: PolicyUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PolicyResponse:
    """Update policy/SOP metadata or edit an unpublished draft version."""
    policy = await service.update_policy(session, org_id, policy_id, actor, payload)
    await session.commit()
    return policy


@router.post(
    "/{policy_id}/versions",
    response_model=PolicyResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_policy_version(
    policy_id: uuid.UUID,
    payload: PolicyVersionCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PolicyResponse:
    """Create a new version (optionally publishing immediately and superseding prior version)."""
    policy = await service.create_version(session, org_id, policy_id, actor, payload)
    await session.commit()
    return policy


@router.post("/{policy_id}/publish", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def publish_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PolicyResponse:
    """Publish the latest draft version and mark prior published versions superseded."""
    policy = await service.publish_policy(session, org_id, policy_id, actor)
    await session.commit()
    return policy


@router.post("/{policy_id}/retire", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def retire_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PolicyResponse:
    """Retire a policy or SOP so no further acknowledgements are requested."""
    policy = await service.retire_policy(session, org_id, policy_id, actor)
    await session.commit()
    return policy


@router.put("/{policy_id}/links", response_model=PolicyResponse, dependencies=[CAN_MANAGE])
async def replace_policy_links(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    payload: list[PolicyLinkInput] = Body(..., max_length=20),
) -> PolicyResponse:
    """Replace the task types and workflow definitions governed by this policy or SOP."""
    policy = await service.replace_links(session, org_id, policy_id, actor, payload)
    await session.commit()
    return policy


@router.post("/{policy_id}/acknowledge", response_model=PolicyAcknowledgementResponse, dependencies=[CAN_ACK])
async def acknowledge_policy(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityDep,
) -> PolicyAcknowledgementResponse:
    """Record current user's acknowledgement of the active policy/SOP version idempotently."""
    ack = await service.acknowledge_policy(session, org_id, policy_id, actor, identity)
    await session.commit()
    return ack


@router.get("/{policy_id}/acknowledgements", response_model=list[PolicyAcknowledgementResponse], dependencies=[CAN_READ])
async def list_policy_acknowledgements(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    version_no: Optional[int] = Query(None),
) -> list[PolicyAcknowledgementResponse]:
    """List employee acknowledgements for a policy/SOP (managers and owners only)."""
    return await service.list_acknowledgements(session, org_id, policy_id, actor, version_no)


@router.get(
    "/{policy_id}/acknowledgement-status",
    response_model=PolicyAcknowledgementStatusResponse,
    dependencies=[CAN_READ],
)
async def get_policy_acknowledgement_status(
    policy_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityDep,
) -> PolicyAcknowledgementStatusResponse:
    """Return who has acknowledged and who is still pending for the live version."""
    return await service.get_acknowledgement_status(session, org_id, policy_id, actor, identity)
