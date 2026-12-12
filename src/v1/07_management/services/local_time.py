"""
Organization local time helpers backed by Identity's `/internal/organizations`.

Moments are stored in UTC; formal minutes PDFs, notification bodies, email subjects,
and series recurrence rules use the organization's configured IANA time zone (falling back
to `settings.default_timezone` with a warning when Identity cannot answer).
"""

import logging
import time
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import uuid

from config import settings
from exceptions import ManagementServiceError
from services.identity_client import IdentityClient

logger = logging.getLogger("management.local_time")

_cache: dict[uuid.UUID, str] = {}
_cached_at = 0.0


def zone_named(name: Optional[str]) -> ZoneInfo:
    if not name:
        return ZoneInfo(settings.default_timezone)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown time zone %r: using %s", name, settings.default_timezone)
        return ZoneInfo(settings.default_timezone)


async def organization_zone(identity: IdentityClient, organization_id: uuid.UUID) -> ZoneInfo:
    """Return the organization's IANA time zone, falling back to `settings.default_timezone` on failure."""
    global _cached_at
    if organization_id not in _cache or time.monotonic() - _cached_at > settings.timezone_cache_seconds:
        try:
            _cache.update(await identity.organization_timezones())
            _cached_at = time.monotonic()
        except ManagementServiceError as exc:
            logger.warning(
                "Organization time zone lookup failed for %s (%s): using %s",
                organization_id,
                exc.detail,
                settings.default_timezone,
            )
    raw = _cache.get(organization_id)
    if not raw:
        logger.warning("Organization %s time zone missing from Identity: using %s", organization_id, settings.default_timezone)
        return ZoneInfo(settings.default_timezone)
    return zone_named(raw)


def clear_cache() -> None:
    global _cached_at
    _cache.clear()
    _cached_at = 0.0


def format_zone_label(local_dt: datetime, zone: ZoneInfo) -> str:
    label = local_dt.tzname()
    if label and not label.startswith(("+", "-")):
        return label
    return zone.key or str(zone)


def to_local(moment: datetime, zone: ZoneInfo) -> datetime:
    utc = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    return utc.astimezone(zone)
