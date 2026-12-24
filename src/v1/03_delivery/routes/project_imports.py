from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, People, PeopleCost, Revenue, require_permission
from exceptions import PermissionDeniedError
from services.revenue_client import RevenueUnavailableError
from permissions import PROJECT_PROFIT_READ, WORK_UNIT_IMPORT
from schemas.project_import import (
    ProjectImportCheckResponse,
    ProjectImportCreate,
    ProjectImportFormat,
    ProjectImportKind,
    ProjectImportResponse,
    ProjectImportRowsBatch,
    ProjectImportRowsPage,
    ProjectImportRun,
)
from services import project_import
from services.project_import import ProjectImportFailedError
from services.team_cost_import import TeamImportStoppedError

router = APIRouter(
    prefix="/project-imports",
    tags=["work-units"],
    dependencies=[Depends(require_permission(WORK_UNIT_IMPORT))],
)


def _team_needs_pay_access(actor: CurrentActor, kind: str) -> None:
    """A team cost file carries pay (amounts) and asks about salaries, so it is for those who may see project profit."""
    if kind == "team" and not actor.has(PROJECT_PROFIT_READ):
        raise PermissionDeniedError(PROJECT_PROFIT_READ)


def _started_by_name(actor: CurrentActor, started_by: uuid.UUID) -> Optional[str]:
    return actor.name if started_by == actor.user_id else None


@router.get("/format", response_model=ProjectImportFormat)
async def get_project_import_format(kind: ProjectImportKind = Query("projects")) -> ProjectImportFormat:
    return project_import.format_for(kind)


@router.get("", response_model=list[ProjectImportResponse])
async def list_project_imports(
    session: DatabaseSession,
    actor: CurrentActor,
    kind: Optional[ProjectImportKind] = Query(None),
    limit: int = Query(20, ge=1, le=100),
) -> list[ProjectImportResponse]:
    jobs = await project_import.list_imports(session, actor.organization_id, kind, limit)
    return [await project_import.to_response(session, job, _started_by_name(actor, job.started_by)) for job in jobs]


@router.post("", response_model=ProjectImportResponse, status_code=status.HTTP_201_CREATED)
async def start_project_import(
    payload: ProjectImportCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    revenue: Revenue,
) -> ProjectImportResponse:
    _team_needs_pay_access(actor, payload.kind)
    if payload.customer_import_id is not None:
        # Fail now, not at the first check, when the customer import is not this organization's (404) or Revenue is down (503).
        if revenue is None:
            raise RevenueUnavailableError("The customers of this file could not be checked just now. Try again in a moment.")
        await revenue.customer_import(actor.organization_id, payload.customer_import_id, [])
    job = await project_import.start(session, actor, payload)
    await session.commit()
    return await project_import.to_response(session, job, actor.name)


@router.get("/{import_id}", response_model=ProjectImportResponse)
async def get_project_import(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> ProjectImportResponse:
    job = await project_import.get(session, actor.organization_id, import_id)
    return await project_import.to_response(session, job, _started_by_name(actor, job.started_by))


@router.post("/{import_id}/rows", response_model=ProjectImportCheckResponse)
async def check_project_import_rows(
    import_id: uuid.UUID,
    payload: ProjectImportRowsBatch,
    session: DatabaseSession,
    identity: People,
    revenue: Revenue,
    actor: CurrentActor,
    people_cost: PeopleCost,
) -> ProjectImportCheckResponse:
    _team_needs_pay_access(actor, (await project_import.get(session, actor.organization_id, import_id)).kind)
    job, checked_rows = await project_import.check_rows(
        session, identity, revenue, actor.organization_id, import_id, payload.rows,
        can_set_price=actor.has(PROJECT_PROFIT_READ), people_cost=people_cost,
    )
    await session.commit()
    return ProjectImportCheckResponse(
        project_import=await project_import.to_response(session, job, _started_by_name(actor, job.started_by)),
        rows=[project_import.row_response(row) for row in checked_rows],
    )


@router.get("/{import_id}/rows", response_model=ProjectImportRowsPage)
async def list_project_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    problems_only: bool = Query(False),
    after_row: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> ProjectImportRowsPage:
    return await project_import.list_rows(session, actor.organization_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=ProjectImportResponse)
async def run_project_import(
    import_id: uuid.UUID,
    payload: ProjectImportRun,
    session: DatabaseSession,
    actor: CurrentActor,
    people_cost: PeopleCost,
    revenue: Revenue,
) -> ProjectImportResponse:
    _team_needs_pay_access(actor, (await project_import.get(session, actor.organization_id, import_id)).kind)
    # That read ends here: MariaDB refuses to lock a row that changed after this transaction first read (error 1020).
    await session.commit()
    job = await project_import.run(session, actor, import_id, payload.skip_errors, people_cost, revenue)
    await session.commit()
    if job.status == "failed" and (job.failure or "").startswith(project_import.STOPPED):
        # A change since the check (or, for a team, any stop): nothing was imported, the reason says why.
        raise TeamImportStoppedError(job.id, job.failure.replace(project_import.STOPPED, "", 1))
    if job.status == "failed" and job.kind == "team":
        raise TeamImportStoppedError(job.id, (job.failure or "").replace(project_import.STOPPED, ""))
    if job.status == "failed":
        raise ProjectImportFailedError(job.id)
    return await project_import.to_response(session, job, _started_by_name(actor, job.started_by))
