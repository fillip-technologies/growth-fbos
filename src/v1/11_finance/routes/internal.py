"""Endpoints only other FBOS services call (guarded by the internal service token)."""
from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, get_delivery_client, get_identity_client, verify_internal_caller
from exceptions import ExpenseNotFoundError, NotFoundError, PermissionDeniedError
import permissions
from schemas.finance import LedgerEntryRef, ReportRowsResponse, SubjectAccessResponse
from schemas.ledger import JournalEntryResponse, PostingCreate, PostingReversalCreate
from schemas.payment_import import ImportStatus, ImportStatusResponse
from schemas.project_money import ProjectMoneyRequest, ProjectMoneyResponse
from services import (
    bill_service, expense_import, expense_service, investment_service, ledger_actuals, ledger_service, payment_import,
    payroll_postings, project_money, subject_cleanup,
)
from services.delivery_client import DeliveryClient
from services.invoice_service import InvoiceService
from services.identity_client import IdentityClient

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])

EXPENSE_SUBJECT = "finance.expense"
INVESTMENT_SUBJECT = "finance.investment"
BILL_SUBJECT = "finance.bill"
# subject type -> (permission to see its documents, permission to attach one)
SUBJECT_PERMISSIONS = {
    EXPENSE_SUBJECT: (permissions.EXPENSE_READ, permissions.EXPENSE_WRITE),
    INVESTMENT_SUBJECT: (permissions.INVESTMENT_READ, permissions.INVESTMENT_WRITE),
    BILL_SUBJECT: (permissions.BILL_READ, permissions.BILL_WRITE),
}


