"""
Importing leads from a CSV file of an earlier system: check the whole file first, then import
every row together (services/lead_import.py).
"""
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, Identity, OrgId, require_permission
from exceptions import LeadImportFailedError
from permissions import LEAD_IMPORT
from schemas.lead_import import (
    MAX_BATCH_ROWS,
    LeadImportCheckResult,
    LeadImportCreate,
    LeadImportFormat,
    LeadImportResponse,
    LeadImportRowsInput,
    LeadImportRowsPage,
    LeadImportRun,
)
from services import lead_import

router = APIRouter(prefix="/lead-imports", tags=["lead imports"])

CAN_IMPORT = Depends(require_permission(LEAD_IMPORT))


def _started_by_name(actor: CurrentActor, started_by: uuid.UUID) -> str:
    return actor.name if actor.user_id == started_by else "Someone"


@router.get("/format", response_model=LeadImportFormat, dependencies=[CAN_IMPORT])
async def get_lead_import_format() -> LeadImportFormat:
    """The lead file format: its columns, what each accepts, the rules, and a template CSV."""
    return lead_import.FORMAT


@router.post("", response_model=LeadImportResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_IMPORT])
async def start_lead_import(payload: LeadImportCreate, session: DatabaseSession, actor: CurrentActor) -> LeadImportResponse:
    """Start importing a file: nothing is written to leads until every row is checked and the import is run."""
    job = await lead_import.start(session, actor, payload)
    await session.commit()
    return await lead_import.to_response(session, job, actor.name)


@router.get("", response_model=list[LeadImportResponse], dependencies=[CAN_IMPORT])
async def list_lead_imports(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    limit: int = Query(25, ge=1, le=100),
) -> list[LeadImportResponse]:
    """Past imports, newest first, with their counts."""
    jobs = await lead_import.list_imports(session, org_id, limit)
    return [await lead_import.to_response(session, job, _started_by_name(actor, job.started_by)) for job in jobs]


@router.get("/{import_id}", response_model=LeadImportResponse, dependencies=[CAN_IMPORT])
async def get_lead_import(import_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor) -> LeadImportResponse:
    job = await lead_import.get(session, org_id, import_id)
    return await lead_import.to_response(session, job, _started_by_name(actor, job.started_by))


@router.post("/{import_id}/rows", response_model=LeadImportCheckResult, dependencies=[CAN_IMPORT])
async def check_lead_import_rows(
    import_id: uuid.UUID,
    payload: LeadImportRowsInput,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    identity: Identity,
) -> LeadImportCheckResult:
    """
    Check a batch of the file's rows (at most 500) and keep them on the import, each
    with its errors, warnings and what will happen to it. Writes nothing to leads; checking a
    row again replaces it.
    """
    job, rows = await lead_import.check_rows(session, identity, org_id, import_id, payload.rows)
    await session.commit()
    return LeadImportCheckResult(
        lead_import=await lead_import.to_response(session, job, _started_by_name(actor, job.started_by)),
        rows=[lead_import.row_response(row) for row in rows],
    )


@router.get("/{import_id}/rows", response_model=LeadImportRowsPage, dependencies=[CAN_IMPORT])
async def list_lead_import_rows(
    import_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    problems_only: bool = Query(False, description="Only rows with an error or a warning"),
    after_row: int = Query(1, ge=1, description="Rows after this row number (the previous page's next_after_row)"),
    limit: int = Query(100, ge=1, le=MAX_BATCH_ROWS),
) -> LeadImportRowsPage:
    """The checked rows in file order, with what happened to each once imported."""
    return await lead_import.list_rows(session, org_id, import_id, problems_only, after_row, limit)


@router.post("/{import_id}/run", response_model=LeadImportResponse, dependencies=[CAN_IMPORT])
async def run_lead_import(
    import_id: uuid.UUID, payload: LeadImportRun, session: DatabaseSession, actor: CurrentActor
) -> LeadImportResponse:
    """
    Import every checked row together, in one transaction. Refused (409) until the whole file is
    checked, and while rows have errors unless `skip_errors`. If writing fails, nothing is
    imported, the import is marked failed and the answer is 500 LEAD_IMPORT_FAILED.
    """
    job = await lead_import.run(session, actor, import_id, payload.skip_errors)
    await session.commit()
    if job.status == "failed":
        raise LeadImportFailedError(job.id)
    return await lead_import.to_response(session, job, _started_by_name(actor, job.started_by))
