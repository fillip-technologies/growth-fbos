"""Other project costs file import: check a file of costs from an earlier system row by row, then bring them in together."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, get_delivery_client, require_permission
import permissions
from schemas.expense_import import (
    ExpenseImportCheckResponse,
    ExpenseImportCreate,
    ExpenseImportFormat,
    ExpenseImportResponse,
    ExpenseImportRowsBatch,
    ExpenseImportRowsPage,
    ExpenseImportRun,
)
from services import expense_import
from services.delivery_client import DeliveryClient

router = APIRouter(
    prefix="/expense-imports",
    tags=["expenses"],
    dependencies=[Depends(require_permission(permissions.EXPENSE_IMPORT))],
)


def _started_by_name(actor: CurrentActor, started_by: uuid.UUID) -> Optional[str]:
    return actor.name if started_by == actor.user_id else None


@router.get("/format", response_model=ExpenseImportFormat)
async def get_expense_import_format(session: DatabaseSession, actor: CurrentActor) -> ExpenseImportFormat:
    return await expense_import.format_for(session, actor.organization_id)


@router.get("", response_model=list[ExpenseImportResponse])
async def list_expense_imports(
    session: DatabaseSession, actor: CurrentActor, limit: int = Query(20, ge=1, le=100)
) -> list[ExpenseImportResponse]:
    jobs = await expense_import.list_imports(session, actor.organization_id, limit)
    return [await expense_import.to_response(session, job, _started_by_name(actor, job.started_by)) for job in jobs]


@router.post("", response_model=ExpenseImportResponse, status_code=status.HTTP_201_CREATED)
async def start_expense_import(
    payload: ExpenseImportCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> ExpenseImportResponse:
    """Refused (409 BOOKS_START_NOT_SET) until the books start date is set. With project_import_id, the projects import
    must be this organization's (404 PROJECT_IMPORT_NOT_FOUND)."""
    job = await expense_import.start(session, actor, payload, delivery)
    await session.commit()
    return await expense_import.to_response(session, job, actor.name)


@router.get("/{import_id}", response_model=ExpenseImportResponse)
async def get_expense_import(import_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> ExpenseImportResponse:
    job = await expense_import.get(session, actor.organization_id, import_id)
    return await expense_import.to_response(session, job, _started_by_name(actor, job.started_by))


@router.post("/{import_id}/rows", response_model=ExpenseImportCheckResponse)
async def check_expense_import_rows(
    import_id: uuid.UUID,
    payload: ExpenseImportRowsBatch,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> ExpenseImportCheckResponse:
    """Check up to 500 rows (replacing earlier checks of the same row numbers); nothing is recorded."""
    job, checked_rows = await expense_import.check_rows(session, delivery, actor.organization_id, import_id, payload.rows)
    await session.commit()
    return ExpenseImportCheckResponse(
        expense_import=await expense_import.to_response(session, job, _started_by_name(actor, job.started_by)),
        rows=[expense_import.row_response(row) for row in checked_rows],
    )


@router.get("/{import_id}/rows", response_model=ExpenseImportRowsPage)
async def list_expense_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    problems_only: bool = Query(False),
    after_row: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> ExpenseImportRowsPage:
    return await expense_import.list_rows(session, actor.organization_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=ExpenseImportResponse)
async def run_expense_import(
    import_id: uuid.UUID,
    payload: ExpenseImportRun,
    session: DatabaseSession,
    actor: CurrentActor,
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> ExpenseImportResponse:
    """
    Record every checked row in one transaction as an approved, paid expense (no approval request, no notification).
    Things are checked again first: if a project, category, account, the books start date or an open month changed
    since the file was checked, the import stops with nothing written (409 EXPENSE_IMPORT_FAILED with the reason; the
    job is then failed and the file is checked again in a new import); a reference that has appeared since is skipped.
    With project_import_id the projects import must be imported first (409 PROJECT_IMPORT_NOT_RUN, the job stays open).
    """
    job = await expense_import.run(session, delivery, actor, import_id, payload.skip_errors)
    await session.commit()
    if job.status == "failed":
        raise expense_import.ExpenseImportFailedError(job.id, (job.failure or "").replace("The import stopped and nothing was imported. ", ""))
    return await expense_import.to_response(session, job, _started_by_name(actor, job.started_by))
