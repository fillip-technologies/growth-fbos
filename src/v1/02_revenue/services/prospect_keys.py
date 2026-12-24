"""
Each company's own Apollo, OpenCorporates and Companies House keys, and its monthly limits.

A key is read here and nowhere else (never cached: every use reads the row again, so a changed or removed
key takes effect at once and one company's key can never be served to another). It is never logged,
audited, returned or put in an error. Callers read the key and end their transaction before they ask the
provider anything.
"""

from typing import Callable, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import EncryptionUnavailableError, InvalidFilterError, KeyCheckNotAvailableError, ProviderKeyNotSavedError
from models.prospect import ProspectProviderKey
from schemas.prospect_keys import KEY_PROVIDERS, KeyCheckResult, KeyResponse, KeyUpdate
from services import prospect_credits as credits
from services.apollo_client import (
    ApolloAuthError,
    ApolloClient,
    ApolloError,
    ApolloRateLimitError,
)
from services.audit_client import audit_client
from services.company_sources import CompaniesHouseConnector, SourceAuthError, SourceError, SourceRateLimited
from services.crypto import decrypt_key, encrypt_key
from services.identity_client import Actor

MIN_KEY_LENGTH = 8
MAX_KEY_LENGTH = 500
APOLLO = "apollo"
OPENCORPORATES = "opencorporates"
COMPANIES_HOUSE = "companies_house"
# Providers that have a monthly limit a company can set.
LIMITED = (APOLLO, OPENCORPORATES)


class InvalidKeyError(InvalidFilterError):
    """422: the key is not a plausible key. Says so without repeating it."""

    def __init__(self) -> None:
        super().__init__(
            f"The key must be {MIN_KEY_LENGTH} to {MAX_KEY_LENGTH} characters of visible text, with no spaces, and nothing else."
        )


def clean_key(raw: str) -> str:
    """The key trimmed; InvalidKeyError (which never repeats it) when too short, too long or not plain visible ASCII."""
    key = raw.strip()
    if len(key) < MIN_KEY_LENGTH or len(key) > MAX_KEY_LENGTH or not all(33 <= ord(ch) <= 126 for ch in key):
        raise InvalidKeyError()
    return key


def default_monthly_limit(provider: str) -> Optional[int]:
    if provider == APOLLO:
        return settings.apollo_default_monthly_credit_limit
    if provider == OPENCORPORATES:
        return settings.opencorporates_default_monthly_call_limit
    return None


