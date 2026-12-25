"""Leave Plans, Double-entry Balance Ledger, and Leave Request routes."""

import uuid
from datetime import datetime, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, get_control_client, get_identity_client
from exceptions import ValidationFailedError
import services.people_notices as people_notices
from services.control_client import ControlClient
from services.identity_client import IdentityClient
from services.leave_approvals import LeaveApprovals
from services.local_time import local_wall_time, organization_zone
from permissions import LEAVE_APPLY, LEAVE_APPROVE
from schemas.absence import (
    BalanceAdjustmentRequest,
    LeaveBalanceSummary,
    LeaveLedgerEntryResponse,
    LeavePlanCreate,
    LeavePlanResponse,
    LeavePlanUpdate,
    LeaveRequestCreate,
    LeaveRequestResponse,
)
from models.absence import LeavePlan
from models.worker import Worker
from services.access_scope import (
    own_or_managed_worker,
    refuse_self_decision,
    self_service_scope,
    worker_ids_in,
    worker_in_scope,
)
from services.leave_service import (
    approve_leave_request,
    cancel_leave_request,
    get_leave_request,
    require_leave_plan,
    create_leave_plan,
    update_leave_plan,
    get_worker_balances,
    list_leave_plans,
    list_leave_requests,
    post_ledger_transaction,
    submit_leave_request,
)

router = APIRouter(tags=["Leaves & Time Off"])


def get_leave_approvals(actor: CurrentActor, control: ControlClient = Depends(get_control_client)) -> LeaveApprovals:
    return LeaveApprovals(control=control, actor=actor)


Approvals = Depends(get_leave_approvals)


# ---------------------------------------------------------
# Leave Plans
# ---------------------------------------------------------
@router.post("/leave-plans", response_model=LeavePlanResponse, status_code=status.HTTP_201_CREATED)
async def create_leave_plan_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: LeavePlanCreate,
):
    actor.require_permission(LEAVE_APPROVE)
    result = await create_leave_plan(session, org_id, data)
    await session.commit()
    return result


@router.get("/leave-plans", response_model=List[LeavePlanResponse])
async def list_leave_plans_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    actor.require_permission(LEAVE_APPLY)
    return await list_leave_plans(session, org_id)


@router.patch("/leave-plans/{leave_plan_id}", response_model=LeavePlanResponse)
async def update_leave_plan_endpoint(
    leave_plan_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: LeavePlanUpdate,
):
    actor.require_permission(LEAVE_APPROVE)
    result = await update_leave_plan(session, org_id, leave_plan_id, data)
    await session.commit()
    return result


# ---------------------------------------------------------
# Balances & Ledger Adjustments
# ---------------------------------------------------------
@router.get("/leaves/balances/{worker_id}", response_model=List[LeaveBalanceSummary])
async def get_worker_balances_endpoint(
    worker_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
):
    actor.require_permission(LEAVE_APPLY)
    await own_or_managed_worker(session, actor, worker_id, LEAVE_APPROVE)
    today = local_wall_time(datetime.now(timezone.utc), await organization_zone(identity, org_id)).date()
    return await get_worker_balances(session, org_id, worker_id, today=today)


@router.post(
    "/leaves/adjust-balance",
    response_model=LeaveLedgerEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def adjust_balance_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: BalanceAdjustmentRequest,
):
    """
    Enables setting opening balance or historical back-dated adjustments for existing workers.
    """
    actor.require_permission(LEAVE_APPROVE)
    worker = await worker_in_scope(session, actor, data.worker_id, LEAVE_APPROVE)
    refuse_self_decision(actor, worker, "leave balance")
    plan = await require_leave_plan(session, org_id, data.leave_plan_id)
    if plan.is_unlimited:
        raise ValidationFailedError("leave_plan_id", "Cannot adjust balance for an unlimited leave plan")
    result = await post_ledger_transaction(
        session=session,
        organization_id=org_id,
        worker_id=data.worker_id,
        leave_plan_id=data.leave_plan_id,
        transaction_type=data.transaction_type,
        units_days=data.units_days,
        effective_date=data.effective_date,
        description=data.description,
    )
    await session.commit()
    return result


# ---------------------------------------------------------
# Leave Requests
# ---------------------------------------------------------
@router.post(
    "/leaves/requests",
    response_model=LeaveRequestResponse,
    status_code=status.HTTP_201_CREATED,
)
async def submit_leave_request_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: LeaveRequestCreate,
    approvals: LeaveApprovals = Approvals,
):
    """Ask for leave; it waits in control for its approver. 503 APPROVALS_UNAVAILABLE (nothing saved) when control is down."""
    actor.require_permission(LEAVE_APPLY)
    await own_or_managed_worker(session, actor, data.worker_id, LEAVE_APPROVE)  # your own, or someone you approve for
    result = await submit_leave_request(session, org_id, data, approvals)
    await session.commit()
    return result


@router.get("/leaves/requests", response_model=List[LeaveRequestResponse])
async def list_leave_requests_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    worker_id: Optional[uuid.UUID] = Query(None),
    status: Optional[str] = Query(None),
    limit: Optional[int] = Query(None, ge=1, le=500, description="Page size; none: every match"),
    offset: int = Query(0, ge=0),
):
    """
    Leave requests newest first, each with the employee's name. The total matching (all pages) is in
    the `X-Total-Count` header.
    """
    actor.require_permission(LEAVE_APPLY)
    worker_ids = worker_ids_in(self_service_scope(actor, LEAVE_APPROVE), org_id)  # own, plus whom they approve for
    rows, total = await list_leave_requests(
        session, org_id, worker_id=worker_id, status=status, worker_ids=worker_ids, limit=limit, offset=offset
    )
    response.headers["X-Total-Count"] = str(total)
    return [
        LeaveRequestResponse.model_validate(leave).model_copy(update={"worker_name": name}) for leave, name in rows
    ]


@router.patch("/leaves/requests/{id}/approve", response_model=LeaveRequestResponse)
async def approve_leave_request_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    approved: bool = Query(True),
    approvals: LeaveApprovals = Approvals,
):
    """
    Approve or reject. Control decides whether the caller is the approver (the manager, the unit
    head, a leave approver, a delegate): 403 NOT_ALLOWED_TO_DECIDE otherwise. Still `pending` while
    another step of the policy waits.
    """
    actor.require_permission(LEAVE_APPLY)
    leave_req = await get_leave_request(session, org_id, id, lock=True)
    worker = await session.get(Worker, leave_req.worker_id)
    refuse_self_decision(actor, worker, "leave request")
    zone = await organization_zone(identity, org_id)
    result = await approve_leave_request(session, org_id, id, user_id, approved, approvals, zone=zone)
    await session.commit()
    plan = await session.get(LeavePlan, result.leave_plan_id)
    people_notices.leave_decided(actor, result, worker, plan.name if plan else None)
    return result


@router.post("/leaves/requests/{id}/cancel", response_model=LeaveRequestResponse)
async def cancel_leave_request_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    approvals: LeaveApprovals = Approvals,
):
    """Cancel a pending leave request (withdrawing its control request) or an approved one before it starts."""
    actor.require_permission(LEAVE_APPLY)
    leave_req = await get_leave_request(session, org_id, id, lock=True)
    await own_or_managed_worker(session, actor, leave_req.worker_id, LEAVE_APPROVE)
    zone = await organization_zone(identity, org_id)
    result = await cancel_leave_request(session, org_id, id, approvals, zone=zone)
    await session.commit()
    return result
