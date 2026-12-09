from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, Identity, require_permission
from exceptions import ClientImportFailedError
from permissions import CLIENT_IMPORT
from schemas.client_import import (
    ClientImportCheckResponse,
    ClientImportCreate,
    ClientImportFormat,
    ClientImportResponse,
    ClientImportRowsBatch,
    ClientImportRowsPage,
    ClientImportRun,
)
from services import client_import

router = APIRouter(
    prefix="/client-imports",
    tags=["clients"],
    dependencies=[Depends(require_permission(CLIENT_IMPORT))],
)


def _started_by_name(actor: CurrentActor, started_by: uuid.UUID) -> Optional[str]:
    return actor.name if started_by == actor.user_id else None


@router.get("/format", response_model=ClientImportFormat)
async def get_client_import_format() -> ClientImportFormat:
    return client_import.FORMAT


@router.get("", response_model=list[ClientImportResponse])
async def list_client_imports(
    session: DatabaseSession,
    actor: CurrentActor,
    limit: int = Query(20, ge=1, le=100),
) -> list[ClientImportResponse]:
    jobs = await client_import.list_imports(session, actor.organization_id, limit)
    return [await client_import.to_response(session, job, _started_by_name(actor, job.started_by)) for job in jobs]


@router.post("", response_model=ClientImportResponse, status_code=status.HTTP_201_CREATED)
async def start_client_import(
    payload: ClientImportCreate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> ClientImportResponse:
    job = await client_import.start(session, actor, payload)
    await session.commit()
    return await client_import.to_response(session, job, actor.name)


@router.get("/{import_id}", response_model=ClientImportResponse)
async def get_client_import(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> ClientImportResponse:
    job = await client_import.get(session, actor.organization_id, import_id)
    return await client_import.to_response(session, job, _started_by_name(actor, job.started_by))


@router.post("/{import_id}/rows", response_model=ClientImportCheckResponse)
async def check_client_import_rows(
    import_id: uuid.UUID,
    payload: ClientImportRowsBatch,
    session: DatabaseSession,
    identity: Identity,
    actor: CurrentActor,
) -> ClientImportCheckResponse:
    job, checked_rows = await client_import.check_rows(
        session, identity, actor.user_id, actor.organization_id, import_id, payload.rows
    )
    await session.commit()
    return ClientImportCheckResponse(
        client_import=await client_import.to_response(session, job, _started_by_name(actor, job.started_by)),
        rows=[client_import.row_response(row) for row in checked_rows],
    )


@router.get("/{import_id}/rows", response_model=ClientImportRowsPage)
async def list_client_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    problems_only: bool = Query(False),
    after_row: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> ClientImportRowsPage:
    return await client_import.list_rows(session, actor.organization_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=ClientImportResponse)
async def run_client_import(
    import_id: uuid.UUID,
    payload: ClientImportRun,
    session: DatabaseSession,
    actor: CurrentActor,
) -> ClientImportResponse:
    job = await client_import.run(session, actor, import_id, payload.skip_errors)
    await session.commit()
    if job.status == "failed":
        raise ClientImportFailedError(job.id)
    return await client_import.to_response(session, job, _started_by_name(actor, job.started_by))
