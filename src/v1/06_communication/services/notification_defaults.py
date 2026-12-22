"""
An organization's notification defaults, set on the Channels page rather than in the server's env:
the phone country code. Also whether this server sends to outside channels at all, which stays a
per-server switch (`CHANNEL_WORKER_INTERVAL_SECONDS`): every environment shares one database, so a
setting stored there would make every developer's machine send the same messages again.
"""

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.notification import NotificationDefaults
from schemas.notification_defaults import NotificationDefaultsResponse, NotificationDefaultsUpdate
from services.phone import DEFAULT_COUNTRY_CODE


async def phone_country_code(session: AsyncSession, org_id: uuid.UUID) -> str:
    row = await session.get(NotificationDefaults, org_id)
    return row.phone_country_code if row is not None else DEFAULT_COUNTRY_CODE


def _response(row: Optional[NotificationDefaults]) -> NotificationDefaultsResponse:
    return NotificationDefaultsResponse(
        phone_country_code=row.phone_country_code if row is not None else DEFAULT_COUNTRY_CODE,
        sending_enabled=settings.channel_worker_interval_seconds > 0,
        updated_by=row.updated_by if row is not None else None,
        updated_at=row.updated_at if row is not None else None,
    )


async def get_defaults(session: AsyncSession, org_id: uuid.UUID) -> NotificationDefaultsResponse:
    return _response(await session.get(NotificationDefaults, org_id))


async def save_defaults(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, data: NotificationDefaultsUpdate
) -> tuple[str, NotificationDefaultsResponse]:
    """Saves the defaults; returns the country code before the change (for the audit entry) and the new state."""
    row = await session.get(NotificationDefaults, org_id)
    before = row.phone_country_code if row is not None else DEFAULT_COUNTRY_CODE
    if row is None:
        row = NotificationDefaults(organization_id=org_id)
        session.add(row)
    row.phone_country_code = data.phone_country_code
    row.updated_by = user_id
    row.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return before, _response(row)
