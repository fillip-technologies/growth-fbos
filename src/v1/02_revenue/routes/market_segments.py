import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query, status

import permissions
from dependencies import DatabaseSession, OrgId, require_any_permission, require_permission
from schemas.market_segment import (
    MarketSegmentCreate,
    MarketSegmentResponse,
    MarketSegmentSummaryResponse,
    MarketSegmentUpdate,
)
import services.market_segment_service as service

router = APIRouter(prefix="/market-segments", tags=["market-segments"])

CAN_READ = Depends(require_any_permission(permissions.CLIENT_READ, permissions.LEAD_READ))
CAN_MANAGE = Depends(require_permission(permissions.MARKET_SEGMENT_MANAGE))
CAN_READ_SUMMARY = Depends(require_permission(permissions.SUMMARY_READ))


@router.get("/summary", response_model=MarketSegmentSummaryResponse, dependencies=[CAN_READ_SUMMARY])
async def get_market_segment_summary(
    session: DatabaseSession,
    org_id: OrgId,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
) -> MarketSegmentSummaryResponse:
    """Customer, key account, open lead, pipeline, and won/lost counts per market segment."""
    return await service.segment_summary(session, org_id, from_date, to_date)


@router.get("", response_model=list[MarketSegmentResponse], dependencies=[CAN_READ])
async def list_market_segments(
    session: DatabaseSession,
    org_id: OrgId,
    include_archived: bool = Query(False),
) -> list[MarketSegmentResponse]:
    return await service.list_segments(session, org_id, include_archived=include_archived)


@router.post("", response_model=MarketSegmentResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_market_segment(
    payload: MarketSegmentCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> MarketSegmentResponse:
    segment = await service.create_segment(session, org_id, payload)
    await session.commit()
    return segment


@router.patch("/{segment_id}", response_model=MarketSegmentResponse, dependencies=[CAN_MANAGE])
async def update_market_segment(
    segment_id: uuid.UUID,
    payload: MarketSegmentUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> MarketSegmentResponse:
    segment = await service.update_segment(session, org_id, segment_id, payload)
    await session.commit()
    return segment
