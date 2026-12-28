"""Compensation, Payroll Runs, and Reimbursements API routes."""

from datetime import date
import uuid
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, get_identity_client, require_permission
from permissions import COMPENSATION_MANAGE, COMPENSATION_READ
from services.identity_client import IdentityClient
from services.audit_client import stage as audit_stage
from services.access_scope import (
    load_worker,
    own_or_managed_worker,
    refuse_self_decision,
    require_organization_wide,
    self_service_scope,
    worker_ids_in,
    worker_in_scope,
)
from schemas.payroll import (
    DayDecisionUpdate,
    LatePermissionCreate,
    LatePermissionResponse,
    PayrollPolicyResponse,
    PayrollPolicyUpdate,
    PayrollRunCreate,
    PayrollRunResponse,
    PayrollRunReviewResponse,
    PayrollWorkerDetailResponse,
    PayslipAdjustmentCreate,
    PayslipResponse,
    ReimbursementClaimCreate,
    ReimbursementClaimResponse,
    SalaryStructureCreate,
    SalaryStructureResponse,
)
from services.payroll_service import (
    UNSET,
    add_adjustment,
    approve_payroll_run,
    approve_reimbursement,
    calculate_payroll_run,
    create_late_permission,
    create_salary_structure,
    delete_late_permission,
    disburse_payroll_run,
    get_adjustment_in_run,
    get_day_decision,
    get_payroll_policy,
    get_payroll_run,
    get_payroll_run_review,
    get_payroll_worker_detail,
    get_reimbursement,
    get_run_for_update,
    get_worker_payslip_in_run,
    get_worker_salary_structure,
    list_late_permissions,
    list_payroll_runs,
    list_reimbursements,
    policy_snapshot,
    policy_to_response,
    recalculate_payroll_run,
    remove_adjustment,
    reopen_payroll_run,
    set_day_decision,
    submit_reimbursement,
    upsert_payroll_policy,
)

router = APIRouter(tags=["Compensation & Payroll"])

CAN_READ_PAY = Depends(require_permission(COMPENSATION_READ))
CAN_MANAGE_PAY = Depends(require_permission(COMPENSATION_MANAGE))


def _run_snapshot(run) -> dict[str, Any]:
    return {
        "status": run.status,
        "total_workers": run.total_workers,
        "total_gross": run.total_gross,
        "total_net": run.total_net,
    }


def _audit_run(
    session,
    actor,
    run,
    event_type: str,
    action: str,
    *,
    before: Optional[dict[str, Any]] = None,
) -> None:
    """Payroll runs go in the audit trail once saved (gap plan F3)."""
    old = before or {}
    audit_stage(
        session,
        actor.organization_id,
        category="payroll",
        event_type=event_type,
        action=action,
        subject_type="people.payroll_run",
        subject_id=run.id,
        subject_label=run.payroll_code,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("status", old.get("status"), run.status),
            ("total_workers", old.get("total_workers"), run.total_workers),
            ("total_gross", old.get("total_gross"), run.total_gross),
            ("total_net", old.get("total_net"), run.total_net),
        ],
    )


# ---------------------------------------------------------
# Salary Structures
# ---------------------------------------------------------
@router.post(
    "/salary-structures",
    response_model=SalaryStructureResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_salary_structure_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: SalaryStructureCreate,
):
    """
    Creates or updates salary breakdown.
    Supports historical back-dated effective dates for existing workforce import.
    """
    actor.require_permission(COMPENSATION_MANAGE)
    refuse_self_decision(actor, await worker_in_scope(session, actor, data.worker_id, COMPENSATION_MANAGE), "salary")
    result = await create_salary_structure(session, org_id, data)
    await session.commit()
    return result


@router.get("/salary-structures/{worker_id}", response_model=Optional[SalaryStructureResponse])
async def get_salary_structure_endpoint(
    worker_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    actor.require_permission(COMPENSATION_READ)
    await worker_in_scope(session, actor, worker_id, COMPENSATION_READ, COMPENSATION_MANAGE)
    return await get_worker_salary_structure(session, org_id, worker_id)


# ---------------------------------------------------------
# Reimbursements
# ---------------------------------------------------------
@router.post(
    "/reimbursements",
    response_model=ReimbursementClaimResponse,
    status_code=status.HTTP_201_CREATED,
)
async def submit_reimbursement_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: ReimbursementClaimCreate,
):
    # No pay permission: anyone files their own claim; filing for someone else needs COMPENSATION_MANAGE over them.
    await own_or_managed_worker(session, actor, data.worker_id, COMPENSATION_MANAGE)
    result = await submit_reimbursement(session, org_id, data)
    await session.commit()
    return result


