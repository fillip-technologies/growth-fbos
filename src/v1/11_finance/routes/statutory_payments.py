"""Statutory payment routes: TDS, PF, ESI, PT (Money plan step 4.9, P4-n, P4-p)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.common import PageResponse
from schemas.statutory import StatutoryPaymentCreate, StatutoryPaymentResponse
from services import statutory_service as service

router = APIRouter(prefix="/statutory-payments", tags=["statutory-payments"])

CAN_READ = Depends(require_permission(permissions.LEDGER_READ))
CAN_WRITE = Depends(require_permission(permissions.STATUTORY_WRITE))


@router.get("", response_model=PageResponse[StatutoryPaymentResponse], dependencies=[CAN_READ])
async def list_statutory_payments(
    session: DatabaseSession,
    org_id: OrgId,
    kind: Optional[str] = Query(None),
    period_month: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[StatutoryPaymentResponse]:
    return await service.list_statutory_payments(
        session, org_id, kind=kind, period_month=period_month, limit=limit, cursor=cursor, page=page,
    )


@router.post("", response_model=StatutoryPaymentResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_statutory_payment(
    payload: StatutoryPaymentCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> StatutoryPaymentResponse:
    return await service.create_statutory_payment(session, org_id, user_id, payload)


@router.get("/{payment_id}", response_model=StatutoryPaymentResponse, dependencies=[CAN_READ])
async def get_statutory_payment(
    payment_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> StatutoryPaymentResponse:
    return await service.get_statutory_payment(session, org_id, payment_id)


@router.delete("/{payment_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_statutory_payment(
    payment_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> Response:
    await service.delete_statutory_payment(session, org_id, user_id, payment_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
