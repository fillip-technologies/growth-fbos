import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import select

from dependencies import (
    CurrentActor,
    DatabaseSession,
    get_control_client,
    get_identity_client,
    require_any_permission,
    require_permission,
    worker_in_reach,
)
import permissions
from exceptions import DelegationNotFoundError, ValidationFailedError
from schemas.role_change import (
    DecisionNote,
    DelegationCreate,
    DelegationList,
    DelegationResponse,
    RejectionNote,
    RoleChangeCreate,
    RoleChangeList,
    RoleChangePreview,
    RoleChangeResponse,
    RoleOptionList,
    StandingApprovers,
    StandingApproversList,
    StandingApproversUpdate,
)
import services.role_change_approvals as approvals_flow
import services.role_change_routing as routing
import services.role_changes as role_changes
from models.role_change import RoleChangeDelegation
from services.control_client import ControlClient
from services.identity_client import IdentityClient
from services.local_time import organization_zone
from services.role_change_approvals import RoleChangeApprovals

router = APIRouter(tags=["role-changes"])


def get_role_change_approvals(actor: CurrentActor, control: ControlClient = Depends(get_control_client)) -> RoleChangeApprovals:
    return RoleChangeApprovals(control=control, actor=actor)


Approvals = Annotated[RoleChangeApprovals, Depends(get_role_change_approvals)]

CAN_REQUEST = Depends(require_permission(permissions.EMPLOYEE_MANAGE))
CAN_APPROVE = Depends(require_permission(permissions.ROLE_CHANGE_APPROVE))
CAN_SEE = Depends(require_any_permission(permissions.EMPLOYEE_MANAGE, permissions.ROLE_CHANGE_APPROVE))
CAN_CANCEL = Depends(require_any_permission(permissions.EMPLOYEE_MANAGE, permissions.ROLE_CHANGE_APPROVE))
IN_MANAGE = Depends(worker_in_reach(permissions.EMPLOYEE_MANAGE))
IN_READ = Depends(worker_in_reach(permissions.EMPLOYEE_READ))


async def _one(session, actor, change) -> dict:
    return (await role_changes.to_responses(session, actor, [change]))[0]


@router.post(
    "/workers/{worker_id}/role-changes",
    response_model=RoleChangeResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_REQUEST, IN_MANAGE],
)
async def request_role_change(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    approvals: Approvals,
    worker_id: uuid.UUID,
    payload: RoleChangeCreate,
):
    """
    Ask for a promotion, demotion, transfer, correction, or a change of posts. Others must approve it,
    step by step, through Approvals (503 and nothing saved when Approvals can't be reached).
    """
    change = await role_changes.request_change(session, actor, identity, worker_id, payload, approvals)
    await session.commit()
    return await _one(session, actor, change)


@router.post("/workers/{worker_id}/role-change-previews", response_model=RoleChangePreview, dependencies=[CAN_REQUEST, IN_MANAGE])
async def preview_role_change(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    worker_id: uuid.UUID,
    payload: RoleChangeCreate,
):
    """Check a change and show who would have to approve it and which access roles it adds or removes. Saves nothing."""
    return await role_changes.preview_change(session, actor, identity, worker_id, payload)


@router.get("/role-options", response_model=RoleOptionList, dependencies=[CAN_SEE])
async def list_role_options(
    actor: CurrentActor, identity: Annotated[IdentityClient, Depends(get_identity_client)]
):
    """The Identity roles a post can give, for the role picker of a role change."""
    roles = await identity.list_roles(actor.organization_id)
    return {"data": [{"code": r.code, "name": r.name, "assignable_by_people": r.assignable_by_people} for r in roles]}


@router.get("/workers/{worker_id}/role-changes", response_model=RoleChangeList, dependencies=[Depends(require_permission(permissions.EMPLOYEE_READ)), IN_READ])
async def list_worker_role_changes(session: DatabaseSession, actor: CurrentActor, worker_id: uuid.UUID):
    changes = await role_changes.list_changes(session, actor, worker_id=worker_id)
    return {"data": await role_changes.to_responses(session, actor, changes)}


@router.get("/role-changes", response_model=RoleChangeList, dependencies=[CAN_SEE])
async def list_role_changes(
    session: DatabaseSession,
    actor: CurrentActor,
    status_filter: Optional[str] = Query(None, alias="status", description="Comma-separated, e.g. pending,approved"),
    awaiting_me: bool = Query(
        False, description="Only the changes whose current step waits on the caller (named, delegated to them, or open to approvers)"
    ),
):
    statuses = [s for s in (status_filter or "").split(",") if s]
    if awaiting_me:
        statuses = [role_changes.PENDING]
    changes = await role_changes.list_changes(session, actor, statuses=statuses or None, limit=500 if awaiting_me else 100)
    if awaiting_me:
        changes = await role_changes.awaiting(session, actor, changes)
    return {"data": await role_changes.to_responses(session, actor, changes)}


@router.post("/role-changes/{change_id}/approve", response_model=RoleChangeResponse, dependencies=[CAN_APPROVE])
async def approve_role_change(
    session: DatabaseSession, actor: CurrentActor, approvals: Approvals, change_id: uuid.UUID, payload: DecisionNote
):
    """Approve the step that is waiting. The last approval makes the change effective: now if its date has passed, else on its date."""
    change = await role_changes.approve_change(session, actor, change_id, payload.note, approvals)
    await session.commit()
    event = {role_changes.APPLIED: "applied", role_changes.APPROVED: "approved"}.get(change.status, "step")
    await role_changes.announce(session, change, event, actor.user_id)
    return await _one(session, actor, change)


