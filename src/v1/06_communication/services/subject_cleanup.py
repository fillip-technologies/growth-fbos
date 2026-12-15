"""Internal subject impact & cleanup for Communication (notifications and inbox items)."""

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.notification import Delivery, DeliveryAttempt, InboxItem, Notification

SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "task": ("delivery.task", "task.task", "task"),
    "work_unit": ("delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project"),
    "lead": ("revenue.lead", "commercial.lead", "lead"),
    "client": ("revenue.client", "revenue.customer", "commercial.client", "commercial.customer", "client", "customer"),
}
_ALIAS_TO_GROUP: dict[str, tuple[str, ...]] = {
    alias: group for group in SUBJECT_ALIASES.values() for alias in group
}


def resolve_aliases(subject_type: str) -> tuple[str, ...]:
    return _ALIAS_TO_GROUP.get(subject_type.strip().lower(), (subject_type,))


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> dict[str, list[dict]]:
    aliases = resolve_aliases(subject_type)
    notif_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.organization_id == organization_id,
                    Notification.subject_type.in_(aliases),
                    Notification.subject_id == subject_id,
                )
            )
        ).scalar_one()
        or 0
    )
    deletes = [{"kind": "notifications", "label": "Notifications", "count": notif_count}] if notif_count > 0 else []
    return {"deletes": deletes, "unlinks": []}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> None:
    aliases = resolve_aliases(subject_type)
    notification_ids = (
        await session.execute(
            select(Notification.id).where(
                Notification.organization_id == organization_id,
                Notification.subject_type.in_(aliases),
                Notification.subject_id == subject_id,
            )
        )
    ).scalars().all()
    if not notification_ids:
        return

    delivery_ids = (
        await session.execute(select(Delivery.id).where(Delivery.notification_id.in_(notification_ids)))
    ).scalars().all()
    if delivery_ids:
        await session.execute(delete(DeliveryAttempt).where(DeliveryAttempt.delivery_id.in_(delivery_ids)))
        await session.execute(delete(Delivery).where(Delivery.id.in_(delivery_ids)))
    await session.execute(delete(InboxItem).where(InboxItem.notification_id.in_(notification_ids)))
    await session.execute(delete(Notification).where(Notification.id.in_(notification_ids)))
