"""Saved searches, country rules, the do-not-contact list, credit usage, and the Apollo people search."""

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import (
    ConflictingLocationError,
    CountryNotSupportedError,
    FreeMailDomainError,
    DoNotContactEntryNotFoundError,
    InvalidFilterError,
    ProspectSearchNotFoundError,
)
from models.prospect import (
    Prospect,
    ProspectCountryRule,
    ProspectCreditUse,
    ProspectDoNotContact,
    ProspectSearch,
)
from schemas.prospect import (
    ApolloPerson,
    ApolloSearchRequest,
    ApolloSearchResult,
    CountryRuleResponse,
    CountryRulesResponse,
    CountryRuleUpdate,
    CreditUsageResponse,
    CreditUseResponse,
    DoNotContactCreate,
    SavedSearchCreate,
    SavedSearchUpdate,
)
from services import prospect_credits as credits
from services.apollo_client import ApolloClient, ApolloError
from services.countries import iso_from_name, name_of
from services.prospect_contact import apollo_http_error
from services.prospect_rules import (
    DEFAULT_COUNTRY_RULES,
    country_overrides,
    is_free_mail,
    normalize_country,
    normalize_domain,
    normalize_email,
    normalize_phone,
)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- saved searches


async def list_searches(session: AsyncSession, org_id: uuid.UUID) -> list[ProspectSearch]:
    return list(
        (
            await session.execute(
                select(ProspectSearch).where(ProspectSearch.organization_id == org_id).order_by(ProspectSearch.name, ProspectSearch.id)
            )
        ).scalars()
    )


async def _search(session: AsyncSession, org_id: uuid.UUID, search_id: uuid.UUID) -> ProspectSearch:
    row = (
        await session.execute(select(ProspectSearch).where(ProspectSearch.id == search_id, ProspectSearch.organization_id == org_id))
    ).scalars().first()
    if row is None:
        raise ProspectSearchNotFoundError(search_id)
    return row


async def create_search(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, payload: SavedSearchCreate) -> ProspectSearch:
    row = ProspectSearch(
        organization_id=org_id, name=payload.name, source=payload.source, filters=payload.filters, created_by=user_id
    )
    session.add(row)
    await session.flush()
    return row


async def update_search(session: AsyncSession, org_id: uuid.UUID, search_id: uuid.UUID, payload: SavedSearchUpdate) -> ProspectSearch:
    row = await _search(session, org_id, search_id)
    if payload.name is not None:
        row.name = payload.name
    if payload.filters is not None:
        row.filters = payload.filters
    await session.flush()
    return row


async def delete_search(session: AsyncSession, org_id: uuid.UUID, search_id: uuid.UUID) -> None:
    await session.delete(await _search(session, org_id, search_id))
    await session.flush()


# ---------------------------------------------------------------- country rules


async def list_country_rules(session: AsyncSession, org_id: uuid.UUID) -> CountryRulesResponse:
    overrides = await country_overrides(session, org_id)
    rules = {
        country: CountryRuleResponse(country=country, rule=rule, origin="default")
        for country, rule in DEFAULT_COUNTRY_RULES.items()
    }
    for country, row in overrides.items():
        rules[country] = CountryRuleResponse(
            country=country, rule=row.rule, origin="reviewed", note=row.note,
            reviewed_by=row.reviewed_by, reviewed_at=row.reviewed_at,
        )
    return CountryRulesResponse(rules=sorted(rules.values(), key=lambda r: r.country))


