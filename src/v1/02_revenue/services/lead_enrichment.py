"""
Enriching leads through Apollo (Part E): batch preview, single-lead lookup (email, or email +
mobile), mobile polling, and the background pass that collects unpolled mobiles.

Follows the exact transaction order of `services/prospect_contact.py`:
1. read and check everything with the single shared decision function (`evaluate_lead_enrichment`);
2. end the read transaction (`rollback`), take the month's lock (`credits.lock_month`), lock the
   lead and re-check everything with locking reads;
3. reserve the worst-case credits (1, or 9 with mobile) and commit;
4. call Apollo with NO transaction or lock open;
5. lock the lead again, settle or release (keeping credits held when the charge is unknown), store
   only blanks on the lead and non-empty extras in `lead_enrichments`, and commit.
"""

from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import Optional
import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    CountryBlockedError,
    DoNotContactError,
    FindContactNeedsDetailsError,
    InvalidStateTransitionError,
    LeadDetailsFrozenError,
    LeadNotFoundError,
    NotLeadOwnerError,
    RevealInProgressError,
    RevenueServiceError,
)
from models.lead import Lead, LeadEnrichment
from models.prospect import ProspectCountryRule, ProspectCreditUse, ProspectDoNotContact
from permissions import LEAD_ASSIGN
from schemas.lead_enrichment import (
    LeadEnrichmentNotStored,
    LeadEnrichmentPreviewRequest,
    LeadEnrichmentPreviewResult,
    LeadEnrichmentResponse,
    LeadEnrichmentSkip,
    LeadEnrichResult,
)
from services import prospect_credits as credits
from services import prospect_keys
from services.apollo_client import (
    ApolloClient,
    ApolloError,
    ApolloResultGone,
    ApolloResultPending,
)
from services.countries import iso_from_name
from services.identity_client import Actor
from services.lead_service import (
    DETAILS_FROZEN_STATUSES,
    _enrich_lead_response,
    _ensure_can_work,
    record_event,
)
from services.name_split import split_name
from services.prospect_contact import (
    DEFAULT_LEAD_COUNTRY,
    DEFAULT_POLL_SECONDS,
    _end_failed_call,
    _get_lead,
    _known_lead_country,
    _now,
    apollo_http_error,
    apply_enrichment_extras,
    fit_lead,
)
from services.prospect_rules import (
    BLOCKED,
    EffectiveRule,
    country_overrides,
    do_not_contact_entries,
    effective_rule,
    email_domain,
    entries_meta,
    is_free_mail,
    normalize_domain,
    normalize_email,
    normalize_phone,
    rule_allows,
)
from services.prospect_runs import SessionFactory
from services.provider_clients import ProviderHttp

logger = logging.getLogger("revenue.lead_enrichment")

CLOSED_STATUSES = (*DETAILS_FROZEN_STATUSES, "disqualified")
PENDING_POLL_MIN_AGE_MINUTES = 5
PENDING_POLL_MAX_PER_PASS = 50


# ---------------------------------------------------------------- helpers


def _lead_domain(lead: Lead, enrichment: Optional[LeadEnrichment] = None) -> Optional[str]:
    prospect_details = (lead.attributes or {}).get("prospect") or {}
    website = prospect_details.get("website") if isinstance(prospect_details, dict) else None
    domain = normalize_domain(website)
    if domain:
        return domain
    if enrichment is not None and enrichment.website:
        return normalize_domain(enrichment.website)
    return None


def _lead_country_known(lead: Lead, enrichment: Optional[LeadEnrichment] = None) -> Optional[str]:
    return _known_lead_country(lead) or (enrichment.country if enrichment and enrichment.country else None)


