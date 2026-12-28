"""Compensation, Payroll Runs, and Reimbursements API routes."""

import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, get_identity_client
from permissions import COMPENSATION_MANAGE, COMPENSATION_READ
from services.identity_client import IdentityClient
from services.audit_client import stage as audit_stage
from services.access_scope import (
    own_or_managed_worker,
    refuse_self_decision,
    require_organization_wide,
    self_service_scope,
    worker_ids_in,
    worker_in_scope,
)
from schemas.payroll import (
    PayrollRunCreate,
    PayrollRunResponse,
    PayslipResponse,
    ReimbursementClaimCreate,
    ReimbursementClaimResponse,
    SalaryStructureCreate,
    SalaryStructureResponse,
)
from services.payroll_service import (
    get_reimbursement,
    approve_reimbursement,
    calculate_payroll_run,
    create_salary_structure,
    disburse_payroll_run,
    get_payroll_run,
    get_worker_salary_structure,
    list_payroll_runs,
    list_reimbursements,
    submit_reimbursement,
)

router = APIRouter(tags=["Compensation & Payroll"])


def _audit_run(session, actor, run, event_type: str, action: str) -> None:
    """Payroll runs go in the audit trail once saved (gap plan F3)."""
    audit_stage(
        session, actor.organization_id, category="payroll", event_type=event_type, action=action,
        subject_type="people.payroll_run", subject_id=run.id, subject_label=run.payroll_code,
        actor_id=actor.user_id, actor_name=actor.name,
        changes=[("status", None, run.status), ("total_workers", None, run.total_workers),
                 ("total_net", None, run.total_net)],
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


@router.post("/payroll/runs/{id}/disburse", response_model=PayrollRunResponse)
async def disburse_payroll_run_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
):
    actor.require_permission(COMPENSATION_MANAGE)
    require_organization_wide(actor, COMPENSATION_MANAGE)
    result = await disburse_payroll_run(session, org_id, id, identity=identity)
    _audit_run(session, actor, result, "payroll_run.disbursed", "disburse")
    await session.commit()
    return result
