"""
From a company to a person: read the company's website for a published email or phone, and search the
people who work at it through Apollo.

Neither holds a transaction or lock open while the outside is asked: the prospect is read, the
transaction ended, and the row is locked again to write.
"""

from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    InvalidFilterError,
    ParentProspectInvalidError,
    PermissionDeniedError,
    ProspectHasNoWebsiteError,
    ProspectNeedsDomainError,
)
from models.prospect import Prospect
from permissions import PROSPECT_SPEND_CREDITS
from schemas.prospect import ApolloPerson
from schemas.prospect_runs import ApolloCompany, PeopleSearchRequest, PeopleSearchResult, WebsiteCheckResult
from services import prospect_credits as credits
from services.apollo_client import ApolloClient, ApolloError
from services.identity_client import Actor
from services.prospect_contact import _end_failed_call, _fill_linked_lead, apollo_http_error
from services.prospect_rules import (
    country_overrides,
    do_not_contact_entries,
    effective_rule,
    normalize_domain,
    normalize_email,
    rule_allows,
)
from services.prospect_service import (
    _ensure_can_work,
    _touch,
    fit,
    get_prospect_row,
    prospect_response,
)
from services.website_reader import SiteReading, WebsiteReader

COMPANY_KINDS = ("company", "domain")


async def website_check(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, actor: Actor, reader: WebsiteReader
) -> WebsiteCheckResult:
    """
    Reads the prospect's website and fills its BLANK email and phone (never one that has a value). A
    listed (do-not-contact) email, phone or domain is not stored. Free: no credit is used. The caller
    commits.
    """
    row = await get_prospect_row(session, org_id, prospect_id)
    site = row.website or row.domain
    if not (site or "").strip():
        raise ProspectHasNoWebsiteError()
    await session.rollback()  # nothing stays open while the site is read

    reading = await reader.read(site)

    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    _ensure_can_work(actor, row)
    filled: list[str] = []
    reason: Optional[str] = None
    if not reading.ok:
        reason = reading.failure
    elif row.contact_email and row.contact_phone:
        reason = "already_has_contact"
    else:
        reason = await _store_contacts(session, org_id, row, actor, reading, filled)
    return WebsiteCheckResult(
        prospect=await prospect_response(session, org_id, row), filled=filled, reason=reason,
        pages_read=reading.pages_read, country_guess=reading.country, business_name=reading.business_name,
    )


async def _store_contacts(
    session: AsyncSession, org_id: uuid.UUID, row: Prospect, actor: Actor, reading: SiteReading, filled: list[str]
) -> Optional[str]:
    listed = await do_not_contact_entries(
        session, org_id, emails=reading.emails, phones=reading.phones, domains=[row.domain, reading.domain],
        phone_country=row.country or reading.country,
    )
    listed_values = {(entry.kind, entry.value) for entry in listed}
    if any(kind == "domain" for kind, _ in listed_values):
        return "do_not_contact"
    email = next((e for e in reading.emails if ("email", e) not in listed_values), None)
    phone = next((p for p in reading.phones if ("phone", p) not in listed_values), None)
    # The prospect's own country rule applies as everywhere else: blocked (and an unknown country) means
    # nothing is stored, call_only means a phone only.
    rule = effective_rule(row.country, await country_overrides(session, org_id))
    if email and not rule_allows(rule, "email"):
        email = None
        refused = True
    else:
        refused = False
    if phone and not rule_allows(rule, "phone"):
        phone = None
        refused = True
    if refused and not (email or phone):
        return "country_rule"
    if email and not row.contact_email:
        row.contact_email = fit("contact_email", normalize_email(email))
        filled.append("contact_email")
    if phone and not row.contact_phone:
        row.contact_phone = fit("contact_phone", phone)
        filled.append("contact_phone")
    if not filled:
        return "do_not_contact" if listed_values else "no_contact_found"
    _touch(row)
    await session.flush()
    await _fill_linked_lead(
        session, org_id, row, actor,
        email=row.contact_email if "contact_email" in filled else None,
        phone=row.contact_phone if "contact_phone" in filled else None,
    )
    return None


