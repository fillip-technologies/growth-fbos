"""Vendor payment and vendor credit routes (Money plan step 4.8)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.common import PageResponse
from schemas.vendor_payment import (
    VendorCreditApplyRequest,
    VendorCreditCreate,
    VendorCreditResponse,
    VendorPaymentAllocateRequest,
    VendorPaymentCreate,
    VendorPaymentResponse,
)
from services import vendor_payment_service as service

router = APIRouter(tags=["vendor-payments"])

CAN_READ = Depends(require_permission(permissions.BILL_READ))
CAN_PAY = Depends(require_permission(permissions.BILL_PAY))


@router.get("/vendor-payments", response_model=PageResponse[VendorPaymentResponse], dependencies=[CAN_READ])
async def list_vendor_payments(
    session: DatabaseSession,
    org_id: OrgId,
    vendor_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[VendorPaymentResponse]:
    return await service.list_vendor_payments(session, org_id, vendor_id=vendor_id, limit=limit, cursor=cursor, page=page)


@router.post("/vendor-payments", response_model=VendorPaymentResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_PAY])
async def create_vendor_payment(
    payload: VendorPaymentCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> VendorPaymentResponse:
    return await service.create_vendor_payment(session, org_id, user_id, payload)


@router.get("/vendor-payments/{payment_id}", response_model=VendorPaymentResponse, dependencies=[CAN_READ])
async def get_vendor_payment(payment_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> VendorPaymentResponse:
    return await service.get_vendor_payment(session, org_id, payment_id)


@router.post("/vendor-payments/{payment_id}/allocations", response_model=VendorPaymentResponse, dependencies=[CAN_PAY])
async def allocate_vendor_payment(
    payment_id: uuid.UUID, payload: VendorPaymentAllocateRequest, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> VendorPaymentResponse:
    return await service.allocate_vendor_payment(session, org_id, user_id, payment_id, payload)


@router.delete("/vendor-payments/{payment_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_PAY])
async def delete_vendor_payment(
    payment_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> Response:
    await service.delete_vendor_payment(session, org_id, user_id, payment_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/vendor-credits", response_model=PageResponse[VendorCreditResponse], dependencies=[CAN_READ])
async def list_vendor_credits(
    session: DatabaseSession,
    org_id: OrgId,
    vendor_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[VendorCreditResponse]:
    return await service.list_vendor_credits(session, org_id, vendor_id=vendor_id, limit=limit, cursor=cursor, page=page)


@router.post("/vendor-credits", response_model=VendorCreditResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_PAY])
async def create_vendor_credit(
    payload: VendorCreditCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> VendorCreditResponse:
    return await service.create_vendor_credit(session, org_id, user_id, payload)


@router.get("/vendor-credits/{credit_id}", response_model=VendorCreditResponse, dependencies=[CAN_READ])
async def get_vendor_credit(credit_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> VendorCreditResponse:
    return await service.get_vendor_credit(session, org_id, credit_id)


@router.post("/vendor-credits/{credit_id}/apply", response_model=VendorCreditResponse, dependencies=[CAN_PAY])
async def apply_vendor_credit(
    credit_id: uuid.UUID, payload: VendorCreditApplyRequest, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> VendorCreditResponse:
    return await service.apply_vendor_credit(session, org_id, user_id, credit_id, payload)


@router.delete("/vendor-credits/{credit_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_PAY])
async def delete_vendor_credit(
    credit_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> Response:
    await service.delete_vendor_credit(session, org_id, user_id, credit_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
