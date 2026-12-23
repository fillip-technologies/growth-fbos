import uuid
from datetime import date
from typing import Optional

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
from schemas.common import PageResponse
from schemas.payment import (
    AllocationBatch,
    PaymentCreate,
    PaymentResponse,
    PaymentUpdate,
)
from services import payment_projects
from services.delivery_client import DeliveryClient
from services.payment_service import PaymentService

router = APIRouter(prefix="/payments", tags=["payments"])

CAN_READ = Depends(require_permission(permissions.PAYMENT_READ))
CAN_WRITE = Depends(require_permission(permissions.PAYMENT_WRITE))


@router.get(
    "", response_model=PageResponse[PaymentResponse],
    dependencies=[CAN_READ],
)
async def list_payments(
    session: DatabaseSession,
    org_id: OrgId,
    client_id: Optional[uuid.UUID] = Query(None, description="Filter by client id"),
    received_from: Optional[date] = Query(None, description="Payment receipt date start"),
    received_to: Optional[date] = Query(None, description="Payment receipt date end"),
    unallocated: Optional[bool] = Query(None, description="Only payments with unallocated funds"),
    q: Optional[str] = Query(None, description="Receipt number, bank reference or customer name contains (2 characters or more)"),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> PageResponse[PaymentResponse]:
    """List inbound client payments with keyset pagination."""
    result = await PaymentService.list_payments(
        session=session,
        org_id=org_id,
        client_id=client_id,
        received_from=received_from,
        received_to=received_to,
        unallocated=unallocated,
        limit=limit,
        cursor=cursor,
        page=page,
        q=q,
    )
    await payment_projects.name_projects(delivery, org_id, result.data)
    return result


@router.post(
    "", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def record_payment(
    payload: PaymentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> PaymentResponse:
    """Record a received payment and optionally allocate funds immediately."""
    require_idempotency_key(idempotency_key)
    if payload.work_unit_id is not None:
        await payment_projects.check_project(delivery, org_id, payload.client_id, payload.work_unit_id)

    payment = await PaymentService.record_payment(
        session=session,
        org_id=org_id,
        user_id=user_id,
        payload=payload,
    )
    await session.commit()
    await payment_projects.name_projects(delivery, org_id, [payment])
    response.headers["ETag"] = f'"{payment.version}"'
    response.headers["Location"] = f"/api/revenue/v1/payments/{payment.id}"
    return payment


@router.post(
    "/{payment_id}/allocations", response_model=PaymentResponse,
    dependencies=[CAN_WRITE],
)
async def allocate_payment(
    payment_id: uuid.UUID,
    payload: AllocationBatch,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> PaymentResponse:
    """Allocate unapplied payment amounts to outstanding invoices."""
    require_idempotency_key(idempotency_key)

    payment = await PaymentService.allocate_payment(
        session=session,
        payment_id=payment_id,
        org_id=org_id,
        payload=payload,
        if_match=if_match,
    )
    await session.commit()
    response.headers["ETag"] = f'"{payment.version}"'
    return payment


@router.get(
    "/{payment_id}",
    response_model=PaymentResponse,
    dependencies=[CAN_READ],
)
async def get_payment(
    payment_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> PaymentResponse:
    """Retrieve one payment with its allocations."""
    payment = await PaymentService.get_payment(session=session, payment_id=payment_id, org_id=org_id)
    await payment_projects.name_projects(delivery, org_id, [payment])
    response.headers["ETag"] = f'"{payment.version}"'
    return payment


@router.patch(
    "/{payment_id}",
    response_model=PaymentResponse,
    dependencies=[CAN_WRITE],
)
async def update_payment(
    payment_id: uuid.UUID,
    payload: PaymentUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    delivery: Optional[DeliveryClient] = Depends(get_delivery_client),
) -> PaymentResponse:
    """
    Set, change or clear the project a payment was received for (`work_unit_id`, null clears it). The project must
    be one of the payment's customer's (any status). The books follow the change; a payment in a closed or locked
    month, or matched to a reconciled bank line, is refused. Needs `If-Match` with the payment's version.
    """
    payment = await PaymentService.update_payment(
        session, payment_id, org_id, user_id, payload, if_match, delivery
    )
    await session.commit()
    await payment_projects.name_projects(delivery, org_id, [payment])
    response.headers["ETag"] = f'"{payment.version}"'
    return payment
