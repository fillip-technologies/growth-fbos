import uuid
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.notification import Delivery, Notification
from schemas.deliveries import DeliveryPage, DeliveryResponse
import services.masking as masking


def _to_response(delivery: Delivery, notification: Notification) -> DeliveryResponse:
    customer = delivery.recipient_type == "customer"
    address = delivery.address or ""
    return DeliveryResponse(
        id=delivery.id,
        notification_id=notification.id,
        event_type=notification.event_type,
        title=notification.title,
        action_url=notification.action_url,
        channel_type=delivery.channel_type,
        recipient_type=delivery.recipient_type,
        user_id=delivery.user_id,
        address=masking.mask_address(address) if customer and address else address,
        status=delivery.status,
        attempts=delivery.attempts,
        last_error=masking.mask_in_text(delivery.last_error, address) if customer else delivery.last_error,
        fallback_of_id=delivery.fallback_of_id,
        created_at=notification.created_at,
        sent_at=delivery.sent_at,
        delivered_at=delivery.delivered_at,
    )


async def list_deliveries(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    event_type: Optional[str],
    channel_type: Optional[str],
    status: Optional[str],
    limit: int,
    offset: int,
) -> DeliveryPage:
    """The delivery log, newest event first. Always the caller's organization."""
    query = (
        select(Delivery, Notification)
        .join(Notification, Notification.id == Delivery.notification_id)
        .where(Notification.organization_id == org_id)
    )
    if event_type:
        query = query.where(Notification.event_type == event_type)
    if channel_type:
        query = query.where(Delivery.channel_type == channel_type)
    if status:
        query = query.where(Delivery.status == status)
    rows = (
        await session.execute(
            query.order_by(Notification.created_at.desc(), Delivery.id).limit(limit + 1).offset(offset)
        )
    ).all()
    # How many match the filters, for numbered pages.
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    return DeliveryPage(
        data=[_to_response(d, n) for d, n in rows[:limit]], has_more=len(rows) > limit, limit=limit, offset=offset,
        total=total,
    )