async def set_country_rule(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, country: str, payload: CountryRuleUpdate
) -> CountryRuleResponse:
    code = normalize_country(country)
    if code is None:
        raise InvalidFilterError("A country code is required.")
    await credits.lock_admin(session, org_id)
    row = (await session.execute(select(ProspectCountryRule).where(
        ProspectCountryRule.organization_id == org_id, ProspectCountryRule.country == code
    ))).scalars().first()
    if row is None:
        row = ProspectCountryRule(organization_id=org_id, country=code, rule=payload.rule, reviewed_by=user_id, reviewed_at=_now())
        try:
            async with session.begin_nested():
                session.add(row)
        except IntegrityError:  # first reviewed at the same moment by someone else: take their row, then overwrite it
            row = (await session.execute(select(ProspectCountryRule).where(
                ProspectCountryRule.organization_id == org_id, ProspectCountryRule.country == code
            ).with_for_update().execution_options(populate_existing=True))).scalars().one()
    row.rule, row.note, row.reviewed_by, row.reviewed_at = payload.rule, payload.note, user_id, _now()
    await session.flush()
    return CountryRuleResponse(
        country=code, rule=row.rule, origin="reviewed", note=row.note, reviewed_by=row.reviewed_by, reviewed_at=row.reviewed_at
    )


# ---------------------------------------------------------------- do not contact


async def list_do_not_contact(session: AsyncSession, org_id: uuid.UUID) -> list[ProspectDoNotContact]:
    return list(
        (
            await session.execute(
                select(ProspectDoNotContact)
                .where(ProspectDoNotContact.organization_id == org_id)
                .order_by(ProspectDoNotContact.created_at.desc(), ProspectDoNotContact.id)
            )
        ).scalars()
    )


async def add_do_not_contact(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, payload: DoNotContactCreate
) -> list[ProspectDoNotContact]:
    """One entry for each of the email, phone and domain given; one already listed is returned as it is."""
    await credits.lock_admin(session, org_id)
    given = {}
    if payload.email:
        email = normalize_email(payload.email)
        if email is None:
            raise InvalidFilterError("email is not an email address.")
        given["email"] = email
    if payload.phone:
        phone = normalize_phone(payload.phone, "IN")
        if phone is None:
            raise InvalidFilterError("phone needs its country code, like +91 98765 43210 (an Indian local number is read as +91).")
        given["phone"] = phone
    if payload.domain:
        domain = normalize_domain(payload.domain)
        if domain is None:
            raise InvalidFilterError("domain is not a web domain.")
        if is_free_mail(domain):
            raise FreeMailDomainError(domain)
        given["domain"] = domain
    if not given:
        raise InvalidFilterError("Give an email, a phone number or a domain.")
    entries = []
    for kind, value in given.items():
        existing = (
            await session.execute(
                select(ProspectDoNotContact).where(
                    ProspectDoNotContact.organization_id == org_id, ProspectDoNotContact.kind == kind,
                    ProspectDoNotContact.value == value,
                )
            )
        ).scalars().first()
        if existing is None:
            existing = ProspectDoNotContact(
                organization_id=org_id, kind=kind, value=value, reason=payload.reason, created_by=user_id
            )
            try:
                async with session.begin_nested():
                    session.add(existing)
            except IntegrityError:  # added at the same moment by someone else
                existing = (
                    await session.execute(
                        select(ProspectDoNotContact).where(
                            ProspectDoNotContact.organization_id == org_id, ProspectDoNotContact.kind == kind,
                            ProspectDoNotContact.value == value,
                        ).with_for_update().execution_options(populate_existing=True)  # a current read sees the winner
                    )
                ).scalars().one()
        entries.append(existing)
    return entries


async def remove_do_not_contact(session: AsyncSession, org_id: uuid.UUID, entry_id: uuid.UUID) -> None:
    row = (
        await session.execute(
            select(ProspectDoNotContact).where(ProspectDoNotContact.id == entry_id, ProspectDoNotContact.organization_id == org_id)
        )
    ).scalars().first()
    if row is None:
        raise DoNotContactEntryNotFoundError(entry_id)
    await session.delete(row)
    await session.flush()


# ---------------------------------------------------------------- credit usage


