"""
The organization's fiscal year start, from identity (the one source every service reads).

Identity's `/internal/organizations` is read for all organizations at once and reused for
`settings.fiscal_year_cache_seconds`. When identity cannot answer, the last value read is kept;
with none, 1 April (the Indian year, and identity's own default) is used and a warning logged, so
posting never fails on this lookup. Same rules as revenue's services/org_fiscal.py.
"""

import logging
import time
from typing import Optional
import uuid

from config import settings
from exceptions import AuthServiceUnavailableError
from finance import policies
from finance.fiscal import from_day_month
from finance.tax.config_schema import RegimeData
from services.identity_client import IdentityClient

logger = logging.getLogger("finance.org_fiscal")

DEFAULT_FISCAL_YEAR_START = "04-01"  # MM-DD

_identity: Optional[IdentityClient] = None
_cache: dict[uuid.UUID, str] = {}  # organization → MM-DD
_cached_at = 0.0


def start(identity: IdentityClient) -> None:
    global _identity
    _identity = identity


def stop() -> None:
    global _identity
    _identity = None
    clear_cache()


def clear_cache() -> None:
    global _cached_at
    _cache.clear()
    _cached_at = 0.0


async def company_fiscal_year_start(organization_id: uuid.UUID) -> Optional[str]:
    """The organization's own fiscal year start (MM-DD) as identity has it; None when it has none."""
    global _cached_at
    stale = time.monotonic() - _cached_at > settings.fiscal_year_cache_seconds
    if _identity is not None and (stale or organization_id not in _cache):
        try:
            starts = await _identity.organization_fiscal_year_starts()
        except AuthServiceUnavailableError:
            logger.warning("Fiscal year lookup failed for organization %s: using the last known or 1 April", organization_id)
        else:
            _cache.clear()
            _cache.update({org: converted for org, raw in starts.items() if (converted := from_day_month(raw))})
            _cached_at = time.monotonic()
    found = _cache.get(organization_id)
    if found is None and _identity is not None:
        logger.warning("Organization %s has no fiscal year start from identity", organization_id)
    return found


async def fiscal_year_start(organization_id: uuid.UUID) -> str:
    """The organization's fiscal year start as MM-DD (the books' year); 1 April when identity has none."""
    return await company_fiscal_year_start(organization_id) or DEFAULT_FISCAL_YEAR_START


async def document_fiscal_year_start(organization_id: uuid.UUID, regime: Optional[RegimeData]) -> str:
    """The fiscal year start (MM-DD) billing documents are numbered and dated by: the company's own,
    else the tax regime's, else the calendar year (as the CRM did before billing moved here)."""
    return policies.fiscal_year_start(await company_fiscal_year_start(organization_id), regime)
