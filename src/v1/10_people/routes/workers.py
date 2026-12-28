import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, status

from dependencies import (
    CurrentActor,
    DatabaseSession,
    OrgId,
    get_documents_client,
    get_identity_client,
    require_any_permission,
    require_permission,
)
import permissions
from schemas.common import PageResponse
from schemas.worker import (
    ImportableUsersResponse,
    TimelineEventCreate,
    TimelineEventResponse,
    WorkerCreate,
    WorkerDetailResponse,
    WorkerImportRequest,
    WorkerImportResult,
    WorkerResponse,
    WorkerUpdate,
)
from services.identity_client import IdentityClient
from services.role_change_worker import trigger_identity_sync
import services.worker_service as service
import services.bank_accounts as banks
import services.payroll_service as payroll
import services.worker_documents as worker_docs
from exceptions import WorkerNotFoundError
from schemas.payroll import EmployeePayslipResponse, SalaryStructureResponse
from schemas.worker_documents import BankAccountResponse, OnboardingResponse, PhotoLinkResponse
from services.documents_client import DocumentsClient
from sqlalchemy import select
from models.worker import Worker
from services.access_scope import NOBODY, worker_in_scope, worker_scope
import services.summary_service as summaries
from schemas.summary import WorkforceSummary
from exceptions import PermissionDeniedError

router = APIRouter(prefix="/workers", tags=["workers"])

# Screens that pick a worker (attendance, leaves, payroll, offboarding) may list the directory.
WORKER_PICKER_PERMISSIONS = (
    permissions.EMPLOYEE_READ,
    permissions.ATTENDANCE_READ,
    permissions.LEAVE_APPROVE,
    permissions.COMPENSATION_READ,
    permissions.SEPARATION_MANAGE,
    permissions.RECRUITMENT_MANAGE,  # recruiters pick interviewers
)

# Personal details only those who may read employee files see; a picker shows name, code and placement.
PERSONAL_FIELDS = (
    "personal_email", "phone", "date_of_birth", "gender", "blood_group", "residential_address",
    "emergency_contact_name", "emergency_contact_relation", "emergency_contact_phone",
)


def _for_picker(row: dict) -> dict:
    return {**row, **{field: None for field in PERSONAL_FIELDS}}


@router.get(
    "",
    response_model=PageResponse[WorkerResponse],
    dependencies=[Depends(require_any_permission(*WORKER_PICKER_PERMISSIONS))],
)
async def list_workers(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    unit_id: Optional[uuid.UUID] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    user_id: Optional[list[uuid.UUID]] = Query(None, description="Only the employee records linked to these logins (repeat it)"),
    has_login: Optional[bool] = Query(None, description="true: only employees with a login; false: only those without one"),
    needs_completion: Optional[bool] = Query(None, description="true: only employees needing HR details checked or completed"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
):
    """
    List employee directory with keyset pagination, unit filtering, and full-text search.
    """
    rows, page = await service.list_workers(
        session, org_id, unit_id=unit_id, status=status, search=search, limit=limit, cursor=cursor, user_ids=user_id,
        has_login=has_login, needs_completion=needs_completion, identity=identity,
        scope=worker_scope(actor, *WORKER_PICKER_PERMISSIONS).condition(),
    )
    await session.commit()  # a designation that followed a changed role in Identity
    if not actor.has(permissions.EMPLOYEE_READ):
        rows = [_for_picker(row) for row in rows]
    return PageResponse(data=rows, page=page)


@router.get(
    "/importable-users",
    response_model=ImportableUsersResponse,
    dependencies=[Depends(require_permission(permissions.EMPLOYEE_MANAGE))],
)
async def list_importable_users(
    session: DatabaseSession,
    org_id: OrgId,
    identity: IdentityClient = Depends(get_identity_client),
    search: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
):
    """
    Active employee users of the organization (from Identity) who have no employee record yet.
    """
    rows, page = await service.list_importable_users(session, identity, org_id, search, limit, cursor)
    return ImportableUsersResponse(data=rows, page=page)


@router.post(
    "/import-from-users",
    response_model=WorkerImportResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(permissions.EMPLOYEE_MANAGE))],
)
async def import_workers_from_users(
    session: DatabaseSession,
    org_id: OrgId,
    payload: WorkerImportRequest,
    identity: IdentityClient = Depends(get_identity_client),
):
    """
    Create employee records for existing users. Each user is verified with Identity again;
    users that cannot be imported come back in `skipped` with a reason.
    """
    created, skipped = await service.import_workers_from_users(session, identity, org_id, payload.users)
    await session.commit()
    if created:
        trigger_identity_sync()
    statuses = await service._sync_statuses(session, created)
    return WorkerImportResult(
        created=[service._worker_to_response(worker, statuses.get(worker.id)) for worker in created],
        skipped=skipped,
    )


@router.post("", response_model=WorkerResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_permission(permissions.EMPLOYEE_MANAGE))])
async def create_worker(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    payload: WorkerCreate,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
):
    """
    Directly create an employee record (supports current active workers and historical back-dated joinings).
    """
    scope = worker_scope(actor, permissions.EMPLOYEE_MANAGE)
    if not scope.everyone and payload.unit_id not in scope.unit_ids:
        raise PermissionDeniedError(permissions.EMPLOYEE_MANAGE)  # only into a unit they manage
    worker = await service.create_worker(session, org_id, payload, identity=identity)
    await session.commit()
    if worker.user_id is not None:
        trigger_identity_sync()
    statuses = await service._sync_statuses(session, [worker])
    return service._worker_to_response(worker, statuses.get(worker.id))


# --- "My record": the signed-in user's own employee file, view only. -------------------------
# Declared before "/{worker_id}" so "me" is not parsed as an id. No employee permission is
# needed: the record is found by the caller's own user id, so nobody can reach anyone else's.