@router.get("/reimbursements", response_model=List[ReimbursementClaimResponse])
async def list_reimbursements_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    worker_id: Optional[uuid.UUID] = Query(None),
    status: Optional[str] = Query(None),
):
    # No pay permission: everyone sees their own claims, plus those of whom they manage pay for.
    worker_ids = worker_ids_in(self_service_scope(actor, COMPENSATION_MANAGE), org_id)
    return await list_reimbursements(session, org_id, worker_id=worker_id, status=status, worker_ids=worker_ids)


@router.patch("/reimbursements/{id}/approve", response_model=ReimbursementClaimResponse)
async def approve_reimbursement_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    approved: bool = Query(True),
):
    actor.require_permission(COMPENSATION_MANAGE)
    claim = await get_reimbursement(session, org_id, id, lock=True)
    refuse_self_decision(actor, await worker_in_scope(session, actor, claim.worker_id, COMPENSATION_MANAGE), "reimbursement")
    result = await approve_reimbursement(session, org_id, id, user_id, approved)
    await session.commit()
    return result


# ---------------------------------------------------------
# Payroll Runs
# ---------------------------------------------------------
@router.post(
    "/payroll/runs",
    response_model=PayrollRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def calculate_payroll_run_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    data: PayrollRunCreate,
    identity: IdentityClient = Depends(get_identity_client),
):
    actor.require_permission(COMPENSATION_MANAGE)
    require_organization_wide(actor, COMPENSATION_MANAGE)  # a run pays everyone
    result = await calculate_payroll_run(session, org_id, user_id, data, identity=identity)
    _audit_run(session, actor, result, "payroll_run.calculated", "calculate")
    await session.commit()
    return result


@router.get("/payroll/runs", response_model=List[PayrollRunResponse])
async def list_payroll_runs_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    actor.require_permission(COMPENSATION_READ)
    require_organization_wide(actor, COMPENSATION_READ)  # totals cover everyone
    return await list_payroll_runs(session, org_id)


@router.get("/payroll/runs/{id}", response_model=PayrollRunResponse)
async def get_payroll_run_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    actor.require_permission(COMPENSATION_READ)
    require_organization_wide(actor, COMPENSATION_READ)  # every payslip of the run
    return await get_payroll_run(session, org_id, id)


@router.post("/payroll/runs/{id}/disburse", response_model=PayrollRunResponse, dependencies=[CAN_MANAGE_PAY])
async def disburse_payroll_run_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    run = await get_run_for_update(session, org_id, id)
    before = _run_snapshot(run)
    result = await disburse_payroll_run(session, org_id, id, identity=identity, run=run)
    _audit_run(session, actor, result, "payroll_run.disbursed", "disburse", before=before)
    await session.commit()
    return result


@router.get("/payroll/runs/{id}/review", response_model=PayrollRunReviewResponse, dependencies=[CAN_READ_PAY])
async def get_payroll_run_review_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_READ)
    return await get_payroll_run_review(session, org_id, id)


@router.get(
    "/payroll/runs/{id}/workers/{worker_id}",
    response_model=PayrollWorkerDetailResponse,
    dependencies=[CAN_READ_PAY],
)
async def get_payroll_worker_detail_endpoint(
    id: uuid.UUID,
    worker_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_READ)
    return await get_payroll_worker_detail(session, org_id, id, worker_id)


@router.put(
    "/payroll/runs/{id}/workers/{worker_id}/days/{work_date}",
    response_model=PayrollWorkerDetailResponse,
    dependencies=[CAN_MANAGE_PAY],
)
async def set_day_decision_endpoint(
    id: uuid.UUID,
    worker_id: uuid.UUID,
    work_date: date,
    data: DayDecisionUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    # Lock the run row FIRST so MariaDB's transaction snapshot starts after acquiring the lock.
    run = await get_run_for_update(session, org_id, id)
    worker = await load_worker(session, org_id, worker_id)
    refuse_self_decision(actor, worker, "day decision")

    prev_decision = await get_day_decision(session, org_id, worker_id, work_date)
    prev_slip = await get_worker_payslip_in_run(session, org_id, run.id, worker_id)
    old_late = prev_decision.late_decision if prev_decision else None
    old_leave = prev_decision.leave_paid if prev_decision else None
    old_reason = prev_decision.reason if prev_decision else None
    old_net = prev_slip.net_payable if prev_slip else None

    late_decision = data.late_decision if "late_decision" in data.model_fields_set else UNSET
    leave_paid = data.leave_paid if "leave_paid" in data.model_fields_set else UNSET

    updated_slip = await set_day_decision(
        session,
        org_id,
        run.id,
        worker_id,
        work_date,
        user_id,
        late_decision=late_decision,
        leave_paid=leave_paid,
        reason=data.reason,
        identity=identity,
        run=run,
    )
    new_decision = await get_day_decision(session, org_id, worker_id, work_date)
    audit_stage(
        session,
        org_id,
        category="payroll",
        event_type="payroll_day_decision.updated",
        action="update",
        subject_type="people.payroll_day_decision",
        subject_id=run.id,
        subject_label=f"{run.payroll_code} {work_date.isoformat()}",
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("worker_id", None, str(worker_id)),
            ("work_date", None, work_date.isoformat()),
            ("late_decision", old_late, new_decision.late_decision if new_decision else None),
            ("leave_paid", old_leave, new_decision.leave_paid if new_decision else None),
            ("reason", old_reason, new_decision.reason if new_decision else None),
            ("net_payable", old_net, updated_slip.net_payable if updated_slip else None),
        ],
    )
    detail = await get_payroll_worker_detail(session, org_id, run.id, worker_id)
    await session.commit()
    return detail


