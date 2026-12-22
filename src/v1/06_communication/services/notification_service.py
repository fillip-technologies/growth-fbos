import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import services.notification_settings as notification_settings
import services.preferences_service as preferences_service
from models.notification import Delivery, InboxItem, Notification
from schemas.notifications import NotificationCreate, NotificationCreated
from services.identity_client import IdentityClient

# Why a whole event went out on no channel, as the delivery log shows it.
SKIP_EVENT_OFF = "event off"
SKIP_NO_CHANNELS = "no channels chosen"
SKIP_NO_RECIPIENTS = "no recipients to send to"

IN_APP = "in_app"
ADMINS_ROLE = "admins"  # resolved here, from identity; producers never send it
# Customer channels with a known address field. Another channel type is left to its sender.
_CUSTOMER_ADDRESS_FIELD = {"email": "email", "sms": "phone", "whatsapp": "phone"}


def skip_reason(
    setting: notification_settings.EffectiveSetting, data: NotificationCreate, staff_ids: list[uuid.UUID]
) -> Optional[str]:
    """Why this event goes out on no channel at all, or None when something can be sent."""
    if not setting.enabled:
        return SKIP_EVENT_OFF
    if not (setting.staff_channels or setting.customer_channels):
        return SKIP_NO_CHANNELS
    reaches_staff = bool(setting.staff_channels and staff_ids)
    reaches_customer = bool(setting.customer_channels and data.customer)
    if not (reaches_staff or reaches_customer):
        return SKIP_NO_RECIPIENTS
    return None


async def create_notification(
    session: AsyncSession, data: NotificationCreate, identity: Optional[IdentityClient] = None
) -> tuple[NotificationCreated, bool]:
    """
    Records the event, then follows the organization's setting for it: for each channel it
    turns on, one delivery for each staff recipient who has not switched that channel off (a locked
    event ignores their choice) and, for customer channels, one for the customer. In-app deliveries
    also put an item in the user's inbox. Returns the result and whether it was newly created
    (False when `source_event_id` was seen before).
    """
    if data.source_event_id:
        existing = await _find_by_source_event(session, data)
        if existing is not None:
            return existing, False

    setting = await notification_settings.effective_setting(session, data.organization_id, data.event_type)
    staff_ids = data.staff_user_ids(setting.recipients)
    if setting.enabled and setting.staff_channels and ADMINS_ROLE in setting.recipients and identity is not None:
        # Producers never name admins: identity does. A failure raises, so the producer sends it again.
        admins = [uid for uid in await identity.admin_ids(data.organization_id) if uid != data.actor_user_id]
        staff_ids = list(dict.fromkeys([*staff_ids, *admins]))
    reason = skip_reason(setting, data, staff_ids)
    subject_type = data.subject.type if data.subject else None
    subject_id = data.subject.id if data.subject else None
    notification = Notification(
        organization_id=data.organization_id,
        source_event_id=data.source_event_id,
        event_type=data.event_type,
        subject_type=subject_type,
        subject_id=subject_id,
        title=data.title,
        body=data.body,
        action_url=data.action_url,
        urgency=data.urgency,
        data=data.data or None,
        customer=data.customer.model_dump(mode="json", exclude_none=True) if data.customer else None,
        skipped_reason=reason,
    )
    session.add(notification)
    await session.flush()
    if reason:
        return NotificationCreated(id=notification.id, recipients=0, deliveries=0, skipped_reason=reason), True

    inbox_count, deliveries = 0, []
    for channel in setting.staff_channels:
        recipients = await preferences_service.filter_enabled_recipients(
            session,
            org_id=data.organization_id,
            user_ids=staff_ids,
            event_type=data.event_type,
            channel_type=channel,
            event_category=data.event_category,
            locked=setting.locked,
        )
        if channel == IN_APP:
            inbox_count = len(recipients)
            session.add_all(_inbox_item(notification, data, user_id) for user_id in recipients)
        deliveries.extend(_staff_delivery(notification, channel, user_id) for user_id in recipients)
    if data.customer:
        deliveries.extend(
            _customer_delivery(notification, channel, data)
            for channel in setting.customer_channels
            if channel != IN_APP  # a customer has no inbox
        )
    session.add_all(deliveries)
    await session.flush()
    return NotificationCreated(id=notification.id, recipients=inbox_count, deliveries=len(deliveries)), True


def _inbox_item(notification: Notification, data: NotificationCreate, user_id: uuid.UUID) -> InboxItem:
    return InboxItem(
        user_id=user_id,
        notification_id=notification.id,
        title=data.title,
        body=data.body,
        action_url=data.action_url,
        subject_type=notification.subject_type,
        subject_id=notification.subject_id,
        event_type=data.event_type,
        urgency=data.urgency,
    )


def _staff_delivery(notification: Notification, channel: str, user_id: uuid.UUID) -> Delivery:
    if channel == IN_APP:
        now = datetime.now(timezone.utc)
        # The inbox item is the message: it is delivered the moment it exists.
        return Delivery(
            notification_id=notification.id, user_id=user_id, recipient_type="user", address=str(user_id),
            channel_type=IN_APP, status="delivered", sent_at=now, delivered_at=now,
        )
    # The address (email, phone, ...) is looked up when the channel worker sends it.
    return Delivery(
        notification_id=notification.id, user_id=user_id, recipient_type="user", address="",
        channel_type=channel, status="pending",
    )


def _customer_delivery(notification: Notification, channel: str, data: NotificationCreate) -> Delivery:
    field = _CUSTOMER_ADDRESS_FIELD.get(channel)
    address = getattr(data.customer, field, None) if field else None
    if field and not address:
        return Delivery(
            notification_id=notification.id, recipient_type="customer", address="", channel_type=channel,
            status="skipped", last_error=f"No {field} address for the customer",
        )
    return Delivery(
        notification_id=notification.id, recipient_type="customer", address=address or "",
        channel_type=channel, status="pending",
    )


async def _find_by_source_event(session: AsyncSession, data: NotificationCreate) -> NotificationCreated | None:
    res = await session.execute(
        select(Notification.id, Notification.skipped_reason).where(
            Notification.organization_id == data.organization_id,
            Notification.source_event_id == data.source_event_id,
        )
    )
    row = res.first()
    if row is None:
        return None
    notification_id, reason = row
    inbox = await session.scalar(select(func.count(InboxItem.id)).where(InboxItem.notification_id == notification_id))
    sent = await session.scalar(select(func.count(Delivery.id)).where(Delivery.notification_id == notification_id))
    return NotificationCreated(id=notification_id, recipients=inbox or 0, deliveries=sent or 0, skipped_reason=reason)


def webhook_payload(data: NotificationCreate, notification_id) -> dict:
    """What a webhook subscriber receives for a notification event."""
    subject = data.subject
    return {
        "notification_id": str(notification_id),
        "title": data.title,
        "subject": {"type": subject.type, "id": str(subject.id)} if subject and subject.id else None,
    }