@router.get(
    "/subject-access/{subject_type}/{subject_id}",
    response_model=SubjectAccessResponse,
    summary="May the caller see / attach documents to this expense, investment or bill? (internal)",
    description=(
        "Asked by the documents service with the user's forwarded credentials (bills, receipts, "
        "FD certificates, vendor invoices). 200 when allowed; 404 for an unknown or "
        "other-organization record, 403 without the permission."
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
    elif subject_type == BILL_SUBJECT:
        bill = await bill_service.get_bill(session, actor.organization_id, subject_id)
        organization_id, label = bill.organization_id, bill.bill_no
    else:
        investment = await investment_service.get_investment(session, actor.organization_id, subject_id)
        organization_id, label = investment.organization_id, investment.name
    return SubjectAccessResponse(type=subject_type, id=subject_id, organization_id=organization_id, label=label)


@router.get(
    "/report-rows/{source}",
    response_model=ReportRowsResponse,
    summary="Expense or sales report rows matching the caller's list visibility (internal, RB-4d / RB-4a)",
    description=(
        "`expenses`: from_date, to_date, category, department, project, status. `sales` (invoices, moved from "
        "the CRM): issue_from, issue_to, status, customer, client_id."
    ),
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
    issue_from: Optional[date] = Query(None),
    issue_to: Optional[date] = Query(None),
    customer: Optional[str] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    after: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
    identity: IdentityClient = Depends(get_identity_client),
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> ReportRowsResponse:
    if source not in ("expenses", "sales"):
        raise NotFoundError("NOT_FOUND", f"Report source '{source}'")
    actor = await identity.resolve_user_grants(user_id, organization_id)
    if source == "sales":
        rows, next_after = await InvoiceService.list_sales_report_rows(
            session, organization_id, actor, delivery=delivery, issue_from=issue_from, issue_to=issue_to,
            status=status, customer=customer, client_id=client_id, after=after, limit=limit,
        )
        return ReportRowsResponse(rows=rows, next_after=next_after)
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


@router.post(
    "/postings",
    response_model=JournalEntryResponse,
    summary="Post another service's money event to the ledger (internal)",
    description=(
        "Idempotent on (organization_id, source_service, source_type, source_id, source_event): the same event "
        "again answers 200 with the entry already made, or 409 SOURCE_ALREADY_POSTED when the lines differ. "
        "201 when the entry is made now. Lines name accounts by `account_code` or a template `system_key` "
        "(e.g. salary_payable). Debits must equal credits; a closed month answers 409 PERIOD_CLOSED."
    ),
    responses={201: {"description": "Posted now"}, 200: {"description": "Posted before, same lines"}},
)
async def create_posting(body: PostingCreate, session: DatabaseSession, response: Response) -> JournalEntryResponse:
    entry, created = await ledger_service.post_from_service(session, body)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return entry


@router.post(
    "/postings/reversals",
    response_model=JournalEntryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Reverse a posted event (internal)",
    description="Reversing an event twice answers the first reversal. 404 when the event was never posted.",
)
async def create_posting_reversal(body: PostingReversalCreate, session: DatabaseSession) -> JournalEntryResponse:
    return await ledger_service.reverse_from_service(session, body)


@router.post(
    "/payroll-postings",
    response_model=list[LedgerEntryRef],
    summary="Post a disbursed payroll run to the ledger (internal, P4-g/h)",
)
async def post_payroll_run(
    body: payroll_postings.PayrollPostingRequest,
    session: DatabaseSession,
    response: Response,
) -> list[LedgerEntryRef]:
    entries, created = await payroll_postings.post_payroll_run(session, body)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return [LedgerEntryRef.model_validate(e) for e in entries]


@router.get(
    "/payroll-postings/{run_id}",
    response_model=list[LedgerEntryRef],
    summary="Read journal entries posted for a payroll run (internal)",
)
async def get_payroll_postings(
    run_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: Optional[uuid.UUID] = Query(None),
) -> list[LedgerEntryRef]:
    entries = await payroll_postings.get_payroll_postings(session, run_id, organization_id=organization_id)
    return [LedgerEntryRef.model_validate(e) for e in entries]


@router.get(
    "/assets/{asset_id}/bills",
    summary="List non-void bills that include a given asset (internal, P4-j)",
)
async def get_asset_bills(
    asset_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: Optional[uuid.UUID] = Query(None),
) -> list[dict]:
    from sqlalchemy import select
    from models.bill import Bill, BillLine
    from models.vendor import Vendor

    query = (
        select(Bill.id, Bill.bill_no, Bill.bill_date, Bill.status, Bill.currency, BillLine.taxable_amount, BillLine.tax_amount, BillLine.description, Vendor.name)
        .join(BillLine, BillLine.bill_id == Bill.id)
        .join(Vendor, Vendor.id == Bill.vendor_id)
        .where(BillLine.asset_id == asset_id, Bill.status != "void")
        .order_by(Bill.bill_date.desc())
    )
    if organization_id is not None:
        query = query.where(Bill.organization_id == organization_id)
    rows = (await session.execute(query)).all()
    return [
        {
            "bill_id": str(r.id),
            "bill_no": r.bill_no,
            "bill_date": r.bill_date.isoformat(),
            "status": r.status,
            "currency": r.currency,
            "vendor_name": r.name,
            "description": r.description,
            "taxable_amount": f"{r.taxable_amount:.2f}",
            "tax_amount": f"{r.tax_amount:.2f}",
        }
        for r in rows
    ]


@router.get(
    "/ledger-actuals",
    summary="Income and expense by project and unit, per account and month (internal, P8-g)",
)
async def get_ledger_actuals(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
    account_type: Optional[Literal["income", "expense"]] = Query(None),
    work_unit_id: Optional[uuid.UUID] = Query(None),
    org_unit_id: Optional[uuid.UUID] = Query(None),
    vertical_id: Optional[uuid.UUID] = Query(None),
    include_untagged: bool = Query(False, description="Also entries with no project or unit (a company-wide budget)"),
) -> dict[str, list[dict]]:
    return {"data": await ledger_actuals.actuals(
        session, organization_id, from_date, to_date,
        account_type=account_type, work_unit_id=work_unit_id, org_unit_id=org_unit_id,
        vertical_id=vertical_id, include_untagged=include_untagged,
    )}


@router.post(
    "/projects/money",
    response_model=ProjectMoneyResponse,
    summary="Received, books costs and history costs of projects over their whole life (internal, data import plan D)",
    description=(
        "The gateway's project money view asks with the projects the caller may see (at most 200). `received` is "
        "by currency with GST and TDS, net of refunds, each payment counted once (see services/project_money.py); "
        "`costs` is null unless `include_costs`. With `client_id` the answer also totals that customer's payments "
        "that belong to no project. Pay is not in this answer."
    ),
)
async def post_project_money(body: ProjectMoneyRequest, session: DatabaseSession) -> ProjectMoneyResponse:
    asked = [project_money.ProjectAsked(p.work_unit_id, p.contract_id, tuple(p.members)) for p in body.projects]
    return ProjectMoneyResponse(**await project_money.project_money(
        session, body.organization_id, asked, include_costs=body.include_costs, client_id=body.client_id,
    ))


async def _import_statuses(kind: str, service, session, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> ImportStatusResponse:
    data: list[ImportStatus] = []
    for import_id in dict.fromkeys(ids):
        try:
            job = await service.get(session, organization_id, import_id)
        except NotFoundError:
            continue  # unknown, or another company's: answered like one that does not exist
        summary = await service.to_response(session, job)
        data.append(
            ImportStatus(
                id=job.id, kind=kind, status=job.status, total_rows=job.total_rows, checked_rows=summary.checked_rows,
                error_rows=summary.error_rows, created=job.created, skipped=job.skipped, failure=job.failure,
            )
        )
    return ImportStatusResponse(data=data)


@router.get(
    "/payment-imports/status",
    response_model=ImportStatusResponse,
    summary="State and counts of payment imports (internal)",
    description=(
        "Revenue reads it to say how a file that holds several kinds of data is going. `id` is an import id, repeated for "
        "several (at most 200; more is a 422); one that does not exist or is another organization's is left out. "
        "Counts and state only: no rows, no amounts."
    ),
)
async def list_payment_import_status(
    session: DatabaseSession, organization_id: uuid.UUID = Query(...), id: list[uuid.UUID] = Query(..., max_length=200)
) -> ImportStatusResponse:
    return await _import_statuses("payments", payment_import, session, organization_id, id)


@router.get(
    "/expense-imports/status",
    response_model=ImportStatusResponse,
    summary="State and counts of other project cost imports (internal)",
    description="Like /payment-imports/status, for the files of other project costs.",
)
async def list_expense_import_status(
    session: DatabaseSession, organization_id: uuid.UUID = Query(...), id: list[uuid.UUID] = Query(..., max_length=200)
) -> ImportStatusResponse:
    return await _import_statuses("costs", expense_import, session, organization_id, id)
