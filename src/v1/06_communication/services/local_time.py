"""
Company local time conversion for announcements (mirrors People's services/local_time.py).

`publish_at` and `ends_at` are stored in UTC. A date-time sent without an offset is interpreted
in the organization's time zone from Identity's /internal/organizations; one with an offset is
respected and converted to UTC.
"""

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import settings
from exceptions import CommunicationServiceError
from services.identity_client import IdentityClient

logger = logging.getLogger("communication.local_time")

_cache: dict[uuid.UUID, str] = {}
_cached_at = 0.0


def zone_named(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or settings.default_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown time zone %r: using %s", name, settings.default_timezone)
        return ZoneInfo(settings.default_timezone)


async def organization_zone(identity: IdentityClient, organization_id: uuid.UUID) -> ZoneInfo:
    """The organization's time zone, cached briefly; falls back to `settings.default_timezone`."""
    global _cached_at
    if organization_id not in _cache or time.monotonic() - _cached_at > settings.timezone_cache_seconds:
        try:
            _cache.update(await identity.organization_timezones())
            _cached_at = time.monotonic()
        except (CommunicationServiceError, KeyError, ValueError, TypeError) as exc:
            logger.warning("Organization time zones not read from identity (%s): using %s", exc, settings.default_timezone)
    return zone_named(_cache.get(organization_id))


def clear_cache() -> None:
    global _cached_at
    _cache.clear()
    _cached_at = 0.0


def to_utc(moment: datetime, zone: ZoneInfo) -> datetime:
    """Convert a moment to UTC; a naive datetime is treated as local time in `zone`."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(timezone.utc)


def as_utc(moment: Optional[datetime]) -> Optional[datetime]:
    """Attach UTC to naive datetimes returned by MySQL/SQLite so JSON always carries an offset."""
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)
