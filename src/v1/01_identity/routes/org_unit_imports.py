import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import get_db_session
from dependencies import require_permission
from schemas.org_unit_import import (
    OrgUnitImportCheckResponse,
    OrgUnitImportCreate,
    OrgUnitImportFormat,
    OrgUnitImportResponse,
    OrgUnitImportRowsBatch,
    OrgUnitImportRowsPage,
    OrgUnitImportRun,
)
from services import org_unit_import
from services.access_control import Actor
from services.org_unit_import import OrgUnitImportFailedError

router = APIRouter()


@router.get("/format", response_model=OrgUnitImportFormat)
async def get_org_unit_import_format(
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
) -> OrgUnitImportFormat:
    return org_unit_import.FORMAT


@router.get("", response_model=list[OrgUnitImportResponse])
async def list_org_unit_imports(
    limit: int = Query(20, ge=1, le=100),
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
    db: AsyncSession = Depends(get_db_session),
) -> list[OrgUnitImportResponse]:
    jobs = await org_unit_import.list_imports(db, actor.organization_id, limit)
    return [
        await org_unit_import.to_response(db, job, actor.name if job.started_by == actor.user_id else None)
        for job in jobs
    ]


@router.post("", response_model=OrgUnitImportResponse, status_code=status.HTTP_201_CREATED)
async def start_org_unit_import(
    payload: OrgUnitImportCreate,
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
    db: AsyncSession = Depends(get_db_session),
) -> OrgUnitImportResponse:
    job = await org_unit_import.start(db, actor, payload)
    await db.commit()
    return await org_unit_import.to_response(db, job, actor.name)


@router.get("/{import_id}", response_model=OrgUnitImportResponse)
async def get_org_unit_import(
    import_id: uuid.UUID,
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
    db: AsyncSession = Depends(get_db_session),
) -> OrgUnitImportResponse:
    job = await org_unit_import.get(db, actor.organization_id, import_id)
    return await org_unit_import.to_response(db, job, actor.name if job.started_by == actor.user_id else None)


@router.post("/{import_id}/rows", response_model=OrgUnitImportCheckResponse)
async def check_org_unit_import_rows(
    import_id: uuid.UUID,
    payload: OrgUnitImportRowsBatch,
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
    db: AsyncSession = Depends(get_db_session),
) -> OrgUnitImportCheckResponse:
    job, checked_rows = await org_unit_import.check_rows(db, actor.organization_id, import_id, payload.rows)
    await db.commit()
    return OrgUnitImportCheckResponse(
        org_unit_import=await org_unit_import.to_response(db, job, actor.name if job.started_by == actor.user_id else None),
        rows=[org_unit_import.row_response(r) for r in checked_rows],
    )


@router.get("/{import_id}/rows", response_model=OrgUnitImportRowsPage)
async def list_org_unit_import_rows(
    import_id: uuid.UUID,
    problems_only: bool = Query(False),
    after_row: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
    db: AsyncSession = Depends(get_db_session),
) -> OrgUnitImportRowsPage:
    return await org_unit_import.list_rows(db, actor.organization_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=OrgUnitImportResponse)
async def run_org_unit_import(
    import_id: uuid.UUID,
    payload: OrgUnitImportRun,
    actor: Actor = Depends(require_permission("identity.org_unit.import")),
    db: AsyncSession = Depends(get_db_session),
) -> OrgUnitImportResponse:
    job = await org_unit_import.run(db, actor, import_id, payload.skip_errors)
    await db.commit()
    if job.status == "failed":
        raise OrgUnitImportFailedError(job.id)
    return await org_unit_import.to_response(db, job, actor.name if job.started_by == actor.user_id else None)