@router.post(
    "/payroll/runs/{id}/workers/{worker_id}/adjustments",
    response_model=PayrollWorkerDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_PAY],
)
async def add_adjustment_endpoint(
    id: uuid.UUID,
    worker_id: uuid.UUID,
    data: PayslipAdjustmentCreate,
    response: Response,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    run = await get_run_for_update(session, org_id, id)
    worker = await load_worker(session, org_id, worker_id)
    refuse_self_decision(actor, worker, "adjustment")

    prev_slip = await get_worker_payslip_in_run(session, org_id, run.id, worker_id)
    old_net = prev_slip.net_payable if prev_slip else None

    adjustment = await add_adjustment(
        session,
        org_id,
        run.id,
        worker_id,
        user_id,
        kind=data.kind,
        label=data.label,
        amount=data.amount,
        reason=data.reason,
        identity=identity,
        run=run,
    )
    new_slip = await get_worker_payslip_in_run(session, org_id, run.id, worker_id)
    audit_stage(
        session,
        org_id,
        category="payroll",
        event_type="payroll_adjustment.created",
        action="create",
        subject_type="people.payslip_adjustment",
        subject_id=adjustment.id,
        subject_label=adjustment.label,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("worker_id", None, str(worker_id)),
            ("kind", None, adjustment.kind),
            ("label", None, adjustment.label),
            ("amount", None, adjustment.amount),
            ("reason", None, adjustment.reason),
            ("net_payable", old_net, new_slip.net_payable if new_slip else None),
        ],
    )
    detail = await get_payroll_worker_detail(session, org_id, run.id, worker_id)
    await session.commit()
    response.headers["Location"] = f"/api/people/v1/payroll/runs/{run.id}/workers/{worker_id}"
    return detail


@router.delete(
    "/payroll/runs/{id}/workers/{worker_id}/adjustments/{adjustment_id}",
    response_model=PayrollWorkerDetailResponse,
    dependencies=[CAN_MANAGE_PAY],
)
async def remove_adjustment_endpoint(
    id: uuid.UUID,
    worker_id: uuid.UUID,
    adjustment_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    run = await get_run_for_update(session, org_id, id)
    worker = await load_worker(session, org_id, worker_id)
    refuse_self_decision(actor, worker, "adjustment")

    prev_adj = await get_adjustment_in_run(session, org_id, run.id, worker_id, adjustment_id)
    prev_slip = await get_worker_payslip_in_run(session, org_id, run.id, worker_id)
    old_adj = (
        {
            "id": prev_adj.id,
            "kind": prev_adj.kind,
            "label": prev_adj.label,
            "amount": prev_adj.amount,
            "reason": prev_adj.reason,
        }
        if prev_adj is not None
        else None
    )
    old_net = prev_slip.net_payable if prev_slip else None

    new_slip = await remove_adjustment(
        session,
        org_id,
        run.id,
        worker_id,
        adjustment_id,
        identity=identity,
        run=run,
    )
    if old_adj is not None:
        audit_stage(
            session,
            org_id,
            category="payroll",
            event_type="payroll_adjustment.deleted",
            action="delete",
            subject_type="people.payslip_adjustment",
            subject_id=old_adj["id"],
            subject_label=old_adj["label"],
            actor_id=actor.user_id,
            actor_name=actor.name,
            changes=[
                ("worker_id", str(worker_id), None),
                ("kind", old_adj["kind"], None),
                ("label", old_adj["label"], None),
                ("amount", old_adj["amount"], None),
                ("reason", old_adj["reason"], None),
                ("net_payable", old_net, new_slip.net_payable if new_slip else None),
            ],
        )
    detail = await get_payroll_worker_detail(session, org_id, run.id, worker_id)
    await session.commit()
    return detail


@router.post("/payroll/runs/{id}/recalculate", response_model=PayrollRunResponse, dependencies=[CAN_MANAGE_PAY])
async def recalculate_payroll_run_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    run = await get_run_for_update(session, org_id, id)
    before = _run_snapshot(run)
    result = await recalculate_payroll_run(session, org_id, id, identity=identity, run=run)
    _audit_run(session, actor, result, "payroll_run.recalculated", "recalculate", before=before)
    await session.commit()
    return result


@router.post("/payroll/runs/{id}/approve", response_model=PayrollRunResponse, dependencies=[CAN_MANAGE_PAY])
async def approve_payroll_run_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    run = await get_run_for_update(session, org_id, id)
    before = _run_snapshot(run)
    result = await approve_payroll_run(session, org_id, id, user_id, run=run)
    _audit_run(session, actor, result, "payroll_run.approved", "approve", before=before)
    await session.commit()
    return result


@router.post("/payroll/runs/{id}/reopen", response_model=PayrollRunResponse, dependencies=[CAN_MANAGE_PAY])
async def reopen_payroll_run_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    run = await get_run_for_update(session, org_id, id)
    before = _run_snapshot(run)
    result = await reopen_payroll_run(session, org_id, id, run=run)
    _audit_run(session, actor, result, "payroll_run.reopened", "reopen", before=before)
    await session.commit()
    return result


# ---------------------------------------------------------
# Payroll Policy
# ---------------------------------------------------------
@router.get("/payroll/policy", response_model=PayrollPolicyResponse, dependencies=[CAN_READ_PAY])
async def get_payroll_policy_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_READ)
    return await get_payroll_policy(session, org_id)


