"""Prospects: saving, listing, working (shortlist, reject, assign), matching and adding as a lead."""

from datetime import datetime, timezone
from typing import Optional
import uuid

import re

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    InvalidIfMatchError,
    InvalidFilterError,
    InvalidStateTransitionError,
    PermissionDeniedError,
    ProspectAssigneeNotAllowedError,
    ProspectMatchesFoundError,
    ProspectNotFoundError,
    ProspectNotOwnerError,
    ProspectsNotUpdatableError,
)
from models.client import Client, ClientContact
from models.lead import Lead
from models.prospect import Prospect
from permissions import LEAD_ASSIGN, PROSPECT_WRITE
from schemas.common import Consent, PageMeta, PageResponse
from schemas.lead import LeadCreate, LeadResponse
from schemas.prospect import (
    ApolloPick,
    ProspectAssign,
    ProspectBulkStatus,
    ProspectMatch,
    ProspectMatches,
    ProspectReject,
    ProspectResponse,
    ProspectToLead,
    ProspectUpdate,
    CountryRuleRef,
)
from services.client_matches import MAX_MATCHES, MIN_NAME_LENGTH, find_matches, name_key
from services.versioning import check_version
from services.identity_client import Actor, IdentityClient
from services.lead_service import LeadService, format_lead_response, now_utc
from services.list_search import contains, search_term
from services.prospect_rules import (
    country_overrides,
    do_not_contact_entries,
    effective_rule,
    email_domain,
    is_free_mail,
    normalize_country,
    normalize_domain,
    normalize_email,
    normalize_phone,
    require_not_do_not_contact,
    require_rule_allows,
)

OPEN_STATUSES = ("new", "shortlisted")
PROSPECT_LEAD_PREFIX = "prospect:"


def consent_text(source: str) -> str:
    return f"Found through {source}; not asked for consent."


def fit(column: str, value):
    """Text cut to the length of the prospects column it is stored in (strict MariaDB errors on a longer one)."""
    if not isinstance(value, str):
        return value
    length = Prospect.__table__.c[column].type.length
    return value[:length] if length else value


# ---------------------------------------------------------------- responses


async def prospect_responses(session: AsyncSession, org_id: uuid.UUID, rows: list[Prospect]) -> list[ProspectResponse]:
    """The prospects with the country rule that applies and whether any is on the do-not-contact list."""
    if not rows:
        return []
    overrides = await country_overrides(session, org_id)
    entries = await do_not_contact_entries(
        session, org_id,
        emails=[row.contact_email for row in rows],
        phones=[row.contact_phone for row in rows],
        domains=[row.domain for row in rows],
    )
    blocked = {(entry.kind, entry.value) for entry in entries}
    responses = []
    for row in rows:
        rule = effective_rule(row.country, overrides)
        email = normalize_email(row.contact_email)
        listed = (
            (email is not None and ("email", email) in blocked)
            or (row.contact_phone is not None and ("phone", row.contact_phone) in blocked)
            or any(("domain", d) in blocked for d in (normalize_domain(row.domain), email_domain(email)) if d)
        )
        data = {name: getattr(row, name) for name in ProspectResponse.model_fields if hasattr(row, name)}
        data["details"] = row.details or {}
        data["country_rule"] = CountryRuleRef(country=rule.country, rule=rule.rule, origin=rule.origin)
        data["do_not_contact"] = listed
        responses.append(ProspectResponse(**data))
    return responses


async def prospect_response(session: AsyncSession, org_id: uuid.UUID, row: Prospect) -> ProspectResponse:
    return (await prospect_responses(session, org_id, [row]))[0]


# ---------------------------------------------------------------- reading


async def get_prospect_row(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, *, for_update: bool = False
) -> Prospect:
    query = select(Prospect).where(Prospect.id == prospect_id, Prospect.organization_id == org_id)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = (await session.execute(query)).scalars().first()
    if row is None:
        raise ProspectNotFoundError(str(prospect_id))
    return row


