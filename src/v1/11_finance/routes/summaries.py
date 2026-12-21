"""`GET /summaries/finance`: expenses, other income and investments for the CEO Command Center; and
`GET /invoices/summary`, `GET /payments/summary` for the billing overview."""
from datetime import date
import uuid

from fastapi import APIRouter, Depends, Query

from dependencies import DatabaseSession, OrgId, require_permission, verify_internal_caller
from exceptions import ValidationFailedError
import permissions
from schemas.business_summary import FinanceBusinessSummary
from schemas.summary import InvoiceSummary, PaymentSummary
from services.business_summary import finance_summary
from services.summary_service import SummaryService

router = APIRouter(tags=["summaries"])

# Three years keeps the GROUP BYs cheap; longer trends come from Insight snapshots.
MAX_PERIOD_DAYS = 3 * 366


def check_period(from_date: date, to_date: date) -> None:
    if to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    if (to_date - from_date).days >= MAX_PERIOD_DAYS:
        raise ValidationFailedError("from", f"the period may cover at most {MAX_PERIOD_DAYS} days")


@router.get(
    "/summaries/finance",
    response_model=FinanceBusinessSummary,
    dependencies=[Depends(require_permission(permissions.SUMMARY_READ))],
)
async def get_finance_summary(
    session: DatabaseSession,
    org_id: OrgId,
    from_date: date = Query(..., alias="from", description="First day of the period"),
    to_date: date = Query(..., alias="to", description="Last day of the period"),
) -> FinanceBusinessSummary:
    """Approved expenses and other income in the period and the one before, plus investments held."""
    check_period(from_date, to_date)
    return await finance_summary(session, org_id, from_date, to_date)


@router.get(
    "/internal/summaries/finance",
    response_model=FinanceBusinessSummary,
    tags=["internal"],
    dependencies=[Depends(verify_internal_caller)],
)
async def get_finance_summary_internal(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(..., description="The organization to summarise"),
    from_date: date = Query(..., alias="from", description="First day of the period"),
    to_date: date = Query(..., alias="to", description="Last day of the period"),
) -> FinanceBusinessSummary:
    """The same summary for another FBOS service with no user signed in (the gateway's nightly
    CEO Command Center snapshots)."""
    check_period(from_date, to_date)
    return await finance_summary(session, organization_id, from_date, to_date)


# --- Invoices and payments in numbers (moved from the CRM, Money plan phase 2) ---
MONTHS = Query(6, ge=1, le=24, description="How many calendar months the month series cover, this one included")


@router.get("/invoices/summary", response_model=InvoiceSummary, dependencies=[Depends(require_permission(permissions.INVOICE_READ))])
async def invoice_summary(session: DatabaseSession, org_id: OrgId, months: int = MONTHS) -> InvoiceSummary:
    """Invoices per status, money outstanding and overdue, its age, invoicing per month, largest balances."""
    return await SummaryService.invoices(session, org_id, months)


@router.get("/payments/summary", response_model=PaymentSummary, dependencies=[Depends(require_permission(permissions.PAYMENT_READ))])
async def payment_summary(session: DatabaseSession, org_id: OrgId, months: int = MONTHS) -> PaymentSummary:
    """Money collected per month and payments per method."""
    return await SummaryService.payments(session, org_id, months)
