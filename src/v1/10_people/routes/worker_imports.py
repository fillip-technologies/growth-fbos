from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Request, status

from dependencies import CurrentActor, DatabaseSession, get_identity_client, require_any_permission, require_permission
from exceptions import PermissionDeniedError, ValidationFailedError
from permissions import ATTENDANCE_MANAGE, WORKER_IMPORT
from schemas.attendance_import import (
    AttendanceImportCheckRequest,
    AttendanceImportCheckResponse,
    AttendanceImportDefaultsResponse,
)
from schemas.worker_import import (
    WorkerImportCheckResponse,
    WorkerImportCreate,
    WorkerImportFormat,
    WorkerImportKind,
    WorkerImportResponse,
    WorkerImportRowsBatch,
    WorkerImportRowsPage,
    WorkerImportRun,
)
from services import attendance_import, worker_import
from services.attendance_import import AttendanceImportTooLargeError, MAX_ATTENDANCE_BODY_BYTES
from services.identity_client import Actor, IdentityClient
from services.worker_import import WorkerImportFailedError

router = APIRouter(
    prefix="/worker-imports",
    tags=["workers"],
    dependencies=[Depends(require_any_permission(WORKER_IMPORT, ATTENDANCE_MANAGE))],
)

_WORKER_KINDS = {"people", "leave_balances", "salary_structures", "bank_details"}


def _require_kind_permission(actor: Actor, kind: str) -> None:
    needed = ATTENDANCE_MANAGE if kind == "attendance" else WORKER_IMPORT
    if not actor.has(needed):
        raise PermissionDeniedError(needed)


async def _enforce_max_attendance_body(request: Request) -> None:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_ATTENDANCE_BODY_BYTES:
                raise AttendanceImportTooLargeError()
        except ValueError:
            pass
    raw = await request.body()
    if len(raw) > MAX_ATTENDANCE_BODY_BYTES:
        raise AttendanceImportTooLargeError()


def _started_by_name(actor: CurrentActor, started_by: uuid.UUID) -> Optional[str]:
    return actor.name if started_by == actor.user_id else None


@router.get("/format", response_model=WorkerImportFormat)
async def get_worker_import_format(
    actor: CurrentActor,
    kind: WorkerImportKind = Query("people"),
) -> WorkerImportFormat:
    _require_kind_permission(actor, kind)
    return worker_import.format_for(kind)


@router.get("", response_model=list[WorkerImportResponse])
async def list_worker_imports(
    session: DatabaseSession,
    actor: CurrentActor,
    kind: Optional[WorkerImportKind] = Query(None),
    limit: int = Query(20, ge=1, le=100),
) -> list[WorkerImportResponse]:
    allowed_kinds: Optional[set[str]] = None
    if kind is not None:
        _require_kind_permission(actor, kind)
    else:
        allowed_kinds = set()
        if actor.has(WORKER_IMPORT):
            allowed_kinds |= _WORKER_KINDS
        if actor.has(ATTENDANCE_MANAGE):
            allowed_kinds.add("attendance")
    jobs = await worker_import.list_imports(session, actor.organization_id, kind, limit, allowed_kinds)
    return [await worker_import.to_response(session, job, _started_by_name(actor, job.started_by)) for job in jobs]


@router.get(
    "/attendance/defaults",
    response_model=AttendanceImportDefaultsResponse,
    dependencies=[Depends(require_permission(ATTENDANCE_MANAGE))],
)
async def get_attendance_import_defaults(
    actor: CurrentActor,
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, ge=2000, le=2100),
    identity: IdentityClient = Depends(get_identity_client),
) -> AttendanceImportDefaultsResponse:
    return await attendance_import.get_month_defaults(identity, actor.organization_id, month, year)


@router.post(
    "/attendance/check",
    response_model=AttendanceImportCheckResponse,
    dependencies=[Depends(require_permission(ATTENDANCE_MANAGE)), Depends(_enforce_max_attendance_body)],
)
async def check_attendance_import(
    payload: AttendanceImportCheckRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
) -> AttendanceImportCheckResponse:
    _, _, resp = await attendance_import.check_attendance_grid(session, identity, actor, payload)
    await session.commit()
    return resp


@router.post("", response_model=WorkerImportResponse, status_code=status.HTTP_201_CREATED)
async def start_worker_import(
    payload: WorkerImportCreate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> WorkerImportResponse:
    _require_kind_permission(actor, payload.kind)
    if payload.kind == "attendance":
        raise ValidationFailedError(
            "kind",
            "Use POST /worker-imports/attendance/check with the sheet grid for attendance imports.",
        )
    job = await worker_import.start(session, actor, payload)
    await session.commit()
    return await worker_import.to_response(session, job, actor.name)


@router.get("/{import_id}", response_model=WorkerImportResponse)
async def get_worker_import(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> WorkerImportResponse:
    job = await worker_import.get(session, actor.organization_id, import_id)
    _require_kind_permission(actor, job.kind)
    return await worker_import.to_response(session, job, _started_by_name(actor, job.started_by))


@router.post("/{import_id}/rows", response_model=WorkerImportCheckResponse)
async def check_worker_import_rows(
    import_id: uuid.UUID,
    payload: WorkerImportRowsBatch,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
) -> WorkerImportCheckResponse:
    existing_job = await worker_import.get(session, actor.organization_id, import_id)
    _require_kind_permission(actor, existing_job.kind)
    job, checked_rows = await worker_import.check_rows(session, identity, actor, import_id, payload.rows)
    await session.commit()
    return WorkerImportCheckResponse(
        worker_import=await worker_import.to_response(session, job, _started_by_name(actor, job.started_by)),
        rows=[worker_import.row_response(row) for row in checked_rows],
    )


@router.get("/{import_id}/rows", response_model=WorkerImportRowsPage)
async def list_worker_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    problems_only: bool = Query(False),
    after_row: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> WorkerImportRowsPage:
    existing_job = await worker_import.get(session, actor.organization_id, import_id)
    _require_kind_permission(actor, existing_job.kind)
    return await worker_import.list_rows(session, actor.organization_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=WorkerImportResponse)
async def run_worker_import(
    import_id: uuid.UUID,
    payload: WorkerImportRun,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
) -> WorkerImportResponse:
    existing_job = await worker_import.get(session, actor.organization_id, import_id)
    _require_kind_permission(actor, existing_job.kind)
    job = await worker_import.run(
        session, identity, actor, import_id, payload.skip_errors, code_map=payload.code_map or None
    )
    await session.commit()
    if job.status == "failed":
        raise WorkerImportFailedError(job.id)
    return await worker_import.to_response(session, job, _started_by_name(actor, job.started_by))