async def _row(session: AsyncSession, org_id: uuid.UUID, provider: str, *, lock: bool = False) -> Optional[ProspectProviderKey]:
    query = select(ProspectProviderKey).where(
        ProspectProviderKey.organization_id == org_id, ProspectProviderKey.provider == provider
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalars().first()


def _read(row: Optional[ProspectProviderKey]) -> tuple[Optional[str], bool]:
    """(the usable key or None, whether a saved key can no longer be read)."""
    if row is None or row.key_encrypted is None:
        return None, False
    try:
        key = decrypt_key(row.organization_id, row.provider, row.key_encrypted)
    except EncryptionUnavailableError:
        return None, True
    return key, key is None


def _response(provider: str, row: Optional[ProspectProviderKey]) -> KeyResponse:
    key, needs_reentry = _read(row)
    return KeyResponse(
        provider=provider, configured=key is not None, last4=row.last4 if row else None,
        monthly_limit=(row.monthly_limit if row and row.monthly_limit is not None else default_monthly_limit(provider)),
        needs_reentry=needs_reentry, updated_by=row.updated_by if row else None, updated_at=row.updated_at if row else None,
    )


async def list_keys(session: AsyncSession, org_id: uuid.UUID) -> list[KeyResponse]:
    rows = {
        row.provider: row
        for row in (
            await session.execute(select(ProspectProviderKey).where(ProspectProviderKey.organization_id == org_id))
        ).scalars()
    }
    return [_response(provider, rows.get(provider)) for provider in KEY_PROVIDERS]


async def get_key(session: AsyncSession, org_id: uuid.UUID, provider: str) -> Optional[str]:
    """This company's usable key for the provider, or None (not saved, or it can no longer be read)."""
    return _read(await _row(session, org_id, provider))[0]


async def get_keys(session: AsyncSession, org_id: uuid.UUID) -> dict[str, str]:
    """Every usable key of this company, by provider."""
    found = {}
    for row in (
        await session.execute(select(ProspectProviderKey).where(ProspectProviderKey.organization_id == org_id))
    ).scalars():
        key, _ = _read(row)
        if key is not None:
            found[row.provider] = key
    return found


async def put_key(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, provider: str, payload: KeyUpdate
) -> tuple[KeyResponse, Optional[str]]:
    """
    Saves the key and/or the limit; returns the item and the last 4 the saved key had before. It must be the first
    thing done in the request's transaction: the company's lock row is taken first (see prospect_credits.lock_admin),
    so simultaneous first saves wait for each other instead of deadlocking. The caller commits, then calls `record_change`.
    """
    await credits.lock_admin(session, org_id)
    if payload.monthly_limit is not None and provider not in LIMITED:
        raise InvalidFilterError(f"{provider} has no monthly limit.")
    key = clean_key(payload.key) if payload.key is not None else None
    sealed = encrypt_key(org_id, provider, key) if key is not None else None  # 503 here when the server cannot encrypt
    row = await _row(session, org_id, provider, lock=True)
    if row is None:
        row = ProspectProviderKey(organization_id=org_id, provider=provider)
        session.add(row)
    before = row.last4
    if sealed is not None:
        row.key_encrypted, row.last4 = sealed, key[-4:]
    if payload.monthly_limit is not None:
        row.monthly_limit = payload.monthly_limit
    row.updated_by = actor.user_id
    await session.flush()
    return _response(provider, row), before


async def delete_key(session: AsyncSession, org_id: uuid.UUID, actor: Actor, provider: str) -> Optional[str]:
    """Removes the saved key (the limit stays). Returns the old last4 for the audit entry."""
    await credits.lock_admin(session, org_id)
    row = await _row(session, org_id, provider, lock=True)
    if row is None or row.key_encrypted is None:
        return None
    old = row.last4
    row.key_encrypted, row.last4, row.updated_by = None, None, actor.user_id
    await session.flush()
    return old


def record_change(org_id: uuid.UUID, actor: Actor, provider: str, event: str, old_last4: Optional[str], new_last4: Optional[str]) -> None:
    """The audit entry of a key change: who, which provider, and the last 4 only (never the key)."""
    audit_client.record(
        org_id, category="data", event_type=event, action="update", subject_type="prospect_provider_key",
        subject_label=provider, actor_id=actor.user_id, actor_name=actor.name,
        changes=[("last4", old_last4, new_last4)],
    )


async def check_key(
    session: AsyncSession,
    org_id: uuid.UUID,
    provider: str,
    make_apollo: Callable[[str], ApolloClient],
    make_companies_house: Callable[[str], CompaniesHouseConnector],
) -> KeyCheckResult:
    """
    Asks the provider whether this company's saved key is accepted, with a call documented as free.
    Apollo uses POST /api/v1/usage_stats/api_usage_stats (0 credits) and Companies House (free API)
    uses GET /search/companies?q=company&items_per_page=1. OpenCorporates' account_status is not
    documented as free of its call limit, so for it KeyCheckNotAvailableError is raised and nothing
    is asked. The transaction ends before the provider is asked.
    """
    if provider not in (APOLLO, COMPANIES_HOUSE):
        raise KeyCheckNotAvailableError(provider)
    key = await get_key(session, org_id, provider)
    await session.rollback()
    if key is None:
        raise ProviderKeyNotSavedError(provider)
    if provider == COMPANIES_HOUSE:
        try:
            await make_companies_house(key).check_key()
        except SourceAuthError:
            return KeyCheckResult(status="refused")
        except SourceRateLimited:
            return KeyCheckResult(status="rate_limited")
        except SourceError:
            return KeyCheckResult(status="unavailable")
        return KeyCheckResult(status="ok")
    try:
        await make_apollo(key).check_key()
    except ApolloAuthError:
        return KeyCheckResult(status="refused")
    except ApolloRateLimitError:
        return KeyCheckResult(status="rate_limited")
    except ApolloError:
        return KeyCheckResult(status="unavailable")
    return KeyCheckResult(status="ok")