def _lookup_inputs(
    lead: Lead, enrichment: Optional[LeadEnrichment] = None
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """(email, domain, company, first_name, last_name) to send to Apollo."""
    email = normalize_email(lead.contact_email)
    domain = _lead_domain(lead, enrichment)
    company = (lead.company_name or "").strip() or None
    first_name, last_name = split_name(lead.contact_name)
    return email, domain, company, first_name, last_name


def _has_lookup_details(lead: Lead, enrichment: Optional[LeadEnrichment] = None) -> bool:
    email, domain, company, first_name, _ = _lookup_inputs(lead, enrichment)
    return bool(email) or (bool(first_name) and bool(company or domain))


def _lead_is_dnc(
    lead: Lead, enrichment: Optional[LeadEnrichment], phone_country: str, dnc_blocked: set[tuple[str, str]]
) -> bool:
    if not dnc_blocked:
        return False
    email = normalize_email(lead.contact_email)
    if email and ("email", email) in dnc_blocked:
        return True
    phone = normalize_phone(lead.contact_phone, phone_country)
    if phone and ("phone", phone) in dnc_blocked:
        return True
    domain = _lead_domain(lead, enrichment)
    for d in (domain, email_domain(email)):
        if d and not is_free_mail(d) and ("domain", d) in dnc_blocked:
            return True
    return False


def _matching_dnc_entries(
    lead: Lead,
    enrichment: Optional[LeadEnrichment],
    phone_country: str,
    entries: list[ProspectDoNotContact],
) -> list[ProspectDoNotContact]:
    if not entries:
        return []
    email = normalize_email(lead.contact_email)
    phone = normalize_phone(lead.contact_phone, phone_country)
    domain = _lead_domain(lead, enrichment)
    domains = {d for d in (domain, email_domain(email)) if d and not is_free_mail(d)}
    return [
        entry
        for entry in entries
        if (entry.kind == "email" and email and entry.value == email)
        or (entry.kind == "phone" and phone and entry.value == phone)
        or (entry.kind == "domain" and entry.value in domains)
    ]


def _can_work_lead(actor: Actor, lead: Lead) -> bool:
    return lead.owner_user_id is None or actor.has(LEAD_ASSIGN) or lead.owner_user_id == actor.user_id


def _enrichment_response(row: Optional[LeadEnrichment]) -> Optional[LeadEnrichmentResponse]:
    if row is None:
        return None
    return LeadEnrichmentResponse(
        title=row.title,
        linkedin_url=row.linkedin_url,
        industry=row.industry,
        employee_count=row.employee_count,
        website=row.website,
        city=row.city,
        region=row.region,
        country=row.country,
        email_status=row.email_status,
        phone_status=row.phone_status,
        enriched_at=row.enriched_at,
        enriched_by=row.enriched_by,
    )


async def _get_enrichment(
    session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID, *, for_update: bool = False
) -> Optional[LeadEnrichment]:
    query = select(LeadEnrichment).where(
        LeadEnrichment.organization_id == org_id, LeadEnrichment.lead_id == lead_id
    )
    if for_update:
        query = query.with_for_update()
    return (await session.execute(query.execution_options(populate_existing=True))).scalars().first()


async def _credit_state_for_lead(
    session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID, *, lock: bool = False
) -> tuple[frozenset[str], bool]:
    """(paid_kinds with settled spent > 0, has any open reserved use) for one lead."""
    query = select(
        ProspectCreditUse.kind, ProspectCreditUse.status, ProspectCreditUse.spent
    ).where(
        ProspectCreditUse.organization_id == org_id,
        ProspectCreditUse.lead_id == lead_id,
        or_(
            (ProspectCreditUse.status == "settled") & (ProspectCreditUse.spent > 0),
            ProspectCreditUse.status == "reserved",
        ),
    )
    if lock:
        query = query.with_for_update()
    rows = (await session.execute(query)).all()
    paid = frozenset(kind for kind, status, spent in rows if status == "settled" and spent > 0)
    open_any = any(status == "reserved" for _, status, _ in rows)
    return paid, open_any


# ---------------------------------------------------------------- single decision function


@dataclass(frozen=True)
class EnrichmentDecision:
    eligible: bool
    reason: Optional[str] = None
    effective_mobile: bool = False
    country_rule: Optional[EffectiveRule] = None


def evaluate_lead_enrichment(
    lead: Optional[Lead],
    actor: Actor,
    *,
    mobile: bool,
    enrichment: Optional[LeadEnrichment],
    paid_kinds: frozenset[str],
    has_open_use: bool,
    overrides: dict[str, ProspectCountryRule],
    dnc_blocked: set[tuple[str, str]],
) -> EnrichmentDecision:
    """
    Single source of truth for whether a lead may be looked up and why not. Used by both
    `preview_enrichment` and `enrich_lead` so they can never disagree.
    """
    if lead is None:
        return EnrichmentDecision(eligible=False, reason="not_found")
    if not _can_work_lead(actor, lead):
        return EnrichmentDecision(eligible=False, reason="not_allowed")
    if lead.status in CLOSED_STATUSES:
        return EnrichmentDecision(eligible=False, reason="closed")

    has_phone = bool((lead.contact_phone or "").strip())
    effective_mobile = mobile and not has_phone
    kind = "mobile" if effective_mobile else "email"

    already_done = (kind in paid_kinds) or (not effective_mobile and "mobile" in paid_kinds)
    if already_done:
        return EnrichmentDecision(eligible=False, reason="already_enriched", effective_mobile=effective_mobile)
    if has_open_use:
        return EnrichmentDecision(eligible=False, reason="in_progress", effective_mobile=effective_mobile)
    if not _has_lookup_details(lead, enrichment):
        return EnrichmentDecision(eligible=False, reason="needs_details", effective_mobile=effective_mobile)

    known_country = _lead_country_known(lead, enrichment)
    rule: Optional[EffectiveRule] = None
    if known_country is not None:
        rule = effective_rule(known_country, overrides)
        if rule.rule == BLOCKED:
            return EnrichmentDecision(
                eligible=False, reason="country_blocked", effective_mobile=effective_mobile, country_rule=rule
            )

    phone_country = known_country or DEFAULT_LEAD_COUNTRY
    if _lead_is_dnc(lead, enrichment, phone_country, dnc_blocked):
        return EnrichmentDecision(
            eligible=False, reason="do_not_contact", effective_mobile=effective_mobile, country_rule=rule
        )

    return EnrichmentDecision(eligible=True, effective_mobile=effective_mobile, country_rule=rule)


def _raise_for_decision(
    decision: EnrichmentDecision,
    lead: Optional[Lead],
    enrichment: Optional[LeadEnrichment],
    dnc_entries: list[ProspectDoNotContact],
) -> None:
    reason = decision.reason
    if reason == "not_found":
        raise LeadNotFoundError()
    if reason == "not_allowed":
        raise NotLeadOwnerError()
    if reason == "closed":
        assert lead is not None
        if lead.status in DETAILS_FROZEN_STATUSES:
            raise LeadDetailsFrozenError(lead.status)
        raise InvalidStateTransitionError(lead.status, "enrich")
    if reason == "in_progress":
        raise RevealInProgressError()
    if reason == "needs_details":
        raise FindContactNeedsDetailsError()
    if reason == "country_blocked":
        rule = decision.country_rule
        raise CountryBlockedError(rule.country if rule else None, BLOCKED, "enrich this lead")
    if reason == "do_not_contact":
        phone_country = _lead_country_known(lead, enrichment) if lead else None
        matched = (
            _matching_dnc_entries(lead, enrichment, phone_country or DEFAULT_LEAD_COUNTRY, dnc_entries)
            if lead is not None
            else []
        )
        raise DoNotContactError(entries_meta(matched))


# ---------------------------------------------------------------- read & preview


async def get_lead_enrichment(
    session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID
) -> Optional[LeadEnrichmentResponse]:
    await _get_lead(session, org_id, lead_id)
    row = await _get_enrichment(session, org_id, lead_id)
    return _enrichment_response(row)


async def preview_enrichment(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, payload: LeadEnrichmentPreviewRequest
) -> LeadEnrichmentPreviewResult:
    """
    Decides which leads can be enriched, why each skipped one cannot, and the worst-case credits.
    Reads leads, enrichments, earlier uses, rules and do-not-contact entries in a few batch queries.
    """
    lead_ids = list(dict.fromkeys(payload.lead_ids))

    leads = {
        row.id: row
        for row in (
            await session.execute(
                select(Lead).where(Lead.organization_id == org_id, Lead.id.in_(lead_ids))
            )
        ).scalars()
    }
    found_ids = list(leads)

    enrichments: dict[uuid.UUID, LeadEnrichment] = {}
    paid_by_lead: dict[uuid.UUID, set[str]] = {}
    open_leads: set[uuid.UUID] = set()
    overrides: dict[str, ProspectCountryRule] = {}
    dnc_blocked: set[tuple[str, str]] = set()

    if found_ids:
        enrichments = {
            row.lead_id: row
            for row in (
                await session.execute(
                    select(LeadEnrichment).where(
                        LeadEnrichment.organization_id == org_id, LeadEnrichment.lead_id.in_(found_ids)
                    )
                )
            ).scalars()
        }
        use_rows = (
            await session.execute(
                select(
                    ProspectCreditUse.lead_id,
                    ProspectCreditUse.kind,
                    ProspectCreditUse.status,
                    ProspectCreditUse.spent,
                ).where(
                    ProspectCreditUse.organization_id == org_id,
                    ProspectCreditUse.lead_id.in_(found_ids),
                    or_(
                        (ProspectCreditUse.status == "settled") & (ProspectCreditUse.spent > 0),
                        ProspectCreditUse.status == "reserved",
                    ),
                )
            )
        ).all()
        for lid, kind, status, spent in use_rows:
            if lid is None:
                continue
            if status == "settled" and spent > 0:
                paid_by_lead.setdefault(lid, set()).add(kind)
            elif status == "reserved":
                open_leads.add(lid)

        overrides = await country_overrides(session, org_id)

        all_emails: set[str] = set()
        all_phones: set[str] = set()
        all_domains: set[str] = set()
        for lead in leads.values():
            enrichment = enrichments.get(lead.id)
            phone_country = _lead_country_known(lead, enrichment) or DEFAULT_LEAD_COUNTRY
            email = normalize_email(lead.contact_email)
            if email:
                all_emails.add(email)
            phone = normalize_phone(lead.contact_phone, phone_country)
            if phone:
                all_phones.add(phone)
            domain = _lead_domain(lead, enrichment)
            if domain:
                all_domains.add(domain)
        if all_emails or all_phones or all_domains:
            entries = await do_not_contact_entries(
                session, org_id, emails=all_emails, phones=all_phones, domains=all_domains
            )
            dnc_blocked = {(entry.kind, entry.value) for entry in entries}

    eligible: list[uuid.UUID] = []
    skipped: list[LeadEnrichmentSkip] = []
    max_credits = 0
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        decision = evaluate_lead_enrichment(
            lead,
            actor,
            mobile=payload.mobile,
            enrichment=enrichments.get(lead_id),
            paid_kinds=frozenset(paid_by_lead.get(lead_id, ())),
            has_open_use=lead_id in open_leads,
            overrides=overrides,
            dnc_blocked=dnc_blocked,
        )
        if decision.eligible:
            eligible.append(lead_id)
            max_credits += credits.MOBILE_CREDITS if decision.effective_mobile else credits.EMAIL_CREDITS
        else:
            skipped.append(LeadEnrichmentSkip(lead_id=lead_id, reason=decision.reason))

    month = credits.current_month()
    spent, held = await credits.month_totals(session, org_id, month)
    limit = await credits.provider_limit(session, org_id, credits.PROVIDER)
    return LeadEnrichmentPreviewResult(
        eligible=eligible,
        skipped=skipped,
        max_credits=max_credits,
        remaining=max(0, limit - spent - held),
        limit=limit,
    )


# ---------------------------------------------------------------- single-lead enrichment


async def _load_dnc_for_lead(
    session: AsyncSession, org_id: uuid.UUID, lead: Lead, enrichment: Optional[LeadEnrichment]
) -> tuple[list[ProspectDoNotContact], set[tuple[str, str]]]:
    phone_country = _lead_country_known(lead, enrichment) or DEFAULT_LEAD_COUNTRY
    entries = await do_not_contact_entries(
        session,
        org_id,
        emails=[lead.contact_email],
        phones=[lead.contact_phone],
        domains=[_lead_domain(lead, enrichment)],
        phone_country=phone_country,
    )
    return entries, {(entry.kind, entry.value) for entry in entries}


async def _already_enriched_result(
    session: AsyncSession, org_id: uuid.UUID, lead: Lead, enrichment: Optional[LeadEnrichment]
) -> LeadEnrichResult:
    response = await _enrich_lead_response(session, org_id, lead)
    enrich_resp = _enrichment_response(enrichment)
    await session.rollback()
    return LeadEnrichResult(
        lead=response,
        enrichment=enrich_resp,
        filled=[],
        credits_spent=0,
        found=False,
        already_enriched=True,
        phone_status=enrich_resp.phone_status if enrich_resp else None,
    )


def _fill_lead_enrichment_blanks(
    lead: Lead, *, name: Optional[str], email: Optional[str], company: Optional[str]
) -> tuple[list[str], dict[str, dict[str, Optional[str]]]]:
    """Fills blank contact_name, contact_email and company_name only; returns (filled, changes)."""
    if lead.status in CLOSED_STATUSES:
        return [], {}
    filled: list[str] = []
    changes: dict[str, dict[str, Optional[str]]] = {}
    for column, value in (("contact_name", name), ("contact_email", email), ("company_name", company)):
        if value and not (getattr(lead, column) or "").strip():
            trimmed = fit_lead(column, value)
            changes[column] = {"from": getattr(lead, column), "to": trimmed}
            setattr(lead, column, trimmed)
            filled.append(column)
    if filled:
        lead.version += 1
    return filled, changes


async def enrich_lead(
    session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID, actor: Actor, apollo: ApolloClient, *, mobile: bool
) -> LeadEnrichResult:
    """
    Looks up one lead in Apollo (1 credit, or up to 9 when `mobile` is True and the lead has no phone).
    Fills blank lead columns only and stores extra details in `lead_enrichments`.
    """
    lead = await _get_lead(session, org_id, lead_id)
    enrichment = await _get_enrichment(session, org_id, lead_id)
    paid_kinds, has_open_use = await _credit_state_for_lead(session, org_id, lead_id)
    overrides = await country_overrides(session, org_id)
    dnc_entries, dnc_blocked = await _load_dnc_for_lead(session, org_id, lead, enrichment)
    decision = evaluate_lead_enrichment(
        lead,
        actor,
        mobile=mobile,
        enrichment=enrichment,
        paid_kinds=paid_kinds,
        has_open_use=has_open_use,
        overrides=overrides,
        dnc_blocked=dnc_blocked,
    )
    if not decision.eligible:
        if decision.reason == "already_enriched":
            return await _already_enriched_result(session, org_id, lead, enrichment)
        _raise_for_decision(decision, lead, enrichment, dnc_entries)

    # End the read snapshot before locking the month and re-checking with locking reads.
    await session.rollback()
    await credits.lock_month(session, org_id)
    lead = await _get_lead(session, org_id, lead_id, for_update=True)
    enrichment = await _get_enrichment(session, org_id, lead_id, for_update=True)
    paid_kinds, has_open_use = await _credit_state_for_lead(session, org_id, lead_id, lock=True)
    overrides = await country_overrides(session, org_id)
    dnc_entries, dnc_blocked = await _load_dnc_for_lead(session, org_id, lead, enrichment)
    decision = evaluate_lead_enrichment(
        lead,
        actor,
        mobile=mobile,
        enrichment=enrichment,
        paid_kinds=paid_kinds,
        has_open_use=has_open_use,
        overrides=overrides,
        dnc_blocked=dnc_blocked,
    )
    if not decision.eligible:
        if decision.reason == "already_enriched":
            return await _already_enriched_result(session, org_id, lead, enrichment)
        await session.rollback()
        _raise_for_decision(decision, lead, enrichment, dnc_entries)

    effective_mobile = decision.effective_mobile
    kind = "mobile" if effective_mobile else "email"
    reserved = credits.MOBILE_CREDITS if effective_mobile else credits.EMAIL_CREDITS
    email_in, domain_in, company_in, first_name_in, last_name_in = _lookup_inputs(lead, enrichment)

    use = await credits.reserve(
        session, org_id, kind=kind, credits=reserved, actor_user_id=actor.user_id, lead_id=lead.id
    )

    try:
        match = await apollo.match_person(
            first_name=first_name_in,
            last_name=last_name_in,
            organization_name=company_in,
            domain=domain_in,
            email=email_in,
            reveal_phone=effective_mobile,
        )
    except ApolloError as exc:
        await _end_failed_call(session, use.id, exc)
        raise apollo_http_error(exc) from exc

    lead = (
        await session.execute(
            select(Lead)
            .where(Lead.id == lead_id, Lead.organization_id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()

    if lead is None:
        if effective_mobile and match.phone_status == "pending":
            if match.request_id:
                await credits.note_request_id(session, use.id, match.request_id)
        else:
            await credits.settle(session, use.id, credits.EMAIL_CREDITS if match.found else 0)
        await session.commit()
        raise LeadNotFoundError(str(lead_id))

    enrichment = await _get_enrichment(session, org_id, lead_id, for_update=True)
    filled: list[str] = []
    not_stored: list[LeadEnrichmentNotStored] = []
    changes: dict[str, dict[str, Optional[str]]] = {}
    spent = 0
    phone_status: Optional[str] = enrichment.phone_status if enrichment else None
    retry_after_seconds: Optional[int] = None
    country_is_blocked = False

    if match.found:
        overrides = await country_overrides(session, org_id)
        if match.country:
            answered = iso_from_name(match.country)
            rule: Optional[EffectiveRule] = effective_rule(answered, overrides)
        else:
            answered = _lead_country_known(lead, enrichment)
            rule = effective_rule(answered, overrides) if answered is not None else None

        country_is_blocked = rule is not None and rule.rule == BLOCKED
        email_allowed = not country_is_blocked and (rule is None or rule_allows(rule, "email"))
        found_email = normalize_email(match.email)
        found_dnc = await do_not_contact_entries(
            session,
            org_id,
            emails=[found_email],
            domains=[match.organization_domain, match.organization_website],
            phone_country=answered or DEFAULT_LEAD_COUNTRY,
        )

        lead_email_blank = not (lead.contact_email or "").strip()
        if found_email:
            if not email_allowed:
                if lead_email_blank:
                    not_stored.append(LeadEnrichmentNotStored(field="email", reason="country_rule"))
                found_email_to_store = None
            elif found_dnc:
                if lead_email_blank:
                    not_stored.append(LeadEnrichmentNotStored(field="email", reason="do_not_contact"))
                found_email_to_store = None
            else:
                found_email_to_store = found_email
        else:
            found_email_to_store = None

        name_to_store = None if country_is_blocked else match.name
        filled, lead_changes = _fill_lead_enrichment_blanks(
            lead, name=name_to_store, email=found_email_to_store, company=match.organization_name
        )
        changes.update(lead_changes)

        enrichment, extra_changes = apply_enrichment_extras(
            session, org_id, lead.id, enrichment, match, actor.user_id,
            include_person=not country_is_blocked,
        )
        changes.update(extra_changes)

        if changes:
            record_event(session, lead, "enriched", actor.user_id, changes=changes)

    if effective_mobile:
        if match.phone_status == "pending" and match.request_id:
            if enrichment is None:
                enrichment = LeadEnrichment(
                    organization_id=org_id, lead_id=lead.id, enriched_at=_now(), enriched_by=actor.user_id
                )
                session.add(enrichment)
            enrichment.phone_status = "pending"
            enrichment.phone_request_id = match.request_id
            enrichment.phone_block_reason = "country_rule" if country_is_blocked else None
            enrichment.updated_at = _now()
            await credits.note_request_id(session, use.id, match.request_id)
            phone_status = "pending"
            retry_after_seconds = DEFAULT_POLL_SECONDS
        elif match.phone_status == "pending":
            if enrichment is None:
                enrichment = LeadEnrichment(
                    organization_id=org_id, lead_id=lead.id, enriched_at=_now(), enriched_by=actor.user_id
                )
                session.add(enrichment)
            enrichment.phone_status = "failed"
            enrichment.phone_block_reason = None
            enrichment.updated_at = _now()
            phone_status = "failed"
        else:
            spent = credits.EMAIL_CREDITS if match.found else 0
            await credits.settle(session, use.id, spent)
            if match.found or enrichment is not None:
                if enrichment is None:
                    enrichment = LeadEnrichment(
                        organization_id=org_id, lead_id=lead.id, enriched_at=_now(), enriched_by=actor.user_id
                    )
                    session.add(enrichment)
                enrichment.phone_status = "not_found"
                enrichment.phone_block_reason = None
                enrichment.updated_at = _now()
                phone_status = "not_found"
            else:
                phone_status = "not_found"
    else:
        spent = credits.EMAIL_CREDITS if match.found else 0
        await credits.settle(session, use.id, spent)

    await session.flush()
    response = await _enrich_lead_response(session, org_id, lead)
    enrich_resp = _enrichment_response(enrichment)
    await session.commit()
    return LeadEnrichResult(
        lead=response,
        enrichment=enrich_resp,
        filled=filled,
        credits_spent=spent,
        found=match.found,
        not_stored=not_stored,
        phone_status=phone_status,
        retry_after_seconds=retry_after_seconds,
    )


# ---------------------------------------------------------------- mobile polling


async def poll_lead_mobile(
    session: AsyncSession,
    org_id: uuid.UUID,
    lead_id: uuid.UUID,
    actor: Optional[Actor],
    apollo: ApolloClient,
) -> LeadEnrichResult:
    """
    Polls a lead's pending mobile reveal (free). `actor` is None when called from the background pass.
    Settles 9 credits if a phone came back, else 1; keeps the hold when the result is gone.
    """
    lead = await _get_lead(session, org_id, lead_id)
    if actor is not None and lead.owner_user_id is not None:
        _ensure_can_work(actor, lead)
    enrichment = await _get_enrichment(session, org_id, lead_id)
    if enrichment is None or enrichment.phone_status != "pending" or not enrichment.phone_request_id:
        response = await _enrich_lead_response(session, org_id, lead)
        enrich_resp = _enrichment_response(enrichment)
        phone_status = enrich_resp.phone_status if enrich_resp else None
        return LeadEnrichResult(
            lead=response,
            enrichment=enrich_resp,
            already_enriched=phone_status in ("revealed", "not_found", "withheld"),
            phone_status=phone_status,
        )

    request_id = enrichment.phone_request_id
    use = await credits.open_use(session, org_id, "mobile", lead_id=lead.id)
    use_id = use.id if use is not None else None
    await session.rollback()  # nothing stays open while Apollo is asked

    try:
        result = await apollo.poll_phone(request_id)
    except ApolloResultPending as pending:
        lead = await _get_lead(session, org_id, lead_id)
        enrichment = await _get_enrichment(session, org_id, lead_id)
        return LeadEnrichResult(
            lead=await _enrich_lead_response(session, org_id, lead),
            enrichment=_enrichment_response(enrichment),
            phone_status="pending",
            retry_after_seconds=pending.retry_after_seconds,
        )
    except ApolloResultGone:
        lead = (
            await session.execute(
                select(Lead)
                .where(Lead.id == lead_id, Lead.organization_id == org_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().first()
        enrichment = await _get_enrichment(session, org_id, lead_id, for_update=True)
        if enrichment is not None and enrichment.phone_status == "pending":
            enrichment.phone_status = "failed"
            enrichment.updated_at = _now()
        if lead is None:
            await session.commit()
            raise LeadNotFoundError(str(lead_id))
        response = await _enrich_lead_response(session, org_id, lead)
        enrich_resp = _enrichment_response(enrichment)
        await session.commit()
        return LeadEnrichResult(lead=response, enrichment=enrich_resp, phone_status="failed")
    except ApolloError as exc:  # poll is free: nothing released, stays pending
        raise apollo_http_error(exc) from exc

    lead = (
        await session.execute(
            select(Lead)
            .where(Lead.id == lead_id, Lead.organization_id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    enrichment = await _get_enrichment(session, org_id, lead_id, for_update=True)

    country_to_check = (enrichment.country if enrichment and enrichment.country else None) or (
        _known_lead_country(lead) if lead is not None else None
    )
    phone_country = country_to_check or DEFAULT_LEAD_COUNTRY
    phone = next((n for n in (normalize_phone(number, phone_country) for number in result.numbers) if n), None)
    spent = credits.MOBILE_CREDITS if phone else credits.EMAIL_CREDITS
    settled_now = use_id is not None and await credits.settle(session, use_id, spent, request_id=request_id)

    if lead is None:
        await session.commit()
        raise LeadNotFoundError(str(lead_id))

    filled: list[str] = []
    not_stored: list[LeadEnrichmentNotStored] = []
    actor_user_id = actor.user_id if actor is not None else None

    if enrichment is not None and enrichment.phone_status == "pending":
        if not phone:
            enrichment.phone_status = "not_found"
        else:
            overrides = await country_overrides(session, org_id)
            country_blocked = bool(enrichment.phone_block_reason) or (
                country_to_check is not None and not rule_allows(effective_rule(country_to_check, overrides), "phone")
            )
            dnc_hit = await do_not_contact_entries(
                session, org_id, phones=[phone], phone_country=phone_country
            )
            if country_blocked:
                enrichment.phone_status = "withheld"
                not_stored.append(LeadEnrichmentNotStored(field="phone", reason="country_rule"))
            elif dnc_hit:
                enrichment.phone_status = "withheld"
                not_stored.append(LeadEnrichmentNotStored(field="phone", reason="do_not_contact"))
            elif lead.status in CLOSED_STATUSES or (lead.contact_phone or "").strip():
                enrichment.phone_status = "revealed"
            else:
                value = fit_lead("contact_phone", phone)
                changes = {"contact_phone": {"from": lead.contact_phone, "to": value}}
                lead.contact_phone = value
                lead.version += 1
                enrichment.phone_status = "revealed"
                filled.append("contact_phone")
                record_event(session, lead, "enriched", actor_user_id, changes=changes)
        enrichment.updated_at = _now()

    await session.flush()
    response = await _enrich_lead_response(session, org_id, lead)
    enrich_resp = _enrichment_response(enrichment)
    phone_status = enrich_resp.phone_status if enrich_resp else None
    await session.commit()
    return LeadEnrichResult(
        lead=response,
        enrichment=enrich_resp,
        filled=filled,
        credits_spent=spent if settled_now else 0,
        found=bool(phone),
        not_stored=not_stored,
        phone_status=phone_status,
    )


# ---------------------------------------------------------------- background pass


async def _touch_pending_row(factory: SessionFactory, org_id: uuid.UUID, lead_id: uuid.UUID) -> None:
    """Moves a still-pending row behind others so it cannot block later rows in future passes."""
    try:
        async with factory() as session:
            await session.execute(
                update(LeadEnrichment)
                .where(
                    LeadEnrichment.organization_id == org_id,
                    LeadEnrichment.lead_id == lead_id,
                    LeadEnrichment.phone_status == "pending",
                )
                .values(updated_at=_now())
                .execution_options(synchronize_session=False)
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - moving one row behind must never stop the others
        logger.warning(
            "Could not postpone pending lead mobile for org %s lead %s: %s",
            org_id, lead_id, type(exc).__name__,
        )


async def poll_pending_mobiles(
    factory: SessionFactory,
    provider_http: ProviderHttp,
    *,
    max_per_pass: int = PENDING_POLL_MAX_PER_PASS,
    min_age_minutes: int = PENDING_POLL_MIN_AGE_MINUTES,
) -> int:
    """
    Polls pending lead mobiles older than `min_age_minutes`, at most `max_per_pass` per pass.
    Each lead is polled with its own company's Apollo key; companies without a usable key are
    skipped and moved behind others so they cannot block keyed companies. Selection round-robins
    across companies so one company cannot take the whole pass, and any row that stays pending or
    errors is moved behind others. Writes the event with no actor.
    """
    cutoff = _now() - timedelta(minutes=min_age_minutes)
    async with factory() as session:
        due_orgs = list(
            (
                await session.execute(
                    select(LeadEnrichment.organization_id)
                    .where(
                        LeadEnrichment.phone_status == "pending",
                        LeadEnrichment.phone_request_id.is_not(None),
                        LeadEnrichment.updated_at <= cutoff,
                    )
                    .group_by(LeadEnrichment.organization_id)
                    .order_by(func.min(LeadEnrichment.updated_at).asc())
                )
            ).scalars()
        )
        if not due_orgs:
            return 0
        org_keys: dict[uuid.UUID, str] = {}
        no_key_orgs: list[uuid.UUID] = []
        for org_id in due_orgs:
            key = await prospect_keys.get_key(session, org_id, prospect_keys.APOLLO)
            if key:
                org_keys[org_id] = key
            else:
                no_key_orgs.append(org_id)

        if no_key_orgs:
            await session.execute(
                update(LeadEnrichment)
                .where(
                    LeadEnrichment.organization_id.in_(no_key_orgs),
                    LeadEnrichment.phone_status == "pending",
                    LeadEnrichment.phone_request_id.is_not(None),
                    LeadEnrichment.updated_at <= cutoff,
                )
                .values(updated_at=_now())
                .execution_options(synchronize_session=False)
            )
            await session.commit()

        if not org_keys:
            return 0

        ranked = (
            select(
                LeadEnrichment.organization_id.label("organization_id"),
                LeadEnrichment.lead_id.label("lead_id"),
                LeadEnrichment.updated_at.label("updated_at"),
                LeadEnrichment.id.label("id"),
                func.row_number()
                .over(
                    partition_by=LeadEnrichment.organization_id,
                    order_by=(LeadEnrichment.updated_at.asc(), LeadEnrichment.id.asc()),
                )
                .label("rn"),
            )
            .where(
                LeadEnrichment.organization_id.in_(list(org_keys)),
                LeadEnrichment.phone_status == "pending",
                LeadEnrichment.phone_request_id.is_not(None),
                LeadEnrichment.updated_at <= cutoff,
            )
            .subquery()
        )
        due = list(
            (
                await session.execute(
                    select(ranked.c.organization_id, ranked.c.lead_id)
                    .order_by(ranked.c.rn.asc(), ranked.c.updated_at.asc(), ranked.c.id.asc())
                    .limit(max_per_pass)
                )
            ).all()
        )

    polled = 0
    for org_id, lead_id in due:
        apollo = provider_http.apollo_client(org_keys[org_id])
        try:
            async with factory() as session:
                result = await poll_lead_mobile(session, org_id, lead_id, None, apollo)
            if result.phone_status == "pending":
                await _touch_pending_row(factory, org_id, lead_id)
            polled += 1
        except (RevenueServiceError, ApolloError) as exc:
            logger.warning(
                "Background lead mobile poll failed for org %s lead %s: %s",
                org_id, lead_id, type(exc).__name__,
            )
            await _touch_pending_row(factory, org_id, lead_id)
        except Exception as exc:  # noqa: BLE001 - one failure never stops the others
            logger.warning(
                "Background lead mobile poll errored for org %s lead %s: %s",
                org_id, lead_id, type(exc).__name__,
            )
            await _touch_pending_row(factory, org_id, lead_id)
    return polled