@router.post("/role-changes/{change_id}/reject", response_model=RoleChangeResponse, dependencies=[CAN_APPROVE])
async def reject_role_change(
    session: DatabaseSession, actor: CurrentActor, approvals: Approvals, change_id: uuid.UUID, payload: RejectionNote
):
    change = await role_changes.reject_change(session, actor, change_id, payload.note, approvals)
    await session.commit()
    await role_changes.announce(session, change, "rejected", actor.user_id)
    return await _one(session, actor, change)


@router.post("/role-changes/{change_id}/cancel", response_model=RoleChangeResponse, dependencies=[CAN_CANCEL])
async def cancel_role_change(session: DatabaseSession, actor: CurrentActor, approvals: Approvals, change_id: uuid.UUID):
    """Withdraw a change that is waiting or approved but not yet applied (and its request in Approvals)."""
    change = await role_changes.cancel_change(session, actor, change_id, approvals)
    await session.commit()
    return await _one(session, actor, change)


# --- Standing approvers and delegation ------------------------------------------------------------

CAN_SET_UP = Depends(require_permission(permissions.ROLE_CHANGE_MANAGE))


@router.get("/role-change-approvers", response_model=StandingApproversList, dependencies=[CAN_SET_UP])
async def list_standing_approvers(session: DatabaseSession, actor: CurrentActor):
    """The company's HR head and finance approvers, who join the approval route of some changes."""
    return {
        "data": [
            {"role_key": key, "user_ids": await routing.standing_approvers(session, actor.organization_id, key)}
            for key in routing.STANDING_ROLES
        ]
    }


@router.put("/role-change-approvers/{role_key}", response_model=StandingApprovers, dependencies=[CAN_SET_UP])
async def set_standing_approvers(session: DatabaseSession, actor: CurrentActor, role_key: str, payload: StandingApproversUpdate):
    """Replace the people who hold this role (`hr_head`, `finance`, `access_admin`). An empty list removes the step from routes."""
    user_ids = await routing.replace_standing_approvers(session, actor.organization_id, role_key, payload.user_ids)
    await session.commit()
    return {"role_key": role_key, "user_ids": user_ids}


# Delegations are Approvals' (gap plan C9): People's dates (inclusive, the organization's days) are
# sent as Approvals' period (its end exclusive). Delegations made in People before this still serve the
# changes requested before this, so they are listed and can be ended here too.

Identity = Annotated[IdentityClient, Depends(get_identity_client)]
Control = Annotated[ControlClient, Depends(get_control_client)]


@router.get("/role-change-delegations", response_model=DelegationList, dependencies=[CAN_APPROVE])
async def list_my_delegations(session: DatabaseSession, actor: CurrentActor, identity: Identity, control: Control):
    """Approvals I have handed to someone else, latest start first."""
    zone = await organization_zone(identity, actor.organization_id)
    delegated = await control.list_delegations(actor.organization_id, actor.user_id, approvals_flow.REQUEST_TYPE)
    rows = [approvals_flow.delegation_response(d, zone) for d in delegated]
    older = (
        await session.execute(
            select(RoleChangeDelegation).where(
                RoleChangeDelegation.organization_id == actor.organization_id, RoleChangeDelegation.from_user_id == actor.user_id
            )
        )
    ).scalars()
    rows += [
        {"id": d.id, "from_user_id": d.from_user_id, "to_user_id": d.to_user_id,
         "valid_from": d.valid_from, "valid_to": d.valid_to, "reason": d.reason}
        for d in older
    ]
    return {"data": sorted(rows, key=lambda row: row["valid_from"], reverse=True)}


@router.post("/role-change-delegations", response_model=DelegationResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_APPROVE])
async def delegate_my_approvals(actor: CurrentActor, identity: Identity, control: Control, payload: DelegationCreate):
    """
    While away, let someone else decide the role-change steps I am named on, from the first day to
    the last (both included). 409 DELEGATION_OVERLAP when I already delegate in that period.
    """
    if payload.to_user_id == actor.user_id:
        raise ValidationFailedError("to_user_id", "You cannot delegate to yourself")
    if payload.valid_to < payload.valid_from:
        raise ValidationFailedError("valid_to", "Cannot be before the start")
    zone = await organization_zone(identity, actor.organization_id)
    valid_from, valid_to = approvals_flow.delegation_window(payload.valid_from, payload.valid_to, zone)
    delegation = await control.create_delegation(
        actor.organization_id, actor.user_id, to_user_id=payload.to_user_id, request_types=[approvals_flow.REQUEST_TYPE],
        valid_from=valid_from, valid_to=valid_to, reason=(payload.reason or "").strip() or None,
    )
    return approvals_flow.delegation_response(delegation, zone)


@router.delete("/role-change-delegations/{delegation_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_APPROVE])
async def end_my_delegation(session: DatabaseSession, actor: CurrentActor, control: Control, delegation_id: uuid.UUID) -> Response:
    """End one of my delegations (404 when it isn't mine)."""
    older = await session.get(RoleChangeDelegation, delegation_id)
    if older is not None:
        if older.organization_id != actor.organization_id or older.from_user_id != actor.user_id:
            raise DelegationNotFoundError()
        await session.delete(older)
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    await control.end_delegation(actor.organization_id, actor.user_id, delegation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
