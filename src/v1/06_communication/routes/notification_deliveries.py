from typing import Optional

from fastapi import APIRouter, Depends, Query

import services.delivery_log as service
from dependencies import DatabaseSession, OrgId, require_notification_manager
from schemas.deliveries import DeliveryPage

router = APIRouter(
    prefix="/notification-deliveries", tags=["notification-deliveries"], dependencies=[Depends(require_notification_manager)]
)


@router.get("", response_model=DeliveryPage)
async def list_notification_deliveries(
    session: DatabaseSession,
    org_id: OrgId,
    event_type: Optional[str] = Query(None, max_length=100),
    channel_type: Optional[str] = Query(None, max_length=50),
    status: Optional[str] = Query(None, max_length=50),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> DeliveryPage:
    """Who got what, on which channel, and how it went. A customer's email and phone are masked."""
    return await service.list_deliveries(
        session, org_id, event_type=event_type, channel_type=channel_type, status=status, limit=limit, offset=offset
    )
