"""Subscription routes (Money plan phase 5, step 5.3)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.common import PageResponse
from schemas.recurring import (
    SubscriptionCancelRequest,
    SubscriptionChargeCreate,
    SubscriptionChargeOut,
    SubscriptionCreate,
    SubscriptionDetailResponse,
    SubscriptionRenewRequest,
    SubscriptionResponse,
    SubscriptionUpdate,
)
from services import subscriptions as service

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])

CAN_READ = Depends(require_permission(permissions.SUBSCRIPTION_READ))
CAN_WRITE = Depends(require_permission(permissions.SUBSCRIPTION_WRITE))


@router.get("", response_model=PageResponse[SubscriptionResponse], dependencies=[CAN_READ])
async def list_subscriptions(
    session: DatabaseSession,
    org_id: OrgId,
    customer_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    source: Optional[str] = Query(None),
    billing: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    vendor_id: Optional[uuid.UUID] = Query(None),
    renewal_within: Optional[int] = Query(None, ge=0, le=3650),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[SubscriptionResponse]:
    return await service.list_subscriptions(
        session,
        org_id,
        customer_id=customer_id,
        status=status_,
        source=source,
        billing=billing,
        category=category,
        vendor_id=vendor_id,
        renewal_within=renewal_within,
        q=q,
        limit=limit,
        cursor=cursor,
        page=page,
    )


@router.post("", response_model=SubscriptionDetailResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_subscription(
    payload: SubscriptionCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
) -> SubscriptionDetailResponse:
    sub = await service.create_subscription(session, org_id, user_id, payload)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.get("/{subscription_id}", response_model=SubscriptionDetailResponse, dependencies=[CAN_READ])
async def get_subscription(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> SubscriptionDetailResponse:
    has_ledger = permissions.LEDGER_READ in actor.permissions
    sub = await service.get_subscription(session, org_id, subscription_id, has_ledger_access=has_ledger)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.patch("/{subscription_id}", response_model=SubscriptionDetailResponse, dependencies=[CAN_WRITE])
async def update_subscription(
    subscription_id: uuid.UUID,
    payload: SubscriptionUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> SubscriptionDetailResponse:
    sub = await service.update_subscription(session, org_id, subscription_id, payload, if_match)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.post("/{subscription_id}/pause", response_model=SubscriptionDetailResponse, dependencies=[CAN_WRITE])
async def pause_subscription(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SubscriptionDetailResponse:
    sub = await service.pause_subscription(session, org_id, subscription_id)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.post("/{subscription_id}/resume", response_model=SubscriptionDetailResponse, dependencies=[CAN_WRITE])
async def resume_subscription(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SubscriptionDetailResponse:
    sub = await service.resume_subscription(session, org_id, subscription_id)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.post("/{subscription_id}/cancel", response_model=SubscriptionDetailResponse, dependencies=[CAN_WRITE])
async def cancel_subscription(
    subscription_id: uuid.UUID,
    payload: SubscriptionCancelRequest,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SubscriptionDetailResponse:
    sub = await service.cancel_subscription(session, org_id, subscription_id, payload)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.post("/{subscription_id}/renew", response_model=SubscriptionDetailResponse, dependencies=[CAN_WRITE])
async def renew_subscription(
    subscription_id: uuid.UUID,
    payload: SubscriptionRenewRequest,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> SubscriptionDetailResponse:
    sub = await service.renew_subscription(session, org_id, subscription_id, payload)
    response.headers["ETag"] = f'"{sub.version}"'
    return sub


@router.post(
    "/{subscription_id}/charges",
    response_model=SubscriptionChargeOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_charge(
    subscription_id: uuid.UUID,
    payload: SubscriptionChargeCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> SubscriptionChargeOut:
    return await service.add_charge(session, org_id, user_id, subscription_id, payload)


@router.delete(
    "/{subscription_id}/charges/{charge_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_WRITE],
)
async def remove_charge(
    subscription_id: uuid.UUID,
    charge_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    await service.remove_charge(session, org_id, subscription_id, charge_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
