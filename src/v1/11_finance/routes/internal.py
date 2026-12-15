"""Endpoints only other FBOS services call (guarded by the internal service token)."""
from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, get_delivery_client, get_identity_client, verify_internal_caller
from exceptions import ExpenseNotFoundError, NotFoundError, PermissionDeniedError
import permissions
from schemas.finance import ReportRowsResponse, SubjectAccessResponse
from services import expense_service, investment_service, subject_cleanup
from services.delivery_client import DeliveryClient
from services.identity_client import IdentityClient

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])

EXPENSE_SUBJECT = "finance.expense"
INVESTMENT_SUBJECT = "finance.investment"
# subject type -> (permission to see its documents, permission to attach one)
SUBJECT_PERMISSIONS = {
    EXPENSE_SUBJECT: (permissions.EXPENSE_READ, permissions.EXPENSE_WRITE),
    INVESTMENT_SUBJECT: (permissions.INVESTMENT_READ, permissions.INVESTMENT_WRITE),
}


@router.get(
    "/subject-access/{subject_type}/{subject_id}",
    response_model=SubjectAccessResponse,
    summary="May the caller see / attach documents to this expense or investment? (internal)",
    description=(
        "Asked by the documents service with the user's forwarded credentials (bills, receipts, "
        "FD certificates). 200 when allowed; 404 for an unknown or other-organization record, "
        "403 without the permission."
    ),
)
async def get_subject_access(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    action: Literal["read", "attach"] = Query("read"),
) -> SubjectAccessResponse:
    codes = SUBJECT_PERMISSIONS.get(subject_type)
    if codes is None:
        raise ExpenseNotFoundError()
    required = codes[1] if action == "attach" else codes[0]
    if not actor.has(required):
        raise PermissionDeniedError(required)

    if subject_type == EXPENSE_SUBJECT:
        expense = await expense_service.get_expense(session, actor.organization_id, subject_id)
        organization_id, label = expense.organization_id, expense.description
    else:
        investment = await investment_service.get_investment(session, actor.organization_id, subject_id)
        organization_id, label = investment.organization_id, investment.name
    return SubjectAccessResponse(type=subject_type, id=subject_id, organization_id=organization_id, label=label)


@router.get(
    "/report-rows/{source}",
    response_model=ReportRowsResponse,
    summary="Expense report rows matching the caller's list visibility (internal, RB-4d)",
)
async def list_report_rows(
    source: str,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    user_id: uuid.UUID = Query(...),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    category: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    project: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    after: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
    identity: IdentityClient = Depends(get_identity_client),
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> ReportRowsResponse:
    if source != "expenses":
        raise NotFoundError("NOT_FOUND", f"Report source '{source}'")
    actor = await identity.resolve_user_grants(user_id, organization_id)
    rows, next_after = await expense_service.list_expense_report_rows(
        session,
        organization_id,
        actor,
        identity=identity,
        delivery=delivery,
        from_date=from_date,
        to_date=to_date,
        category=category,
        department=department,
        project=project,
        status=status,
        after=after,
        limit=limit,
    )
    return ReportRowsResponse(rows=rows, next_after=next_after)


@router.get("/subjects/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_subject_expenses(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