async def list_prospects(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    status: Optional[str] = None,
    source: Optional[str] = None,
    country: Optional[str] = None,
    owner_user_id: Optional[uuid.UUID] = None,
    q: Optional[str] = None,
    incorporated_from=None,
    incorporated_to=None,
    has_contact: Optional[bool] = None,
    parent_prospect_id: Optional[uuid.UUID] = None,
    page: int = 1,
    limit: int = 25,
) -> PageResponse[ProspectResponse]:
    query = select(Prospect).where(Prospect.organization_id == org_id)
    if parent_prospect_id:
        query = query.where(Prospect.parent_prospect_id == parent_prospect_id)
    if status:
        query = query.where(Prospect.status == status)
    if source:
        query = query.where(Prospect.source == source)
    if country:
        if country.strip().lower() == "unknown":
            query = query.where(Prospect.country.is_(None))
        else:
            query = query.where(Prospect.country == normalize_country(country))
    if owner_user_id:
        query = query.where(Prospect.owner_user_id == owner_user_id)
    if incorporated_from and incorporated_to and incorporated_from > incorporated_to:
        raise InvalidFilterError("incorporated_from must be on or before incorporated_to.")
    if incorporated_from:
        query = query.where(Prospect.incorporated_on >= incorporated_from)
    if incorporated_to:
        query = query.where(Prospect.incorporated_on <= incorporated_to)
    if has_contact is True:
        query = query.where(Prospect.contact_email.is_not(None) | Prospect.contact_phone.is_not(None))
    elif has_contact is False:
        query = query.where(Prospect.contact_email.is_(None), Prospect.contact_phone.is_(None))
    term = search_term(q)
    if term:
        query = query.where(
            contains(
                term, Prospect.company_name, Prospect.contact_name, Prospect.contact_email, Prospect.domain,
                Prospect.registry_number, Prospect.city,
            )
        )
    total = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    offset = (page - 1) * limit
    rows = list(
        (
            await session.execute(
                query.order_by(Prospect.created_at.desc(), Prospect.id.desc()).offset(offset).limit(limit)
            )
        ).scalars()
    )
    return PageResponse(
        data=await prospect_responses(session, org_id, rows),
        page=PageMeta(has_more=offset + len(rows) < total, limit=limit, total=total, page=page),
    )


# ---------------------------------------------------------------- saving


def _clip(value: Optional[str], length: int) -> Optional[str]:
    text = (value or "").strip()
    return text[:length] or None


COMPANY_FACTS = (
    "company_name", "name_key", "region", "city", "address", "postal_code", "time_zone", "language", "website", "domain",
    "industry", "employee_count",
)


async def save_apollo_people(
    session: AsyncSession, org_id: uuid.UUID, picks: list[ApolloPick], country: Optional[str],
    parent: Optional[Prospect] = None,
) -> tuple[list[Prospect], list[Prospect]]:
    """
    Saves the picked Apollo people that are not saved yet. Returns (created, existing); a person
    picked twice, saved before, or saved by a request at the same moment is `existing`. With a `parent`
    (the company they were found at) new people are linked to it and take its facts (not its registry
    number: that identifies the company alone). The caller commits.
    """
    country = normalize_country(country) or (parent.country if parent is not None else None)
    first_of_each: dict[str, ApolloPick] = {}
    for pick in picks:
        first_of_each.setdefault(pick.apollo_id, pick)
    unique = list(first_of_each.values())
    existing_rows = {
        row.source_ref: row
        for row in (
            await session.execute(
                select(Prospect).where(
                    Prospect.organization_id == org_id,
                    Prospect.source == "apollo",
                    Prospect.source_ref.in_([pick.apollo_id for pick in unique]),
                )
            )
        ).scalars()
    }
    created: list[Prospect] = []
    existing: list[Prospect] = list(existing_rows.values())
    for pick in unique:
        if pick.apollo_id in existing_rows:
            continue
        company = fit("company_name", _clip(pick.organization_name, 255))
        row = Prospect(
            organization_id=org_id, kind="person", source="apollo", source_ref=pick.apollo_id,
            company_name=company, name_key=name_key(company or ""), country=country,
            contact_name=fit("contact_name", _clip(" ".join(p for p in (pick.first_name, pick.last_name_obfuscated) if p), 255)),
            contact_title=fit("contact_title", _clip(pick.title, 255)), status="new", version=1,
            details={"has_email": pick.has_email, "has_direct_phone": pick.has_direct_phone},
        )
        if parent is not None:
            row.parent_prospect_id = parent.id
            for fact in COMPANY_FACTS:
                setattr(row, fact, getattr(parent, fact))
        try:
            async with session.begin_nested():
                session.add(row)
        except IntegrityError:
            # A locking (current) read: a plain one answers from this transaction's snapshot, which
            # on MariaDB cannot see the row the other request committed meanwhile.
            winner = (
                await session.execute(
                    select(Prospect).where(
                        Prospect.organization_id == org_id, Prospect.source == "apollo", Prospect.source_ref == pick.apollo_id
                    ).with_for_update().execution_options(populate_existing=True)
                )
            ).scalars().first()
            if winner is not None:
                existing.append(winner)
            continue
        created.append(row)
    return created, existing