async def credit_usage(session: AsyncSession, org_id: uuid.UUID, month: Optional[str]) -> CreditUsageResponse:
    month = month or credits.current_month()
    if len(month) != 7 or month[4] != "-" or not (month[:4] + month[5:]).isdigit() or not 1 <= int(month[5:]) <= 12:
        raise InvalidFilterError("month must look like 2026-12.")
    spent, held = await credits.month_totals(session, org_id, month)
    uses = (
        await session.execute(
            select(ProspectCreditUse)
            .where(
                ProspectCreditUse.organization_id == org_id, ProspectCreditUse.provider == credits.PROVIDER,
                ProspectCreditUse.month == month,
            )
            .order_by(ProspectCreditUse.created_at.desc(), ProspectCreditUse.id)
            .limit(200)
        )
    ).scalars().all()
    limit = settings.apollo_monthly_credit_limit
    return CreditUsageResponse(
        provider=credits.PROVIDER, month=month, limit=limit, spent=spent, held=held,
        remaining=max(0, limit - spent - held), uses=[CreditUseResponse.model_validate(u) for u in uses],
    )


# ---------------------------------------------------------------- Apollo people search


APOLLO_FILTER_FIELDS = (
    "person_titles", "person_seniorities", "person_locations", "organization_locations",
    "organization_num_employees_ranges", "q_organization_domains_list", "q_keywords", "include_similar_titles",
)


def person_locations_in(country: str, requested: list[str]) -> list[str]:
    """
    The person locations to send for a search of one country: the country's own name, and city-level
    text made specific to it ("London" -> "London, United Kingdom"), because Apollo returns people in
    ANY of the locations. A location that names another country is refused.
    """
    name = name_of(country)
    if name is None:
        raise CountryNotSupportedError(country)
    sent: list[str] = []
    for text in requested:
        text = text.strip()
        if not text:
            continue
        named = iso_from_name(text) or iso_from_name(text.rsplit(",", 1)[-1])
        if named is None:
            sent.append(f"{text}, {name}")
        elif named == country:
            sent.append(text)
        else:
            raise ConflictingLocationError(text, name)
    return sent or [name]


async def apollo_search(
    session: AsyncSession, org_id: uuid.UUID, payload: ApolloSearchRequest, apollo: ApolloClient
) -> ApolloSearchResult:
    """Searches Apollo (0 credits) and marks the people already saved. Saves nothing."""
    country = normalize_country(payload.filters.country)
    filters = {
        name: getattr(payload.filters, name)
        for name in APOLLO_FILTER_FIELDS
        if getattr(payload.filters, name) not in (None, [], "")
    }
    if not filters and country is None:
        raise InvalidFilterError("Give at least one filter.")
    if country is not None:
        # The country is what the saved prospects get labelled with, so the search itself is limited to it.
        filters["person_locations"] = person_locations_in(country, payload.filters.person_locations)
    try:
        found = await apollo.search_people(filters, payload.page, payload.per_page)
    except ApolloError as exc:
        raise apollo_http_error(exc) from exc
    saved = {}
    if found.people:
        saved = {
            row.source_ref: row.id
            for row in (
                await session.execute(
                    select(Prospect.source_ref, Prospect.id).where(
                        Prospect.organization_id == org_id, Prospect.source == "apollo",
                        Prospect.source_ref.in_([p.apollo_id for p in found.people]),
                    )
                )
            ).all()
        }
    return ApolloSearchResult(
        total_entries=found.total_entries, page=payload.page, per_page=payload.per_page,
        country=country, person_locations=list(filters.get("person_locations", [])),
        results=[
            ApolloPerson(
                apollo_id=p.apollo_id, first_name=p.first_name, last_name_obfuscated=p.last_name_obfuscated,
                title=p.title, organization_name=p.organization_name, has_email=p.has_email,
                has_direct_phone=p.has_direct_phone, prospect_id=saved.get(p.apollo_id),
            )
            for p in found.people
        ],
    )
