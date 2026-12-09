"""
An organization's local time, for attendance (gap plan R9).

Clock-in and clock-out moments are kept in UTC. The day a moment belongs to (`work_date`) and
whether someone was late or worked overtime are worked out in the organization's time zone, which
identity keeps on the organization; the shift's start and end are local times. A moment sent without
a zone is taken as the organization's local time (a manager typing 09:30); one with a zone is
converted.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import uuid

from config import settings
from exceptions import PeopleServiceError
from services.identity_client import IdentityClient

logger = logging.getLogger("people.local_time")

_cache: dict[uuid.UUID, str] = {}
_cached_at = 0.0


def zone_named(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or settings.default_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown time zone %r: using %s", name, settings.default_timezone)
        return ZoneInfo(settings.default_timezone)


async def organization_zone(identity: IdentityClient, organization_id: uuid.UUID) -> ZoneInfo:
    """The organization's zone, asked of identity at most every few minutes; the default when it can't answer."""
    global _cached_at
    if organization_id not in _cache or time.monotonic() - _cached_at > settings.timezone_cache_seconds:
        try:
            _cache.update(await identity.organization_timezones())
            _cached_at = time.monotonic()
        except (PeopleServiceError, KeyError, ValueError, TypeError) as exc:
            logger.warning("Organization time zones not read from identity (%s): using %s", exc, settings.default_timezone)
    return zone_named(_cache.get(organization_id))


def clear_cache() -> None:
    global _cached_at
    _cache.clear()
    _cached_at = 0.0


def to_utc(moment: datetime, zone: ZoneInfo) -> datetime:
    """A moment in UTC; one without a zone is the organization's local time."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(timezone.utc)


def local_wall_time(moment_utc: datetime, zone: ZoneInfo) -> datetime:
    """The organization's wall-clock time at that moment, without a zone (to compare with shift times)."""
    if moment_utc.tzinfo is None:
        moment_utc = moment_utc.replace(tzinfo=timezone.utc)  # stored moments are UTC
    return moment_utc.astimezone(zone).replace(tzinfo=None)