# ---------------------------------------------------------------- people at a company


async def people_search(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, actor: Actor, payload: PeopleSearchRequest,
    apollo: ApolloClient,
) -> PeopleSearchResult:
    """
    People at the company through Apollo's free people search by domain (the prospect's, or `domain` from a
    candidate). With no domain, `search_companies_by_name` asks Apollo for companies of that name (1 credit a
    page, through the monthly limit, and `spend_credits` is needed) and returns candidates only: the person
    chooses one and searches again with its domain.
    """
    row = await get_prospect_row(session, org_id, prospect_id)
    if row.kind not in COMPANY_KINDS:
        raise ParentProspectInvalidError()
    domain = normalize_domain(payload.domain) or normalize_domain(row.domain or row.website)
    if domain:
        await session.rollback()
        return await _people_by_domain(session, org_id, domain, payload, apollo)
    if not payload.search_companies_by_name:
        raise ProspectNeedsDomainError()
    if not actor.has(PROSPECT_SPEND_CREDITS):
        raise PermissionDeniedError(PROSPECT_SPEND_CREDITS)
    name = (row.company_name or "").strip()
    if not name:
        raise InvalidFilterError("The prospect has no company name to search for.")
    await session.rollback()  # the reservation starts a transaction that only locks, then reads (see prospect_credits)
    return await _companies_by_name(session, org_id, prospect_id, name, actor, payload, apollo)


async def _people_by_domain(
    session: AsyncSession, org_id: uuid.UUID, domain: str, payload: PeopleSearchRequest, apollo: ApolloClient
) -> PeopleSearchResult:
    filters: dict = {"q_organization_domains_list": [domain]}
    if payload.person_titles:
        filters["person_titles"] = payload.person_titles
    if payload.person_seniorities:
        filters["person_seniorities"] = payload.person_seniorities
    try:
        found = await apollo.search_people(filters, payload.page, payload.per_page)
    except ApolloError as exc:
        raise apollo_http_error(exc) from exc
    saved: dict[str, uuid.UUID] = {}
    if found.people:
        saved = {
            ref: prospect_id
            for ref, prospect_id in (
                await session.execute(
                    select(Prospect.source_ref, Prospect.id).where(
                        Prospect.organization_id == org_id, Prospect.source == "apollo",
                        Prospect.source_ref.in_([person.apollo_id for person in found.people]),
                    )
                )
            ).all()
        }
    return PeopleSearchResult(
        mode="domain", domain=domain, total_entries=found.total_entries, page=payload.page, per_page=payload.per_page,
        people=[
            ApolloPerson(
                apollo_id=p.apollo_id, first_name=p.first_name, last_name_obfuscated=p.last_name_obfuscated, title=p.title,
                organization_name=p.organization_name, has_email=p.has_email, has_direct_phone=p.has_direct_phone,
                prospect_id=saved.get(p.apollo_id),
            )
            for p in found.people
        ],
    )


async def _companies_by_name(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, name: str, actor: Actor,
    payload: PeopleSearchRequest, apollo: ApolloClient,
) -> PeopleSearchResult:
    use = await credits.reserve(
        session, org_id, kind="company", credits=credits.EMAIL_CREDITS, actor_user_id=actor.user_id,
        prospect_id=prospect_id,
    )
    try:
        found = await apollo.search_companies(name, payload.page, payload.per_page)
    except ApolloError as exc:
        await _end_failed_call(session, use.id, exc)
        raise apollo_http_error(exc) from exc
    await credits.settle(session, use.id, credits.EMAIL_CREDITS)
    await session.commit()
    return PeopleSearchResult(
        mode="company_search", total_entries=found.total_entries, page=payload.page, per_page=payload.per_page,
        credits_spent=credits.EMAIL_CREDITS,
        companies=[
            ApolloCompany(
                apollo_organization_id=c.apollo_id, name=c.name, primary_domain=normalize_domain(c.primary_domain),
                website_url=c.website_url, linkedin_url=c.linkedin_url,
            )
            for c in found.companies
        ],
    )
