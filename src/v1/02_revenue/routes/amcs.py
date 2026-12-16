from datetime import date
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.amc import (
    AmcCoverageResponse,
    AmcCoveredItemCreate,
    AmcCoveredItemResponse,
    AmcCoveredItemUpdate,
    AmcDeclineResponse,
    AmcRenewRequest,
    AmcResponse,
    AmcSummary,
    AmcUpdate,
    AmcUsageCreate,
    AmcUsageEntryResponse,
    AmcUsageResponse,
)
from schemas.common import PageResponse
from services import amc_renewals, amc_service, amc_usage

router = APIRouter(tags=["amc"])

CAN_READ = Depends(require_permission(permissions.AMC_READ))
CAN_WRITE = Depends(require_permission(permissions.AMC_WRITE))


@router.get("/amcs", response_model=PageResponse[AmcSummary], dependencies=[CAN_READ])
async def list_amcs(
    session: DatabaseSession,
    org_id: OrgId,
    client_id: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    plan_id: Optional[uuid.UUID] = Query(None),
    ending_within_days: Optional[int] = Query(None, ge=0, le=3650),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[AmcSummary]:
    """List customer AMCs with filters and search."""
    return await amc_service.list_amcs(
        session,
        org_id,
        client_id=client_id,
        status=status_filter,
        plan_id=plan_id,
        ending_within_days=ending_within_days,
        q=q,
        limit=limit,
        cursor=cursor,
    )


@router.get("/amcs/{amc_id}", response_model=AmcResponse, dependencies=[CAN_READ])
async def get_amc(
    amc_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> AmcResponse:
    """Get full details of one AMC."""
    amc = await amc_service.get_amc(session, org_id, amc_id)
    response.headers["ETag"] = f'"{amc.version}"'
    return amc


@router.patch("/amcs/{amc_id}", response_model=AmcResponse, dependencies=[CAN_WRITE])
async def update_amc(
    amc_id: uuid.UUID,
    payload: AmcUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> AmcResponse:
    """Edit an AMC's owner, custom fields, or (before invoicing) its start date and price."""
    amc = await amc_service.update_amc(session, org_id, amc_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{amc.version}"'
    return amc


@router.get("/amcs/{amc_id}/items", response_model=list[AmcCoveredItemResponse], dependencies=[CAN_READ])
async def list_amc_covered_items(
    amc_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    include_removed: bool = Query(False),
) -> list[AmcCoveredItemResponse]:
    """List devices, sites or items covered by an AMC."""
    return await amc_service.list_covered_items(session, org_id, amc_id, include_removed=include_removed)


@router.post(
    "/amcs/{amc_id}/items",
    response_model=AmcCoveredItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def add_amc_covered_item(
    amc_id: uuid.UUID,
    payload: AmcCoveredItemCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> AmcCoveredItemResponse:
    """Add a covered device, site or item to an AMC."""
    item = await amc_service.add_covered_item(session, org_id, amc_id, payload)
    await session.commit()
    return item


@router.patch("/amcs/{amc_id}/items/{item_id}", response_model=AmcCoveredItemResponse, dependencies=[CAN_WRITE])
async def update_amc_covered_item(
    amc_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: AmcCoveredItemUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> AmcCoveredItemResponse:
    """Edit a covered item or match a placeholder to an Inventory device."""
    item = await amc_service.update_covered_item(session, org_id, amc_id, item_id, payload)
    await session.commit()
    return item


@router.delete("/amcs/{amc_id}/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def remove_amc_covered_item(
    amc_id: uuid.UUID,
    item_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    """Mark a covered item as removed while keeping history."""
    await amc_service.remove_covered_item(session, org_id, amc_id, item_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/amc-declines", response_model=PageResponse[AmcDeclineResponse], dependencies=[CAN_READ])
async def list_amc_declines(
    session: DatabaseSession,
    org_id: OrgId,
    client_id: Optional[uuid.UUID] = Query(None),
    converted: Optional[bool] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[AmcDeclineResponse]:
    """List lines where customers declined an optional AMC."""
    return await amc_service.list_declines(
        session, org_id, client_id=client_id, converted=converted, limit=limit, cursor=cursor
    )


@router.get("/amcs/{amc_id}/usage", response_model=AmcUsageResponse, dependencies=[CAN_READ])
async def get_amc_usage(
    amc_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> AmcUsageResponse:
    """List current-period entitlement usage meters and recent usage entries for an AMC."""
    return await amc_usage.get_usage(session, org_id, amc_id)


@router.get("/amcs/{amc_id}/coverage", response_model=AmcCoverageResponse, dependencies=[CAN_READ])
async def get_amc_coverage(
    amc_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    kind: Optional[str] = Query(None),
    counted_by: Optional[str] = Query(None),
    on: Optional[date] = Query(None),
    priority: Optional[str] = Query(None),
) -> AmcCoverageResponse:
    """Check whether an AMC covers an entitlement kind on a given date and return its service level."""
    return await amc_usage.check_coverage(
        session, org_id, amc_id, kind=kind, counted_by=counted_by, on_date=on, priority=priority
    )


@router.post(
    "/amcs/{amc_id}/usage",
    response_model=AmcUsageEntryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def record_amc_usage(
    amc_id: uuid.UUID,
    payload: AmcUsageCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> AmcUsageEntryResponse:
    """Record manual usage against an AMC (over-limit usage with an overage price adds a planned billing line)."""
    entry = await amc_usage.record_manual_usage(session, org_id, amc_id, payload, user_id)
    await session.commit()
    return entry


@router.delete("/amcs/{amc_id}/usage/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_amc_usage(
    amc_id: uuid.UUID,
    entry_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    """Delete an unbilled manual usage entry."""
    await amc_usage.delete_manual_usage(session, org_id, amc_id, entry_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/amcs/{amc_id}/renew", response_model=AmcResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def renew_amc(
    amc_id: uuid.UUID,
    payload: AmcRenewRequest,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
) -> AmcResponse:
    """Renew an AMC into a new term, carrying over covered items and linking the previous/next contracts."""
    amc = await amc_renewals.renew_amc(session, org_id, amc_id, payload, user_id)
    await session.commit()
    response.headers["ETag"] = f'"{amc.version}"'
    return amc
