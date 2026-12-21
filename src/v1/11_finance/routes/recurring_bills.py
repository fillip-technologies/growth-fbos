"""Recurring bill routes (Money plan phase 5, step 5.7, P5-e / P5-h)."""
from datetime import date
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.common import PageResponse
from schemas.recurring import (
    RecurringBillCreate,
    RecurringBillDetailResponse,
    RecurringBillResponse,
    RecurringBillRunOut,
    RecurringBillUpdate,
)
from services import recurring_bills as service

router = APIRouter(prefix="/recurring-bills", tags=["recurring-bills"])

CAN_READ = Depends(require_permission(permissions.BILL_READ))
CAN_WRITE = Depends(require_permission(permissions.BILL_WRITE))


class EndRecurringBillBody(BaseModel):
    end_date: Optional[date] = None


class RunNowBody(BaseModel):
    period_start: Optional[date] = None


@router.get("", response_model=PageResponse[RecurringBillResponse], dependencies=[CAN_READ])
async def list_recurring_bills(
    session: DatabaseSession,
    org_id: OrgId,
    vendor_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[RecurringBillResponse]:
    return await service.list_recurring_bills(
        session, org_id, vendor_id=vendor_id, status=status_, q=q, limit=limit, cursor=cursor, page=page
    )


@router.post("", response_model=RecurringBillDetailResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_recurring_bill(
    payload: RecurringBillCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
) -> RecurringBillDetailResponse:
    rb = await service.create_recurring_bill(session, org_id, user_id, payload)
    response.headers["ETag"] = f'"{rb.version}"'
    return rb


@router.get("/{recurring_bill_id}", response_model=RecurringBillDetailResponse, dependencies=[CAN_READ])
async def get_recurring_bill(
    recurring_bill_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> RecurringBillDetailResponse:
    rb = await service.get_recurring_bill(session, org_id, recurring_bill_id)
    response.headers["ETag"] = f'"{rb.version}"'
    return rb


@router.patch("/{recurring_bill_id}", response_model=RecurringBillDetailResponse, dependencies=[CAN_WRITE])
async def update_recurring_bill(
    recurring_bill_id: uuid.UUID,
    payload: RecurringBillUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> RecurringBillDetailResponse:
    rb = await service.update_recurring_bill(session, org_id, recurring_bill_id, payload, if_match)
    response.headers["ETag"] = f'"{rb.version}"'
    return rb


@router.post("/{recurring_bill_id}/pause", response_model=RecurringBillDetailResponse, dependencies=[CAN_WRITE])
async def pause_recurring_bill(
    recurring_bill_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> RecurringBillDetailResponse:
    rb = await service.pause_recurring_bill(session, org_id, recurring_bill_id)
    response.headers["ETag"] = f'"{rb.version}"'
    return rb


@router.post("/{recurring_bill_id}/resume", response_model=RecurringBillDetailResponse, dependencies=[CAN_WRITE])
async def resume_recurring_bill(
    recurring_bill_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> RecurringBillDetailResponse:
    rb = await service.resume_recurring_bill(session, org_id, recurring_bill_id)
    response.headers["ETag"] = f'"{rb.version}"'
    return rb


@router.post("/{recurring_bill_id}/end", response_model=RecurringBillDetailResponse, dependencies=[CAN_WRITE])
async def end_recurring_bill(
    recurring_bill_id: uuid.UUID,
    payload: EndRecurringBillBody,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> RecurringBillDetailResponse:
    rb = await service.end_recurring_bill(session, org_id, recurring_bill_id, payload.end_date)
    response.headers["ETag"] = f'"{rb.version}"'
    return rb


@router.post("/{recurring_bill_id}/run", response_model=RecurringBillRunOut, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def run_recurring_bill_now(
    recurring_bill_id: uuid.UUID,
    payload: RunNowBody,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> RecurringBillRunOut:
    return await service.run_now(session, org_id, user_id, recurring_bill_id, payload.period_start)
