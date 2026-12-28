"""Attendance, Shifts, and Overtime API routes."""

import uuid
from datetime import date
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, get_identity_client
from services.identity_client import IdentityClient
from services.local_time import organization_zone
from exceptions import PermissionDeniedError
from permissions import ATTENDANCE_MANAGE, ATTENDANCE_READ
from models.attendance import AttendanceRegularization, OvertimeRecord
import services.pending_lists as pending
from services.access_scope import (
    scoped_worker_ids,
    own_or_managed_worker,
    refuse_self_decision,
    worker_ids_in,
    worker_in_scope,
    worker_scope,
)
from schemas.attendance import (
    AttendanceRecordCreate,
    AttendanceRegularizationCreate,
    AttendanceRegularizationResponse,
    ClockInRequest,
    ClockOutRequest,
    DailyAttendanceResponse,
    OvertimeClaimCreate,
    OvertimeResponse,
    WorkShiftCreate,
    WorkShiftResponse,
)
from services.attendance_service import (
    get_overtime,
    get_regularization,
    approve_overtime,
    approve_regularization,
    claim_overtime,
    clock_in,
    clock_out,
    create_attendance_record,
    create_regularization,
    create_shift,
    list_attendance,
    list_shifts,
)

router = APIRouter(tags=["Attendance & Overtime"])


# ---------------------------------------------------------
# Shifts
# ---------------------------------------------------------
@router.post("/shifts", response_model=WorkShiftResponse, status_code=status.HTTP_201_CREATED)
async def create_shift_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: WorkShiftCreate,
):
    actor.require_permission(ATTENDANCE_MANAGE)
    result = await create_shift(session, org_id, data)
    await session.commit()
    return result


@router.get("/shifts", response_model=List[WorkShiftResponse])
async def list_shifts_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    actor.require_permission(ATTENDANCE_READ)
    return await list_shifts(session, org_id)


# ---------------------------------------------------------
# Clock In / Out & Attendance Records
# ---------------------------------------------------------
@router.post("/attendance/clock-in", response_model=DailyAttendanceResponse)
async def clock_in_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: ClockInRequest,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
):
    actor.require_permission(ATTENDANCE_READ)
    worker = await own_or_managed_worker(session, actor, data.worker_id, ATTENDANCE_MANAGE)
    if data.clock_in_time is not None and not worker_scope(actor, ATTENDANCE_MANAGE).covers(worker):
        raise PermissionDeniedError(ATTENDANCE_MANAGE)  # only someone who manages attendance sets a time by hand
    result = await clock_in(session, org_id, data, await organization_zone(identity, org_id))
    await session.commit()
    return result


@router.post("/attendance/clock-out", response_model=DailyAttendanceResponse)
async def clock_out_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: ClockOutRequest,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
):
    actor.require_permission(ATTENDANCE_READ)
    worker = await own_or_managed_worker(session, actor, data.worker_id, ATTENDANCE_MANAGE)
    if data.clock_out_time is not None and not worker_scope(actor, ATTENDANCE_MANAGE).covers(worker):
        raise PermissionDeniedError(ATTENDANCE_MANAGE)  # only someone who manages attendance sets a time by hand
    result = await clock_out(session, org_id, data, await organization_zone(identity, org_id))
    await session.commit()
    return result


@router.post(
    "/attendance/record",
    response_model=DailyAttendanceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_attendance_record_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: AttendanceRecordCreate,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
):
    """Direct attendance entry for historical back-dating and existing employee data import."""
    actor.require_permission(ATTENDANCE_MANAGE)
    await worker_in_scope(session, actor, data.worker_id, ATTENDANCE_MANAGE)
    result = await create_attendance_record(session, org_id, data, await organization_zone(identity, org_id))
    await session.commit()
    return result