async def _own_worker_id(session, actor) -> uuid.UUID:
    worker_id = (
        await session.execute(
            select(Worker.id).where(Worker.organization_id == actor.organization_id, Worker.user_id == actor.user_id)
        )
    ).scalar_one_or_none()
    if worker_id is None:
        raise WorkerNotFoundError()
    return worker_id


@router.get("/me", response_model=WorkerDetailResponse)
async def get_my_worker(session: DatabaseSession, actor: CurrentActor):
    """The caller's own employee profile (404 when they have no employee record)."""
    return await service.get_worker_detail(session, actor.organization_id, await _own_worker_id(session, actor))


@router.get("/me/onboarding", response_model=OnboardingResponse)
async def get_my_onboarding(session: DatabaseSession, actor: CurrentActor):
    """The caller's own document checklist; ID numbers stay masked unless they hold the usual rights."""
    return await worker_docs.get_onboarding(session, actor, await _own_worker_id(session, actor))


@router.get("/me/photo", response_model=PhotoLinkResponse)
async def get_my_photo(
    session: DatabaseSession,
    actor: CurrentActor,
    documents: Annotated[DocumentsClient, Depends(get_documents_client)],
):
    """
    A 60-second link to the caller's own Photograph from their employee file, for their ID card.
    404 PHOTO_NOT_FOUND when there is none (or it was rejected); no permission needed.
    """
    return await worker_docs.own_photo_link(session, actor, await _own_worker_id(session, actor), documents)


@router.get("/me/bank-accounts", response_model=list[BankAccountResponse])
async def list_my_bank_accounts(session: DatabaseSession, actor: CurrentActor):
    """The caller's own bank accounts, account numbers masked."""
    accounts = await banks.list_accounts(session, actor.organization_id, await _own_worker_id(session, actor))
    return [banks.to_response(a) for a in accounts]


@router.get("/me/payslips", response_model=list[EmployeePayslipResponse])
async def list_my_payslips(session: DatabaseSession, actor: CurrentActor):
    """The caller's own payslips from paid-out payroll runs, newest first. No pay permission needed."""
    return await payroll.list_own_payslips(session, actor.organization_id, await _own_worker_id(session, actor))


@router.get("/me/salary-structure", response_model=Optional[SalaryStructureResponse])
async def get_my_salary_structure(session: DatabaseSession, actor: CurrentActor):
    """The caller's own current salary structure (null when none is set). No pay permission needed."""
    return await payroll.get_worker_salary_structure(session, actor.organization_id, await _own_worker_id(session, actor))


@router.get("/summary", response_model=WorkforceSummary, dependencies=[Depends(require_permission(permissions.EMPLOYEE_READ))])
async def get_workforce_summary(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    months: int = Query(6, ge=1, le=24, description="How many calendar months the joined / left series covers"),
):
    """
    The workforce in numbers over the employees the caller may see: headcount by status, department and
    employment type, joiners and leavers per month, and, for those who may see them, today's attendance
    and leave.
    """
    attendance = worker_scope(actor, permissions.ATTENDANCE_READ, permissions.ATTENDANCE_MANAGE)
    leave = worker_scope(actor, permissions.LEAVE_APPROVE)
    return await summaries.workforce(
        session,
        org_id,
        employees=worker_scope(actor, permissions.EMPLOYEE_READ, permissions.EMPLOYEE_MANAGE),
        attendance=attendance if attendance != NOBODY else None,
        leave=leave if leave != NOBODY else None,
        months=months,
    )


@router.get("/{worker_id}", response_model=WorkerDetailResponse, dependencies=[Depends(require_permission(permissions.EMPLOYEE_READ))])
async def get_worker_detail(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    worker_id: uuid.UUID,
):
    """
    Retrieve full 360° employee profile with reporting line, direct reports count, and career timeline.
    """
    await worker_in_scope(session, actor, worker_id, permissions.EMPLOYEE_READ)
    detail = await service.get_worker_detail(session, org_id, worker_id, identity=identity)
    await session.commit()  # a designation that followed a changed role in Identity
    return detail


@router.patch("/{worker_id}", response_model=WorkerResponse, dependencies=[Depends(require_permission(permissions.EMPLOYEE_MANAGE))])
async def update_worker(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    worker_id: uuid.UUID,
    payload: WorkerUpdate,
):
    """
    Update worker profile details. Automatically records a timeline milestone if designation changes.
    """
    await worker_in_scope(session, actor, worker_id, permissions.EMPLOYEE_MANAGE)
    if "unit_id" in payload.model_fields_set:
        scope = worker_scope(actor, permissions.EMPLOYEE_MANAGE)
        if not scope.everyone and (payload.unit_id is None or payload.unit_id not in scope.unit_ids):
            raise PermissionDeniedError(permissions.EMPLOYEE_MANAGE)  # cannot move someone out of their reach
    worker = await service.update_worker(session, org_id, worker_id, payload)
    await session.commit()
    if worker.user_id is not None:
        trigger_identity_sync()
    statuses = await service._sync_statuses(session, [worker])
    return service._worker_to_response(worker, statuses.get(worker.id))


@router.post("/{worker_id}/timeline", response_model=TimelineEventResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_permission(permissions.EMPLOYEE_MANAGE))])
async def add_timeline_event(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    worker_id: uuid.UUID,
    payload: TimelineEventCreate,
):
    """
    Record a career timeline event (promotions, department transfers, salary increments, past milestones).
    Supports past back-dates and future effective dates.
    """
    await worker_in_scope(session, actor, worker_id, permissions.EMPLOYEE_MANAGE)
    event = await service.add_timeline_event(session, org_id, worker_id, payload)
    await session.commit()
    return event
