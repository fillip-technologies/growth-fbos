"""Bill routes (Money plan phase 4, steps 4.5–4.7)."""
from datetime import date
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import (
    CurrentActor,
    DatabaseSession,
    OrgId,
    UserId,
    get_control_client,
    require_permission,
)
import permissions
from schemas.bill import (
    BillAgingBucket,
    BillCreate,
    BillDecision,
    BillPreviewRequest,
    BillPreviewResponse,
    BillResponse,
    BillUpdate,
    BillVoidRequest,
)
from schemas.common import PageResponse
from services import bill_service as service
from services.bill_service import BillApprovals
from services.control_client import ControlClient

router = APIRouter(prefix="/bills", tags=["bills"])

CAN_READ = Depends(require_permission(permissions.BILL_READ))
CAN_WRITE = Depends(require_permission(permissions.BILL_WRITE))
CAN_APPROVE = Depends(require_permission(permissions.BILL_APPROVE))


def get_bill_approvals(
    actor: CurrentActor,
    control: ControlClient = Depends(get_control_client),
) -> BillApprovals:
    return BillApprovals(control=control, actor=actor)


Approvals = Annotated[BillApprovals, Depends(get_bill_approvals)]


@router.get("/aging", response_model=list[BillAgingBucket], dependencies=[CAN_READ])
async def get_bill_aging(
    session: DatabaseSession,
    org_id: OrgId,
    as_of: Optional[date] = Query(None),
) -> list[BillAgingBucket]:
    return await service.bill_aging(session, org_id, as_of=as_of)


@router.post("/preview", response_model=BillPreviewResponse, dependencies=[CAN_READ])
async def preview_bill(
    payload: BillPreviewRequest,
    session: DatabaseSession,
    org_id: OrgId,
) -> BillPreviewResponse:
    return await service.preview_bill(session, org_id, payload)


@router.get("", response_model=PageResponse[BillResponse], dependencies=[CAN_READ])
async def list_bills(
    session: DatabaseSession,
    org_id: OrgId,
    vendor_id: Optional[uuid.UUID] = Query(None),
    asset_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None),
    due_before: Optional[date] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[BillResponse]:
    return await service.list_bills(
        session, org_id, vendor_id=vendor_id, asset_id=asset_id, status=status_, q=q, due_before=due_before,
        limit=limit, cursor=cursor, page=page,
    )


@router.post("", response_model=BillResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_bill(
    payload: BillCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    approvals: Approvals,
    response: Response,
) -> BillResponse:
    bill = await service.create_bill(session, org_id, user_id, payload, approvals=approvals)
    response.headers["ETag"] = f'"{bill.version}"'
    return bill


@router.get("/{bill_id}", response_model=BillResponse, dependencies=[CAN_READ])
async def get_bill(
    bill_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> BillResponse:
    bill = await service.get_bill(session, org_id, bill_id)
    response.headers["ETag"] = f'"{bill.version}"'
    return bill


@router.patch("/{bill_id}", response_model=BillResponse, dependencies=[CAN_WRITE])
async def update_bill(
    bill_id: uuid.UUID,
    payload: BillUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    approvals: Approvals,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BillResponse:
    bill = await service.update_bill(session, org_id, user_id, bill_id, payload, if_match, approvals=approvals)
    response.headers["ETag"] = f'"{bill.version}"'
    return bill


@router.post("/{bill_id}/submit", response_model=BillResponse, dependencies=[CAN_WRITE])
async def submit_bill(
    bill_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    approvals: Approvals,
    response: Response,
) -> BillResponse:
    bill = await service.submit_bill(session, org_id, user_id, bill_id, approvals=approvals)
    response.headers["ETag"] = f'"{bill.version}"'
    return bill


@router.post("/{bill_id}/decisions", response_model=BillResponse, dependencies=[CAN_APPROVE])
async def decide_bill(
    bill_id: uuid.UUID,
    payload: BillDecision,
    session: DatabaseSession,
    approvals: Approvals,
    response: Response,
) -> BillResponse:
    bill = await service.decide_bill(session, bill_id, payload, approvals)
    response.headers["ETag"] = f'"{bill.version}"'
    return bill


@router.post("/{bill_id}/void", response_model=BillResponse, dependencies=[CAN_WRITE])
async def void_bill(
    bill_id: uuid.UUID,
    payload: BillVoidRequest,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    approvals: Approvals,
    response: Response,
) -> BillResponse:
    bill = await service.void_bill(session, org_id, user_id, bill_id, reason=payload.reason, approvals=approvals)
    response.headers["ETag"] = f'"{bill.version}"'
    return bill
