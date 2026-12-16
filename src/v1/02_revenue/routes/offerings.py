import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, status

from dependencies import DatabaseSession, OrgId, require_permission
import permissions
from schemas.common import PageResponse
from schemas.offering import OfferingAmcOptionsUpdate, OfferingCreate, OfferingResponse, OfferingUpdate
from services.amc_plans import AmcPlanService
from services.offering_service import OfferingService

router = APIRouter(prefix="/offerings", tags=["offerings"])

CAN_READ = Depends(require_permission("revenue.offering.read"))
CAN_WRITE = Depends(require_permission("revenue.offering.write"))
CAN_MANAGE_AMC = Depends(require_permission(permissions.AMC_PLAN_MANAGE))


@router.get(
    "", response_model=PageResponse[OfferingResponse],
    dependencies=[CAN_READ],
)
async def list_offerings(
    session: DatabaseSession,
    org_id: OrgId,
    vertical_id: Optional[uuid.UUID] = Query(None, description="Filter by vertical id"),
    status: Optional[str] = Query(None, description="Filter by status: active, deprecated"),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
) -> PageResponse[OfferingResponse]:
    """List service offerings catalog with cursor pagination."""
    return await OfferingService.list_offerings(
        session=session,
        org_id=org_id,
        vertical_id=vertical_id,
        status=status,
        limit=limit,
        cursor=cursor,
    )


@router.post(
    "", response_model=OfferingResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_offering(
    payload: OfferingCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> OfferingResponse:
    """Create a new service catalog offering."""
    offering = await OfferingService.create_offering(
        session=session,
        org_id=org_id,
        payload=payload,
    )
    await session.commit()
    return offering


@router.get(
    "/{offering_id}",
    response_model=OfferingResponse,
    dependencies=[CAN_READ],
)
async def get_offering(offering_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> OfferingResponse:
    """Retrieve one offering."""
    return await OfferingService.get_offering(session=session, offering_id=offering_id, org_id=org_id)


@router.patch(
    "/{offering_id}",
    response_model=OfferingResponse,
    dependencies=[CAN_WRITE],
)
async def update_offering(
    offering_id: uuid.UUID,
    payload: OfferingUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> OfferingResponse:
    """Change what a won contract for this offering is delivered as (`fulfilment`)."""
    offering = await OfferingService.update_offering(session, offering_id, org_id, payload)
    await session.commit()
    return offering


@router.put(
    "/{offering_id}/amc-options",
    response_model=OfferingResponse,
    dependencies=[CAN_MANAGE_AMC],
)
async def set_offering_amc_options(
    offering_id: uuid.UUID,
    payload: OfferingAmcOptionsUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> OfferingResponse:
    """Configure AMC requirement and offered AMC plans for a non-AMC offering."""
    await AmcPlanService.set_offering_amc_options(
        session=session, org_id=org_id, offering_id=offering_id, payload=payload
    )
    await session.commit()
    return await OfferingService.get_offering(session=session, offering_id=offering_id, org_id=org_id)
