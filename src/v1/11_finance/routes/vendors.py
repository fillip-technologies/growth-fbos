"""Vendor routes (Money plan step 4.2)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, require_any_permission, require_permission
import permissions
from schemas.common import PageResponse
from schemas.vendor import VendorAccountNumberResponse, VendorCreate, VendorResponse, VendorUpdate
from services import vendors as service

router = APIRouter(prefix="/vendors", tags=["vendors"])

CAN_READ = Depends(require_permission(permissions.VENDOR_READ))
CAN_WRITE = Depends(require_permission(permissions.VENDOR_WRITE))
CAN_REVEAL_BANK = Depends(require_any_permission(permissions.VENDOR_WRITE, permissions.BILL_PAY))


@router.get("", response_model=PageResponse[VendorResponse], dependencies=[CAN_READ])
async def list_vendors(
    session: DatabaseSession,
    org_id: OrgId,
    q: Optional[str] = Query(None, description="Search by name, code, GSTIN or email"),
    vendor_type: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    is_msme: Optional[bool] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[VendorResponse]:
    return await service.list_vendors(
        session, org_id, q=q, vendor_type=vendor_type, status=status_, is_msme=is_msme,
        limit=limit, cursor=cursor, page=page,
    )


@router.post("", response_model=VendorResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_vendor(
    payload: VendorCreate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> VendorResponse:
    vendor = await service.create_vendor(session, org_id, payload)
    response.headers["ETag"] = f'"{vendor.version}"'
    return vendor


@router.get("/{vendor_id}", response_model=VendorResponse, dependencies=[CAN_READ])
async def get_vendor(
    vendor_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> VendorResponse:
    vendor = await service.get_vendor(session, org_id, vendor_id)
    response.headers["ETag"] = f'"{vendor.version}"'
    return vendor


@router.get("/{vendor_id}/account-number", response_model=VendorAccountNumberResponse, dependencies=[CAN_REVEAL_BANK])
async def get_vendor_account_number(
    vendor_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
) -> VendorAccountNumberResponse:
    account_number = await service.reveal_account_number(session, org_id, vendor_id, user_id)
    response.headers["Cache-Control"] = "no-store"
    return VendorAccountNumberResponse(account_number=account_number)


@router.patch("/{vendor_id}", response_model=VendorResponse, dependencies=[CAN_WRITE])
async def update_vendor(
    vendor_id: uuid.UUID,
    payload: VendorUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> VendorResponse:
    vendor = await service.update_vendor(session, org_id, vendor_id, payload, if_match)
    response.headers["ETag"] = f'"{vendor.version}"'
    return vendor


@router.delete("/{vendor_id}", response_model=VendorResponse, dependencies=[CAN_WRITE])
async def delete_vendor(
    vendor_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> VendorResponse:
    return await service.delete_vendor(session, org_id, vendor_id)
