"""Contract billing schedules: what each contract will be invoiced in, what is due, and billing a line."""

from typing import List, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import (
    DatabaseSession,
    OrgId,
    UserId,
    get_delivery_client,
    require_idempotency_key,
    require_permission,
)
import permissions
from schemas.billing import BillingScheduleLineResponse, BillingScheduleLineUpdate, BillingScheduleResponse
from schemas.contract_months import ContractMonthsResponse, ContractTotalsResponse
from schemas.invoice import InvoiceResponse
from services.billing_schedule_service import BillingScheduleService
from services.contract_months import contract_months, contract_totals
from services.delivery_client import DeliveryClient

router = APIRouter(tags=["billing schedules"])

CAN_READ = Depends(require_permission(permissions.BILLING_SCHEDULE_READ))
CAN_WRITE = Depends(require_permission(permissions.BILLING_SCHEDULE_WRITE))


@router.get("/billing-schedules", response_model=List[BillingScheduleResponse], dependencies=[CAN_READ])
async def list_billing_schedules(
    session: DatabaseSession, org_id: OrgId, contract_id: Optional[uuid.UUID] = Query(None)
) -> List[BillingScheduleResponse]:
    return await BillingScheduleService.list_schedules(session, org_id, contract_id)


MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


@router.get("/contracts/{contract_id}/monthly-billing", response_model=ContractMonthsResponse, dependencies=[CAN_READ])
async def get_contract_monthly_billing(
    contract_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    delivery: DeliveryClient = Depends(get_delivery_client),
    from_month: str = Query(..., alias="from", pattern=MONTH_PATTERN, description="First month, YYYY-MM"),
    to_month: str = Query(..., alias="to", pattern=MONTH_PATTERN, description="Last month, YYYY-MM (at most 24 months)"),
) -> ContractMonthsResponse:
    """What the contract billed in each month: fees, ad spend billed back, drafts and payments (B5)."""
    return await contract_months(session, org_id, contract_id, from_month, to_month, delivery)


@router.get("/contract-billing-totals", response_model=ContractTotalsResponse, dependencies=[CAN_READ])
async def get_contract_billing_totals(
    session: DatabaseSession,
    org_id: OrgId,
    contract_id: list[uuid.UUID] = Query(..., description="Repeat for several contracts (at most 200)"),
) -> ContractTotalsResponse:
    """What contracts billed over their whole life, with no month window: fees, ad spend billed back, GST, paid
    (payments and TDS) and balance due, in the contract's currency. One read for any number of contracts."""
    return ContractTotalsResponse(data=await contract_totals(session, org_id, contract_id))


@router.get("/billing-schedules/{schedule_id}", response_model=BillingScheduleResponse, dependencies=[CAN_READ])
async def get_billing_schedule(schedule_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> BillingScheduleResponse:
    return await BillingScheduleService.get_schedule(session, org_id, schedule_id)


@router.get("/billing-schedule-lines", response_model=List[BillingScheduleLineResponse], dependencies=[CAN_READ])
async def list_billing_schedule_lines(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[str] = Query(None, description="planned, ready, invoiced, cancelled"),
    billable: Optional[bool] = Query(None, description="true: ready to invoice now (the 'ready to bill' list)"),
    contract_id: Optional[uuid.UUID] = Query(None),
) -> List[BillingScheduleLineResponse]:
    return await BillingScheduleService.list_lines(session, org_id, status, billable, contract_id)


@router.patch(
    "/billing-schedules/{schedule_id}/lines/{line_id}", response_model=BillingScheduleLineResponse, dependencies=[CAN_WRITE]
)
async def update_billing_schedule_line(
    schedule_id: uuid.UUID,
    line_id: uuid.UUID,
    payload: BillingScheduleLineUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BillingScheduleLineResponse:
    """Mark a milestone reached (ready), cancel a line, or put it back to planned."""
    line = await BillingScheduleService.update_line(session, org_id, schedule_id, line_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{line.version}"'
    return line


@router.post(
    "/billing-schedules/{schedule_id}/lines/{line_id}/invoices",
    response_model=InvoiceResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def bill_schedule_line(
    schedule_id: uuid.UUID,
    line_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    delivery: DeliveryClient = Depends(get_delivery_client),
) -> InvoiceResponse:
    """Draft the invoice for this line. A line is billed once; issuing the draft works out its GST.
    A fee worked out from ad spend is counted from the period's spend now (409 NO_SPEND_TO_BILL
    when there is none to bill back)."""
    require_idempotency_key(idempotency_key)
    invoice = await BillingScheduleService.bill_line(session, org_id, user_id, schedule_id, line_id, delivery=delivery)
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    response.headers["Location"] = f"/api/finance/v1/invoices/{invoice.id}"
    return invoice
