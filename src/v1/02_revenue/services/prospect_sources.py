"""Per-organization settings of each prospect source: on or off, countries, filters, run size, typed cost."""

from dataclasses import dataclass
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import InvalidFilterError
from models.prospect import ProspectSourceSetting
from schemas.prospect_runs import SOURCE_NAMES, SourceSettingResponse, SourceSettingUpdate
from services import prospect_credits as credits
from services.company_sources import ONLY_COUNTRY
from services.prospect_rules import normalize_country

DEFAULT_MAX_NEW_PER_RUN = 200


@dataclass(frozen=True)
class SourceFilters:
    """What a run reads from the settings (all defaults when the organization never saved any)."""

    source: str
    enabled: bool = False
    countries: tuple[str, ...] = ()
    regions: tuple[str, ...] = ()
    industry_keywords: tuple[str, ...] = ()
    industry_codes: tuple[str, ...] = ()
    tlds: tuple[str, ...] = ()
    max_new_per_run: int = DEFAULT_MAX_NEW_PER_RUN

    @classmethod
    def of(cls, source: str, row: Optional[ProspectSourceSetting]) -> "SourceFilters":
        if row is None:
            return cls(source=source)
        return cls(
            source=source, enabled=bool(row.enabled), countries=tuple(row.countries or ()),
            regions=tuple(row.regions or ()), industry_keywords=tuple(row.industry_keywords or ()),
            industry_codes=tuple(row.industry_codes or ()), tlds=tuple(row.tlds or ()),
            max_new_per_run=row.max_new_per_run or DEFAULT_MAX_NEW_PER_RUN,
        )


def _response(source: str, row: Optional[ProspectSourceSetting]) -> SourceSettingResponse:
    if row is None:
        return SourceSettingResponse(source=source)
    return SourceSettingResponse(
        source=source, enabled=bool(row.enabled), countries=list(row.countries or []), regions=list(row.regions or []),
        industry_keywords=list(row.industry_keywords or []), industry_codes=list(row.industry_codes or []),
        tlds=list(row.tlds or []), max_new_per_run=row.max_new_per_run,
        monthly_cost=float(row.monthly_cost) if row.monthly_cost is not None else None, cost_currency=row.cost_currency,
        updated_by=row.updated_by, updated_at=row.updated_at,
    )


async def _rows(session: AsyncSession, org_id: uuid.UUID) -> dict[str, ProspectSourceSetting]:
    found = (
        await session.execute(select(ProspectSourceSetting).where(ProspectSourceSetting.organization_id == org_id))
    ).scalars()
    return {row.source: row for row in found}


async def list_sources(session: AsyncSession, org_id: uuid.UUID) -> list[SourceSettingResponse]:
    rows = await _rows(session, org_id)
    return [_response(source, rows.get(source)) for source in SOURCE_NAMES]


async def load_filters(session: AsyncSession, org_id: uuid.UUID, source: str) -> SourceFilters:
    row = (
        await session.execute(
            select(ProspectSourceSetting).where(
                ProspectSourceSetting.organization_id == org_id, ProspectSourceSetting.source == source
            )
        )
    ).scalars().first()
    return SourceFilters.of(source, row)


async def enabled_sources(session: AsyncSession, org_id: uuid.UUID) -> list[SourceFilters]:
    rows = await _rows(session, org_id)
    return [SourceFilters.of(source, rows[source]) for source in SOURCE_NAMES if source in rows and rows[source].enabled]


def _clean_words(values: list[str]) -> list[str]:
    seen: dict[str, str] = {}
    for value in values:
        text = " ".join(value.split())
        if text:
            seen.setdefault(text.casefold(), text)
    return list(seen.values())


def _clean_countries(values: list[str]) -> list[str]:
    return list(dict.fromkeys(code for code in (normalize_country(value) for value in values) if code))


def _clean_tlds(values: list[str]) -> list[str]:
    cleaned = [value.strip().lower().lstrip(".") for value in values]
    for tld in cleaned:
        if tld and not all(part.isalnum() and part.isascii() for part in tld.split(".")):
            raise InvalidFilterError(f"'{tld}' is not a domain ending like in or co.uk.")
    return list(dict.fromkeys(tld for tld in cleaned if tld))


def require_supported_countries(source: str, countries: list[str]) -> None:
    """422 when a registry that covers one country only is given another."""
    only = ONLY_COUNTRY.get(source)
    wrong = [country for country in countries if only is not None and country != only]
    if wrong:
        raise InvalidFilterError(f"{source} covers {only} only; remove {', '.join(wrong)}.")


async def put_source(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, source: str, payload: SourceSettingUpdate
) -> SourceSettingResponse:
    """Replaces the source's settings. The caller commits."""
    if source == "apollo" and payload.enabled:
        raise InvalidFilterError("Apollo has no daily run: only its monthly cost can be saved.")
    if (payload.monthly_cost is None) != (payload.cost_currency is None):
        raise InvalidFilterError("monthly_cost and cost_currency go together.")
    countries = _clean_countries(payload.countries)
    require_supported_countries(source, countries)
    await credits.lock_admin(session, org_id)
    values = dict(
        enabled=payload.enabled, countries=countries, regions=_clean_words(payload.regions),
        industry_keywords=_clean_words(payload.industry_keywords), industry_codes=_clean_words(payload.industry_codes),
        tlds=_clean_tlds(payload.tlds), max_new_per_run=payload.max_new_per_run, monthly_cost=payload.monthly_cost,
        cost_currency=payload.cost_currency.upper() if payload.cost_currency else None, updated_by=user_id,
    )
    row = (
        await session.execute(
            select(ProspectSourceSetting).where(
                ProspectSourceSetting.organization_id == org_id, ProspectSourceSetting.source == source
            )
        )
    ).scalars().first()
    if row is None:
        row = ProspectSourceSetting(organization_id=org_id, source=source, **values)
        try:
            async with session.begin_nested():
                session.add(row)
        except IntegrityError:  # first saved at the same moment by someone else: take their row, then overwrite it
            row = (
                await session.execute(
                    select(ProspectSourceSetting).where(
                        ProspectSourceSetting.organization_id == org_id, ProspectSourceSetting.source == source
                    ).with_for_update().execution_options(populate_existing=True)
                )
            ).scalars().one()
    for name, value in values.items():
        setattr(row, name, value)
    await session.flush()
    return _response(source, row)