@router.get("/attendance", response_model=List[DailyAttendanceResponse])
async def list_attendance_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    worker_id: Optional[uuid.UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
):
    actor.require_permission(ATTENDANCE_READ)
    return await list_attendance(
        session,
        org_id,
        worker_id=worker_id,
        start_date=start_date,
        end_date=end_date,
        status=status,
        worker_ids=worker_ids_in(worker_scope(actor, ATTENDANCE_READ, ATTENDANCE_MANAGE), org_id),
    )


# ---------------------------------------------------------
# Overtime
# ---------------------------------------------------------
@router.post("/overtime/claims", response_model=OvertimeResponse, status_code=status.HTTP_201_CREATED)
async def claim_overtime_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: OvertimeClaimCreate,
):
    actor.require_permission(ATTENDANCE_READ)
    await own_or_managed_worker(session, actor, data.worker_id, ATTENDANCE_MANAGE)
    result = await claim_overtime(session, org_id, data)
    await session.commit()
    return result


@router.get("/overtime/claims", response_model=List[OvertimeResponse])
async def list_overtime_claims_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    status: Optional[str] = Query(None, description="e.g. pending: waiting for a decision"),
    limit: int = Query(200, ge=1, le=pending.MAX_ROWS),
):
    """Overtime claims of everyone the caller may approve them for, with each employee's name, oldest first."""
    actor.require_permission(ATTENDANCE_MANAGE)
    worker_ids = scoped_worker_ids(actor, org_id, ATTENDANCE_MANAGE)
    rows = await pending.rows_with_names(session, OvertimeRecord, org_id, worker_ids, status, limit)
    return [pending.with_name(OvertimeResponse, record, name) for record, name in rows]


@router.patch("/overtime/claims/{id}/approve", response_model=OvertimeResponse)
async def approve_overtime_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    approved: bool = Query(True),
):
    actor.require_permission(ATTENDANCE_MANAGE)
    ot = await get_overtime(session, org_id, id, lock=True)
    refuse_self_decision(actor, await worker_in_scope(session, actor, ot.worker_id, ATTENDANCE_MANAGE), "overtime claim")
    result = await approve_overtime(session, org_id, id, user_id, approved)
    await session.commit()
    return result


# ---------------------------------------------------------
# Attendance Regularization
# ---------------------------------------------------------
@router.post(
    "/attendance/regularizations",
    response_model=AttendanceRegularizationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_regularization_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    data: AttendanceRegularizationCreate,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
):
    actor.require_permission(ATTENDANCE_READ)
    await own_or_managed_worker(session, actor, data.worker_id, ATTENDANCE_MANAGE)
    result = await create_regularization(session, org_id, data, await organization_zone(identity, org_id))
    await session.commit()
    return result


@router.get("/attendance/regularizations", response_model=List[AttendanceRegularizationResponse])
async def list_regularizations_endpoint(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    status: Optional[str] = Query(None, description="e.g. pending: waiting for a decision"),
    limit: int = Query(200, ge=1, le=pending.MAX_ROWS),
):
    """Attendance corrections of everyone the caller may approve them for, with each employee's name, oldest first."""
    actor.require_permission(ATTENDANCE_MANAGE)
    worker_ids = scoped_worker_ids(actor, org_id, ATTENDANCE_MANAGE)
    rows = await pending.rows_with_names(session, AttendanceRegularization, org_id, worker_ids, status, limit)
    return [pending.with_name(AttendanceRegularizationResponse, record, name) for record, name in rows]


@router.patch(
    "/attendance/regularizations/{id}/approve",
    response_model=AttendanceRegularizationResponse,
)
async def approve_regularization_endpoint(
    id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    actor: CurrentActor,
    identity: Annotated[IdentityClient, Depends(get_identity_client)],
    approved: bool = Query(True),
):
    actor.require_permission(ATTENDANCE_MANAGE)
    reg = await get_regularization(session, org_id, id, lock=True)
    refuse_self_decision(actor, await worker_in_scope(session, actor, reg.worker_id, ATTENDANCE_MANAGE), "regularization")
    result = await approve_regularization(
        session, org_id, id, user_id, approved, zone=await organization_zone(identity, org_id)
    )
    await session.commit()
    return result