# ---------------------------------------------------------------- working


_IF_MATCH = re.compile(r'^(?:W/)?"?\d{1,9}"?$')


def _check_version(row: Prospect, if_match: Optional[str]) -> None:
    """The shared check, after refusing a header that isn't a version number (the shared one would fail on it with a 500)."""
    if if_match is not None and not _IF_MATCH.match(if_match.strip()):
        raise InvalidIfMatchError()
    # Normalised to the bare number, which is the form the shared check can read (it fails on W/"3").
    bare = re.sub(r'^(?:W/)?"?|"?$', "", if_match.strip()) if if_match is not None else None
    check_version(bare, row.version)


def _ensure_can_work(actor: Actor, row: Prospect) -> None:
    """A prospect somebody handles is worked by them, or by someone who may assign leads."""
    if row.owner_user_id is None or row.owner_user_id == actor.user_id or actor.has(LEAD_ASSIGN):
        return
    raise ProspectNotOwnerError()


def _ensure_open(row: Prospect, action: str) -> None:
    if row.status not in (*OPEN_STATUSES, "rejected"):
        raise InvalidStateTransitionError(row.status, action)


def _touch(row: Prospect) -> None:
    row.version += 1
    row.updated_at = now_utc()


async def update_prospect(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, payload: ProspectUpdate,
    actor: Actor, if_match: Optional[str],
) -> Prospect:
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    _check_version(row, if_match)
    _ensure_can_work(actor, row)
    if row.status == "added_as_lead":
        raise InvalidStateTransitionError(row.status, "edit")
    for field in sorted(payload.model_fields_set, key=lambda name: name != "country"):  # country first: it reads local phones
        value = getattr(payload, field)
        if isinstance(value, str):
            value = value.strip() or None
        if field == "country":
            value = normalize_country(value)
        elif field == "contact_email" and value:
            value = normalize_email(value)
            if value is None:
                raise InvalidFilterError("contact_email is not an email address.")
        elif field == "contact_phone" and value:
            value = normalize_phone(value, row.country)
            if value is None:
                raise InvalidFilterError("contact_phone needs its country code, like +91 98765 43210 (local numbers are read only for India).")
        elif field == "website":
            row.domain = normalize_domain(value)
        elif field == "company_name":
            row.name_key = name_key(value or "")
        setattr(row, field, value)
    _touch(row)
    await session.flush()
    return row


async def shortlist(session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, actor: Actor, if_match: Optional[str]) -> Prospect:
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    if if_match is not None:
        _check_version(row, if_match)
    _ensure_can_work(actor, row)
    _ensure_open(row, "shortlist")
    row.status = "shortlisted"
    row.reject_reason = None
    _touch(row)
    await session.flush()
    return row


async def reject(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, payload: ProspectReject, actor: Actor,
    if_match: Optional[str],
) -> Prospect:
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    if if_match is not None:
        _check_version(row, if_match)
    _ensure_can_work(actor, row)
    _ensure_open(row, "reject")
    row.status = "rejected"
    row.reject_reason = payload.reason
    _touch(row)
    await session.flush()
    return row


async def assign(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, payload: ProspectAssign, actor: Actor,
    identity: IdentityClient, if_match: Optional[str],
) -> Prospect:
    """Taking a prospect (or freeing your own) is open to writers; giving it to someone else needs `revenue.lead.assign`."""
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    if if_match is not None:
        _check_version(row, if_match)
    _ensure_can_work(actor, row)
    if row.status == "added_as_lead":
        raise InvalidStateTransitionError(row.status, "assign")
    target = payload.to_user_id
    if target is not None and target != actor.user_id:
        if not actor.has(LEAD_ASSIGN):
            raise PermissionDeniedError(LEAD_ASSIGN)
        if not await identity.people(org_id, PROSPECT_WRITE, target):
            raise ProspectAssigneeNotAllowedError(target)
    if target == row.owner_user_id:
        return row
    row.owner_user_id = target
    _touch(row)
    await session.flush()
    return row


