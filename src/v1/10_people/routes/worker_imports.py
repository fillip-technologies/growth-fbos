from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, get_identity_client, require_permission
from permissions import WORKER_IMPORT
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
from services import worker_import
from services.identity_client import IdentityClient
from services.worker_import import WorkerImportFailedError

router = APIRouter(
    prefix="/worker-imports",
    tags=["workers"],
    dependencies=[Depends(require_permission(WORKER_IMPORT))],
)


def _started_by_name(actor: CurrentActor, started_by: uuid.UUID) -> Optional[str]:
    return actor.name if started_by == actor.user_id else None


@router.get("/format", response_model=WorkerImportFormat)
async def get_worker_import_format(kind: WorkerImportKind = Query("people")) -> WorkerImportFormat:
    return worker_import.format_for(kind)


@router.get("", response_model=list[WorkerImportResponse])
async def list_worker_imports(
    session: DatabaseSession,
    actor: CurrentActor,
    kind: Optional[WorkerImportKind] = Query(None),
    limit: int = Query(20, ge=1, le=100),
) -> list[WorkerImportResponse]:
    jobs = await worker_import.list_imports(session, actor.organization_id, kind, limit)
    return [await worker_import.to_response(session, job, _started_by_name(actor, job.started_by)) for job in jobs]


@router.post("", response_model=WorkerImportResponse, status_code=status.HTTP_201_CREATED)
async def start_worker_import(
    payload: WorkerImportCreate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> WorkerImportResponse:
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
    return await worker_import.to_response(session, job, _started_by_name(actor, job.started_by))


@router.post("/{import_id}/rows", response_model=WorkerImportCheckResponse)
async def check_worker_import_rows(
    import_id: uuid.UUID,
    payload: WorkerImportRowsBatch,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
) -> WorkerImportCheckResponse:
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
    return await worker_import.list_rows(session, actor.organization_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=WorkerImportResponse)
async def run_worker_import(
    import_id: uuid.UUID,
    payload: WorkerImportRun,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: IdentityClient = Depends(get_identity_client),
) -> WorkerImportResponse:
    job = await worker_import.run(session, identity, actor, import_id, payload.skip_errors)
    await session.commit()
    if job.status == "failed":
        raise WorkerImportFailedError(job.id)
    return await worker_import.to_response(session, job, _started_by_name(actor, job.started_by))