@router.put("/payroll/policy", response_model=PayrollPolicyResponse, dependencies=[CAN_MANAGE_PAY])
async def upsert_payroll_policy_endpoint(
    data: PayrollPolicyUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    row, before = await upsert_payroll_policy(session, org_id, user_id, data)
    after = policy_snapshot(row) or {}
    old = before or {}
    audit_stage(
        session,
        org_id,
        category="payroll",
        event_type="payroll_policy.updated",
        action="update" if before is not None else "create",
        subject_type="people.payroll_policy",
        subject_id=row.id,
        subject_label="payroll_policy",
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[(field, old.get(field), after.get(field)) for field in after],
    )
    response = policy_to_response(org_id, row)
    await session.commit()
    return response


# ---------------------------------------------------------
# Late Permissions
# ---------------------------------------------------------
@router.get("/payroll/late-permissions", response_model=List[LatePermissionResponse], dependencies=[CAN_READ_PAY])
async def list_late_permissions_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    date_from: Optional[date] = Query(None, alias="from"),
    date_to: Optional[date] = Query(None, alias="to"),
):
    require_organization_wide(actor, COMPENSATION_READ)
    return await list_late_permissions(session, org_id, date_from=date_from, date_to=date_to)


@router.post(
    "/payroll/late-permissions",
    response_model=LatePermissionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_PAY],
)
async def create_late_permission_endpoint(
    data: LatePermissionCreate,
    response: Response,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    if data.worker_id is not None:
        refuse_self_decision(actor, await load_worker(session, org_id, data.worker_id), "late permission")
    perm = await create_late_permission(session, org_id, user_id, data)
    audit_stage(
        session,
        org_id,
        category="payroll",
        event_type="late_permission.created",
        action="create",
        subject_type="people.late_permission",
        subject_id=perm.id,
        subject_label=perm.scope,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("scope", None, perm.scope),
            ("unit_id", None, perm.unit_id),
            ("worker_id", None, perm.worker_id),
            ("start_date", None, perm.start_date.isoformat()),
            ("end_date", None, perm.end_date.isoformat()),
            ("reason", None, perm.reason),
        ],
    )
    await session.commit()
    response.headers["Location"] = f"/api/people/v1/payroll/late-permissions/{perm.id}"
    return perm


@router.delete(
    "/payroll/late-permissions/{permission_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_MANAGE_PAY],
)
async def delete_late_permission_endpoint(
    permission_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    require_organization_wide(actor, COMPENSATION_MANAGE)
    before = await delete_late_permission(session, org_id, permission_id)
    audit_stage(
        session,
        org_id,
        category="payroll",
        event_type="late_permission.deleted",
        action="delete",
        subject_type="people.late_permission",
        subject_id=before["id"],
        subject_label=before["scope"],
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("scope", before["scope"], None),
            ("unit_id", before["unit_id"], None),
            ("worker_id", before["worker_id"], None),
            ("start_date", before["start_date"], None),
            ("end_date", before["end_date"], None),
            ("reason", before["reason"], None),
        ],
    )
    await session.commit()
    return None