async def bulk_status(
    session: AsyncSession, org_id: uuid.UUID, payload: ProspectBulkStatus, actor: Actor
) -> list[Prospect]:
    """Shortlists or rejects each prospect asked for, all or none; the rows are locked meanwhile."""
    if payload.status == "rejected" and not (payload.reason or "").strip():
        raise InvalidFilterError("A reason is required to reject prospects.")
    ids = list(dict.fromkeys(payload.prospect_ids))
    found = {
        row.id: row
        for row in (
            await session.execute(
                select(Prospect)
                .where(Prospect.organization_id == org_id, Prospect.id.in_(ids))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    refused = []
    for prospect_id in ids:
        row = found.get(prospect_id)
        if row is None:
            refused.append({"id": str(prospect_id), "reason": "not_found"})
        elif row.status == "added_as_lead":
            refused.append({"id": str(prospect_id), "reason": "already_a_lead"})
        elif row.owner_user_id not in (None, actor.user_id) and not actor.has(LEAD_ASSIGN):
            refused.append({"id": str(prospect_id), "reason": "handled_by_someone_else"})
    if refused:
        raise ProspectsNotUpdatableError(refused)
    rows = [found[prospect_id] for prospect_id in ids]
    for row in rows:
        row.status = payload.status
        row.reject_reason = (payload.reason or "").strip() if payload.status == "rejected" else None
        _touch(row)
    await session.flush()
    return rows


# ---------------------------------------------------------------- matches


def _names_match(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a == b or (len(a) >= MIN_NAME_LENGTH and len(b) >= MIN_NAME_LENGTH and (a in b or b in a)))


async def find_prospect_matches(session: AsyncSession, org_id: uuid.UUID, row: Prospect) -> ProspectMatches:
    """
    Existing leads and customers that may be this business: the same registry number in the same
    country, the same domain (a website, or the domain of an email), the same email, or a name
    that is the same once legal suffixes are dropped. Suggestions only.
    """
    email = normalize_email(row.contact_email)
    domains = {d for d in (normalize_domain(row.domain), email_domain(email)) if d and not is_free_mail(d)}
    key = row.name_key or name_key(row.company_name or "")
    lead_reasons: dict[uuid.UUID, list[str]] = {}
    leads: dict[uuid.UUID, Lead] = {}

    def lead_found(lead: Lead, reason: str) -> None:
        leads[lead.id] = lead
        if reason not in lead_reasons.setdefault(lead.id, []):
            lead_reasons[lead.id].append(reason)

    in_org = select(Lead).where(Lead.organization_id == org_id, or_(Lead.external_ref.is_(None), Lead.external_ref != f"{PROSPECT_LEAD_PREFIX}{row.id}"))
    if row.registry_number and row.country:
        registry = in_org.where(
            Lead.attributes["registry_number"].as_string() == row.registry_number,
            Lead.attributes["country"].as_string() == row.country,
        )
        for lead in (await session.execute(registry)).scalars():
            lead_found(lead, "registry")
    for domain in domains:
        rows = await session.execute(in_org.where(func.lower(Lead.contact_email).endswith(f"@{domain}", autoescape=True)))
        for lead in rows.scalars():
            lead_found(lead, "domain")
    if email:
        for lead in (await session.execute(in_org.where(func.lower(Lead.contact_email) == email))).scalars():
            lead_found(lead, "email")
    if len(key) >= MIN_NAME_LENGTH:
        words = key.split()
        rows = await session.execute(in_org.where(or_(*(func.lower(Lead.company_name).contains(w, autoescape=True) for w in words[:3]))))
        for lead in rows.scalars():
            if _names_match(key, name_key(lead.company_name or "")):
                lead_found(lead, "name")

    lead_matches = [
        ProspectMatch(id=lead.id, code=format_lead_response(lead).code, name=lead.company_name or lead.contact_name or lead.name,
                      status=lead.status, reasons=lead_reasons[lead.id])
        for lead in sorted(leads.values(), key=lambda l: (l.created_at, l.id), reverse=True)[:MAX_MATCHES]
    ]

    customers: dict[uuid.UUID, ProspectMatch] = {}
    for found in await find_matches(session, org_id, email=email, name=row.company_name):
        customers[found.id] = ProspectMatch(
            id=found.id, code=found.code, name=found.name, status=found.status, reasons=list(found.reasons)
        )
    def customer_found(client: Client, reason: str) -> None:
        match = customers.setdefault(
            client.id, ProspectMatch(id=client.id, code=client.code, name=client.name, status=client.status, reasons=[])
        )
        if reason not in match.reasons:
            match.reasons.append(reason)

    if row.registry_number and row.country:
        rows = await session.execute(
            select(Client).where(
                Client.organization_id == org_id,
                Client.country == row.country,
                Client.attributes["registry_number"].as_string() == row.registry_number,
            )
        )
        for client in rows.scalars():
            customer_found(client, "registry")
    for domain in domains:
        rows = await session.execute(
            select(Client)
            .join(ClientContact, ClientContact.client_id == Client.id)
            .where(Client.organization_id == org_id, func.lower(ClientContact.email).endswith(f"@{domain}", autoescape=True))
        )
        for client in rows.scalars():
            customer_found(client, "domain")
    return ProspectMatches(leads=lead_matches, customers=list(customers.values())[:MAX_MATCHES])


# ---------------------------------------------------------------- add as lead


def _lead_attributes(row: Prospect) -> dict:
    prospect_details = {
        key: value
        for key, value in {
            "id": str(row.id),
            "source": row.source,
            "source_ref": row.source_ref,
            "country": row.country,
            "region": row.region,
            "city": row.city,
            "registry_number": row.registry_number,
            "jurisdiction": row.jurisdiction,
            "website": row.website,
            "industry": row.industry,
            "contact_title": row.contact_title,
            "time_zone": row.time_zone,
            "language": row.language,
        }.items()
        if value
    }
    consent = Consent(given=False, text=consent_text(row.source), channel=f"prospect:{row.source}")
    # registry_number and country also sit at the top level, where matching looks for them.
    top = {key: prospect_details[key] for key in ("registry_number", "country") if key in prospect_details}
    return {"consent": consent.model_dump(mode="json"), "prospect": prospect_details, **top}


async def add_as_lead(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, payload: ProspectToLead, actor: Actor,
    identity: IdentityClient,
) -> tuple[Prospect, LeadResponse, bool]:
    """
    Makes the lead through LeadService (code, history and call task as for any lead). The prospect
    row is locked, so a double click makes one lead and the second call returns it. Refused when
    the country is blocked or the contact is on the do-not-contact list, and (unless confirmed)
    when existing leads or customers look like it. The caller commits.
    """
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    if row.lead_id is not None:
        existing = await session.get(Lead, row.lead_id)
        if existing is not None:
            return row, format_lead_response(existing), False
    ref = f"{PROSPECT_LEAD_PREFIX}{row.id}"
    already = (
        await session.execute(select(Lead).where(Lead.organization_id == org_id, Lead.external_ref == ref))
    ).scalars().first()
    if already is not None:  # the prospect lost its link, the lead is still there
        row.lead_id, row.status = already.id, "added_as_lead"
        _touch(row)
        await session.flush()
        return row, format_lead_response(already), False

    overrides = await country_overrides(session, org_id)
    require_rule_allows(effective_rule(row.country, overrides), "lead")
    await require_not_do_not_contact(
        session, org_id, emails=[row.contact_email], phones=[row.contact_phone], domains=[row.domain],
        phone_country=row.country,
    )
    if not payload.confirm_matches:
        matches = await find_prospect_matches(session, org_id, row)
        if matches.leads or matches.customers:
            raise ProspectMatchesFoundError(matches.model_dump(mode="json"))

    owner = row.owner_user_id or actor.user_id
    contact = row.contact_name or row.company_name or row.contact_email or "Unknown contact"
    lead = await LeadService.create_lead(
        session, org_id,
        LeadCreate(
            source="other",
            contact_name=contact[:255],
            contact_email=row.contact_email,
            contact_phone=row.contact_phone,
            company_name=row.company_name,
            owner_user_id=owner,
            consent=Consent(given=False, text=consent_text(row.source), channel=f"prospect:{row.source}"),
            attributes=_lead_attributes(row),
        ),
        actor, identity, external_ref=ref, source=row.source,
    )
    row.lead_id, row.status, row.reject_reason = lead.id, "added_as_lead", None
    if row.owner_user_id is None:
        row.owner_user_id = owner
    _touch(row)
    await session.flush()
    return row, lead, True


async def release_prospects_of_leads(session: AsyncSession, org_id: uuid.UUID, lead_ids) -> None:
    """A deleted lead: its prospect goes back to shortlisted and can be added again."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.execute(
        update(Prospect)
        .where(Prospect.organization_id == org_id, Prospect.lead_id.in_(list(lead_ids)))
        .values(lead_id=None, status="shortlisted", version=Prospect.version + 1, updated_at=now)
        .execution_options(synchronize_session=False)
    )
