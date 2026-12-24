"""
Finding contacts through Apollo: reveal a prospect's email, reveal its mobile (started, then
polled), and "find contact" on a lead. Each reveal follows the same order, so the credit limit holds
and nobody pays twice:

1. lock the prospect (or lead) row, then check everything that does not need Apollo (country
   rule, do-not-contact, already revealed, a hold already open);
2. reserve the worst-case credits and commit (services/prospect_credits.py): the reservation is
   serialised on the month's lock row and reads the totals with a locking (current) read;
3. call Apollo, with no transaction or lock open;
4. lock the row again, settle to the amount really spent, or release when Apollo certainly did not
   charge. A timeout keeps the reservation: whether it charged is unknown, and a manager resolves it
   (`resolve_credit_use`).

What Apollo answers is checked again before it is stored: its country replaces ours when it differs,
and the new country's rule and the do-not-contact list decide whether the contact is kept.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ApolloAuthFailedError,
    ApolloOutOfCreditsError as ApolloOutOfCreditsHttpError,
    ApolloRateLimitedError,
    ApolloRejectedRequestError,
    ApolloTimeoutError as ApolloTimeoutHttpError,
    ApolloUnavailableError as ApolloUnavailableHttpError,
    ApolloUnexpectedResponseError,
    CreditUseNotFoundError,
    CreditUseNotOpenError,
    CreditUseTooRecentError,
    FindContactNeedsDetailsError,
    FindContactNothingToFillError,
    LeadDetailsFrozenError,
    LeadNotFoundError,
    ProspectNotRevealableError,
    ProspectRejectedError,
    RevealInProgressError,
    RevealStillPendingError,
    RevenueServiceError,
)
from models.lead import Lead, LeadEnrichment
from models.prospect import Prospect, ProspectCreditUse
from schemas.lead import LeadResponse
from schemas.prospect import FindContactResult, RevealResult
from services import prospect_credits as credits
from services.apollo_client import (
    ApolloAuthError,
    ApolloClient,
    ApolloError,
    ApolloOutOfCreditsError,
    ApolloRateLimitError,
    ApolloRejectedError,
    ApolloResultGone,
    ApolloResultPending,
    ApolloTimeoutError,
    ApolloUnexpectedError,
    PersonMatch,
)
from services.client_matches import name_key
from services.countries import iso_from_name
from services.identity_client import Actor
from services.lead_service import (
    DETAILS_FROZEN_STATUSES,
    _enrich_lead_response,
    _ensure_can_work,
    record_event,
)
from services.name_split import split_name
from services.prospect_rules import (
    BLOCKED,
    country_overrides,
    do_not_contact_entries,
    effective_rule,
    normalize_domain,
    normalize_email,
    normalize_phone,
    require_not_do_not_contact,
    require_rule_allows,
    rule_allows,
)
from services.prospect_service import fit, get_prospect_row, prospect_response

DEFAULT_POLL_SECONDS = 10
# A hold is resolved by hand only after this long: the call that made it has surely ended.
MIN_HOLD_AGE_MINUTES = 5
DEFAULT_LEAD_COUNTRY = "IN"


def apollo_http_error(exc: ApolloError) -> RevenueServiceError:
    """The answer FBOS gives for each Apollo failure. Never carries the key or Apollo's own text."""
    if isinstance(exc, ApolloAuthError):
        return ApolloAuthFailedError()
    if isinstance(exc, ApolloOutOfCreditsError):
        return ApolloOutOfCreditsHttpError()
    if isinstance(exc, ApolloRejectedError):
        return ApolloRejectedRequestError(exc.code)
    if isinstance(exc, ApolloRateLimitError):
        return ApolloRateLimitedError(exc.retry_after_seconds)
    if isinstance(exc, ApolloTimeoutError):
        return ApolloTimeoutHttpError(exc.charge_unknown)
    if isinstance(exc, ApolloUnexpectedError):
        return ApolloUnexpectedResponseError(exc.status_code, exc.charge_unknown)
    return ApolloUnavailableHttpError(exc.charge_unknown)


async def _end_failed_call(session: AsyncSession, use_id: uuid.UUID, exc: ApolloError) -> None:
    """Releases the held credits when Apollo certainly did not charge; keeps them when unknown."""
    if exc.charge_unknown:
        return
    await credits.release(session, use_id)
    await session.commit()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- what is stored


def _apply_company(row: Prospect, match: PersonMatch) -> None:
    """The company-level facts Apollo returned fill the prospect's blanks, each cut to its own column."""
    for column, value in (
        ("city", match.city), ("region", match.state), ("website", match.organization_website),
        ("industry", match.organization_industry), ("employee_count", match.organization_employees),
    ):
        if value and getattr(row, column) is None:
            setattr(row, column, fit(column, value))
    domain = normalize_domain(match.organization_domain or match.organization_website)
    if domain and row.domain is None:
        row.domain = fit("domain", domain)
    if match.organization_name and not row.company_name:
        row.company_name = fit("company_name", match.organization_name)
        row.name_key = fit("name_key", name_key(match.organization_name))
    details = dict(row.details or {})
    for key, value in (("linkedin_url", match.linkedin_url), ("email_status", match.email_status)):
        if value:
            details[key] = value[:500]
    row.details = details  # a new dict: the JSON column only notices a new object


def _apply_contact(row: Prospect, match: PersonMatch, *, email: bool) -> None:
    """The person: name and title replace the search's masked ones; the email only when `email`."""
    if match.name:
        row.contact_name = fit("contact_name", match.name)
    if match.title:
        row.contact_title = fit("contact_title", match.title)
    stored = normalize_email(match.email) if email else None
    if stored:
        row.contact_email = fit("contact_email", stored)


def _correct_country(row: Prospect, match: PersonMatch) -> bool:
    """
    Apollo's own country for the person replaces the one we labelled the prospect with when it
    differs; a name we don't know becomes unknown (blocked). True when it changed.
    """
    if not match.country:
        return False
    answered = iso_from_name(match.country)
    if answered == row.country:
        return False
    row.country = answered
    return True


async def _withheld(
    session: AsyncSession, org_id: uuid.UUID, row: Prospect, channel: str, *,
    emails=(), phones=(), domains=(),
) -> Optional[str]:
    """Why a revealed contact must not be stored, or None: the country's rule, or the do-not-contact list."""
    if not rule_allows(effective_rule(row.country, await country_overrides(session, org_id)), channel):
        return "country_rule"
    listed = await do_not_contact_entries(
        session, org_id, emails=emails, phones=phones, domains=domains, phone_country=row.country
    )
    return "do_not_contact" if listed else None


# ---------------------------------------------------------------- filling the lead


async def fill_lead_blanks(
    session: AsyncSession, lead: Lead, actor_user_id: uuid.UUID, *,
    email: Optional[str] = None, phone: Optional[str] = None, company: Optional[str] = None,
) -> dict[str, dict[str, Optional[str]]]:
    """
    Fills the lead's blank email, phone and company (never one that has a value), each cut to its
    column, and writes one `details_changed` event with the old and new values. A qualified or converted
    lead is left alone. The caller holds the lead's lock and commits. Returns the changes made.
    """
    if lead.status in DETAILS_FROZEN_STATUSES:
        return {}
    changes: dict[str, dict[str, Optional[str]]] = {}
    for column, value, length in (
        ("contact_email", email, 255), ("contact_phone", phone, 50), ("company_name", company, 255),
    ):
        if value and not (getattr(lead, column) or "").strip():
            changes[column] = {"from": getattr(lead, column), "to": value[:length]}
            setattr(lead, column, value[:length])
    if changes:
        record_event(session, lead, "details_changed", actor_user_id, changes=changes)
        lead.version += 1
        await session.flush()
    return changes


async def _fill_linked_lead(
    session: AsyncSession, org_id: uuid.UUID, row: Prospect, actor: Actor, *,
    email: Optional[str] = None, phone: Optional[str] = None,
) -> None:
    """A prospect already added as a lead: what a reveal finds also fills that lead's blanks."""
    if row.lead_id is None or not (email or phone):
        return
    lead = (
        await session.execute(
            select(Lead).where(Lead.id == row.lead_id, Lead.organization_id == org_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()
    if lead is not None:
        await fill_lead_blanks(session, lead, actor.user_id, email=email, phone=phone)


def _revealable(row: Prospect) -> None:
    if row.source != "apollo" or row.kind != "person":
        raise ProspectNotRevealableError()
    if row.status == "rejected":
        raise ProspectRejectedError()


async def _check_may_contact(session: AsyncSession, org_id: uuid.UUID, row: Prospect, channel: str) -> None:
    require_rule_allows(effective_rule(row.country, await country_overrides(session, org_id)), channel)
    await require_not_do_not_contact(
        session, org_id, emails=[row.contact_email], phones=[row.contact_phone], domains=[row.domain],
        phone_country=row.country,
    )


# ---------------------------------------------------------------- email reveal


async def reveal_email(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, actor: Actor, apollo: ApolloClient
) -> RevealResult:
    row = await get_prospect_row(session, org_id, prospect_id)
    _revealable(row)
    if row.email_revealed_at is not None:
        stored = await prospect_response(session, org_id, row)
        await session.rollback()
        return RevealResult(prospect=stored, already_revealed=True)
    await _check_may_contact(session, org_id, row, "email")
    # The checks above read from a snapshot; the reservation starts a new transaction that only locks
    # and then reads the latest rows (see credits.lock_month), and re-checks what could have changed.
    await session.rollback()
    await credits.lock_month(session, org_id)
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    _revealable(row)
    if row.email_revealed_at is not None:
        stored = await prospect_response(session, org_id, row)
        await session.rollback()
        return RevealResult(prospect=stored, already_revealed=True)
    if await credits.open_use(session, org_id, "email", prospect_id=row.id, lock=True) is not None:
        raise RevealInProgressError()
    use = await credits.reserve(
        session, org_id, kind="email", credits=credits.EMAIL_CREDITS, actor_user_id=actor.user_id, prospect_id=row.id
    )
    source_ref, company, domain = row.source_ref, row.company_name, row.domain

    try:
        match = await apollo.match_person(apollo_id=source_ref, organization_name=company, domain=domain)
    except ApolloError as exc:
        await _end_failed_call(session, use.id, exc)
        raise apollo_http_error(exc) from exc

    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    spent = credits.EMAIL_CREDITS if match.found else 0
    await credits.settle(session, use.id, spent)
    withheld, country_changed = None, False
    if match.found:
        country_changed = _correct_country(row, match)
        _apply_company(row, match)
        withheld = await _withheld(
            session, org_id, row, "email", emails=[match.email], domains=[match.organization_domain, match.organization_website]
        )
        if withheld is None:
            _apply_contact(row, match, email=True)
            await _fill_linked_lead(session, org_id, row, actor, email=normalize_email(match.email))
        row.email_revealed_at = _now()
        row.version += 1
    response = await prospect_response(session, org_id, row)
    await session.commit()
    return RevealResult(
        prospect=response, credits_spent=spent, contact_stored=withheld is None, withheld_reason=withheld,
        country_changed=country_changed,
    )


# ---------------------------------------------------------------- mobile reveal


def _mobile_already_handled(row: Prospect) -> bool:
    return bool(row.contact_phone) or row.phone_status in ("revealed", "not_found", "pending", "failed", "withheld")


async def _mobile_already_result(session: AsyncSession, org_id: uuid.UUID, row: Prospect) -> RevealResult:
    stored = await prospect_response(session, org_id, row)
    phone_status = row.phone_status or "revealed"
    await session.rollback()
    return RevealResult(
        prospect=stored, already_revealed=True, phone_status=phone_status,
        retry_after_seconds=DEFAULT_POLL_SECONDS if phone_status == "pending" else None,
    )


async def reveal_mobile(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, actor: Actor, apollo: ApolloClient
) -> RevealResult:
    """Starts the mobile reveal (reveal_phone_number + poll_only); `poll_mobile` collects the number."""
    row = await get_prospect_row(session, org_id, prospect_id)
    _revealable(row)
    if _mobile_already_handled(row):
        return await _mobile_already_result(session, org_id, row)
    await _check_may_contact(session, org_id, row, "phone")
    await session.rollback()  # see reveal_email: the reservation re-checks in a transaction that starts with locks
    await credits.lock_month(session, org_id)
    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    _revealable(row)
    if _mobile_already_handled(row):
        return await _mobile_already_result(session, org_id, row)
    if await credits.open_use(session, org_id, "mobile", prospect_id=row.id, lock=True) is not None:
        raise RevealInProgressError()
    use = await credits.reserve(
        session, org_id, kind="mobile", credits=credits.MOBILE_CREDITS, actor_user_id=actor.user_id, prospect_id=row.id
    )
    source_ref, company, domain = row.source_ref, row.company_name, row.domain

    try:
        match = await apollo.match_person(apollo_id=source_ref, organization_name=company, domain=domain, reveal_phone=True)
    except ApolloError as exc:
        await _end_failed_call(session, use.id, exc)
        raise apollo_http_error(exc) from exc

    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    country_changed = False
    withheld: Optional[str] = None
    if match.found:
        country_changed = _correct_country(row, match)
        _apply_company(row, match)
        # The email comes back with the mobile; it is kept only where the country allows email.
        withheld_email = await _withheld(
            session, org_id, row, "email", emails=[match.email], domains=[match.organization_domain, match.organization_website]
        )
        _apply_contact(row, match, email=withheld_email is None and bool(match.email))
        if match.email and withheld_email is None:
            row.email_revealed_at = row.email_revealed_at or _now()
            await _fill_linked_lead(session, org_id, row, actor, email=normalize_email(match.email))
        row.version += 1
    if match.phone_status == "pending" and match.request_id:
        # The credits stay held until the poll says what the mobile cost.
        row.phone_status, row.phone_request_id = "pending", match.request_id
        await credits.note_request_id(session, use.id, match.request_id)
        response = await prospect_response(session, org_id, row)
        await session.commit()
        return RevealResult(
            prospect=response, phone_status="pending", retry_after_seconds=DEFAULT_POLL_SECONDS,
            country_changed=country_changed,
        )
    if match.phone_status == "pending":  # nothing to poll with: the cost can't be learned, keep it held
        row.phone_status = "failed"
        response = await prospect_response(session, org_id, row)
        await session.commit()
        return RevealResult(prospect=response, phone_status="failed", country_changed=country_changed)
    spent = credits.EMAIL_CREDITS if match.found else 0
    await credits.settle(session, use.id, spent)
    row.phone_status = "not_found"
    response = await prospect_response(session, org_id, row)
    await session.commit()
    return RevealResult(
        prospect=response, credits_spent=spent, phone_status="not_found", country_changed=country_changed,
        withheld_reason=withheld,
    )


async def poll_mobile(
    session: AsyncSession, org_id: uuid.UUID, prospect_id: uuid.UUID, actor: Actor, apollo: ApolloClient
) -> RevealResult:
    row = await get_prospect_row(session, org_id, prospect_id)
    _revealable_for_poll(row)
    if row.phone_status != "pending" or not row.phone_request_id:
        return RevealResult(
            prospect=await prospect_response(session, org_id, row),
            already_revealed=row.phone_status in ("revealed", "not_found", "withheld"),
            phone_status=row.phone_status,
        )
    request_id = row.phone_request_id
    use = await credits.open_use(session, org_id, "mobile", prospect_id=row.id)
    use_id = use.id if use is not None else None
    await session.rollback()  # nothing stays open while Apollo is asked

    try:
        result = await apollo.poll_phone(request_id)
    except ApolloResultPending as pending:
        row = await get_prospect_row(session, org_id, prospect_id)
        return RevealResult(
            prospect=await prospect_response(session, org_id, row), phone_status="pending",
            retry_after_seconds=pending.retry_after_seconds,
        )
    except ApolloResultGone:
        row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
        row.phone_status = "failed"  # the hold stays until a manager resolves it: what it cost is unknown
        response = await prospect_response(session, org_id, row)
        await session.commit()
        return RevealResult(prospect=response, phone_status="failed")
    except ApolloError as exc:  # the poll is free: nothing to release, the reveal stays pending
        raise apollo_http_error(exc) from exc

    row = await get_prospect_row(session, org_id, prospect_id, for_update=True)
    phone = next((n for n in (normalize_phone(number, row.country) for number in result.numbers) if n), None)
    # Never less than our known price: the cost is 9 for a mobile, 1 for the person alone. What Apollo
    # reports as `credits_consumed` is not trusted (its documented example is ambiguous).
    spent = credits.MOBILE_CREDITS if phone else credits.EMAIL_CREDITS
    settled_now = use_id is not None and await credits.settle(session, use_id, spent, request_id=request_id)
    withheld: Optional[str] = None
    if row.phone_status == "pending":
        withheld = await _withheld(session, org_id, row, "phone", phones=[phone]) if phone else None
        if phone and withheld is None:
            row.phone_status, row.contact_phone = "revealed", fit("contact_phone", phone)
            await _fill_linked_lead(session, org_id, row, actor, phone=row.contact_phone)
        else:
            row.phone_status = "withheld" if phone else "not_found"
        row.version += 1
    response = await prospect_response(session, org_id, row)
    phone_status = row.phone_status
    await session.commit()
    return RevealResult(
        prospect=response, credits_spent=spent if settled_now else 0, phone_status=phone_status,
        contact_stored=withheld is None, withheld_reason=withheld,
    )


def _revealable_for_poll(row: Prospect) -> None:
    """A poll finishes a reveal already paid for, so a prospect rejected meanwhile may still be polled."""
    if row.source != "apollo" or row.kind != "person":
        raise ProspectNotRevealableError()


# ---------------------------------------------------------------- resolving a hold that never finished


async def resolve_credit_use(
    session: AsyncSession, org_id: uuid.UUID, use_id: uuid.UUID, outcome: str
) -> ProspectCreditUse:
    """
    A manager says what happened to a hold that did not finish (a timeout, a gone mobile result):
    `charged` settles it at the held amount, `not_charged` releases it. A stuck mobile state is cleared
    so the reveal can be tried again. Refused for holds younger than MIN_HOLD_AGE_MINUTES and for a
    mobile genuinely waiting for Apollo. Commits.
    """
    first = (
        await session.execute(
            select(ProspectCreditUse).where(ProspectCreditUse.id == use_id, ProspectCreditUse.organization_id == org_id)
        )
    ).scalars().first()
    if first is None:
        raise CreditUseNotFoundError(use_id)
    # The prospect or lead (then its enrichment row) before the hold, as every reveal/enrich/poll locks them.
    row = await get_prospect_row(session, org_id, first.prospect_id, for_update=True) if first.prospect_id else None
    enrichment = None
    if first.lead_id:
        lead = (
            await session.execute(
                select(Lead)
                .where(Lead.id == first.lead_id, Lead.organization_id == org_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().first()
        if lead is not None:
            enrichment = (
                await session.execute(
                    select(LeadEnrichment)
                    .where(LeadEnrichment.organization_id == org_id, LeadEnrichment.lead_id == lead.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().first()
    use = (
        await session.execute(
            select(ProspectCreditUse).where(ProspectCreditUse.id == use_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()
    if use.status != "reserved":
        raise CreditUseNotOpenError(use.status)
    if _now() - use.created_at < timedelta(minutes=MIN_HOLD_AGE_MINUTES):
        raise CreditUseTooRecentError(MIN_HOLD_AGE_MINUTES)
    if use.kind == "mobile" and row is not None and row.phone_status == "pending" and row.phone_request_id:
        raise RevealStillPendingError()
    if (
        use.kind == "mobile"
        and enrichment is not None
        and enrichment.phone_status == "pending"
        and enrichment.phone_request_id
    ):
        raise RevealStillPendingError()
    charged = outcome == "charged"
    if charged:
        await credits.settle(session, use.id, use.reserved)
    else:
        await credits.release(session, use.id)
    if row is not None:
        if use.kind == "mobile":
            row.phone_status = "not_found" if charged else None
            row.phone_request_id = None
        elif charged and row.email_revealed_at is None:
            row.email_revealed_at = _now()  # paid: not paid for again
        row.version += 1
    if enrichment is not None and use.kind == "mobile":
        enrichment.phone_status = "not_found" if charged else None
        enrichment.phone_request_id = None
        enrichment.phone_block_reason = None
        enrichment.updated_at = _now()
    await session.commit()
    use = (
        await session.execute(
            select(ProspectCreditUse).where(ProspectCreditUse.id == use_id).execution_options(populate_existing=True)
        )
    ).scalars().one()
    return use


# ---------------------------------------------------------------- find contact on a lead


def _known_lead_country(lead: Lead) -> Optional[str]:
    """The lead's own country (ISO-2, as add-as-lead records it), or None when it has none."""
    country = (lead.attributes or {}).get("country")
    return country.upper() if isinstance(country, str) and len(country) == 2 else None


def _lead_country(lead: Lead) -> str:
    return _known_lead_country(lead) or DEFAULT_LEAD_COUNTRY


async def _get_lead(session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID, *, for_update: bool = False) -> Lead:
    query = select(Lead).where(Lead.id == lead_id, Lead.organization_id == org_id)
    if for_update:
        query = query.with_for_update()
    lead = (await session.execute(query.execution_options(populate_existing=True))).scalars().first()
    if lead is None:
        raise LeadNotFoundError(str(lead_id))
    return lead


def _find_inputs(lead: Lead) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """(domain, company, first name, last name) Apollo is asked with."""
    prospect_details = (lead.attributes or {}).get("prospect") or {}
    domain = normalize_domain(prospect_details.get("website") if isinstance(prospect_details, dict) else None)
    first_name, last_name = split_name(lead.contact_name)
    return domain, (lead.company_name or "").strip() or None, first_name, last_name


def fit_lead(column: str, value):
    """Text cut to the length of the leads column it is stored in."""
    if not isinstance(value, str):
        return value
    length = Lead.__table__.c[column].type.length
    return value[:length] if length else value


def fit_enrichment(column: str, value):
    """Text cut to the length of the lead_enrichments column it is stored in."""
    if not isinstance(value, str):
        return value
    length = LeadEnrichment.__table__.c[column].type.length
    return value[:length] if length else value


def apply_enrichment_extras(
    session: AsyncSession,
    org_id: uuid.UUID,
    lead_id: uuid.UUID,
    row: Optional[LeadEnrichment],
    match: PersonMatch,
    actor_user_id: Optional[uuid.UUID],
    *,
    include_person: bool = True,
) -> tuple[LeadEnrichment, dict[str, dict[str, Optional[str]]]]:
    """
    Stores the non-contact details Apollo returned in `lead_enrichments`, never replacing a stored
    detail with an empty one. Always records `enriched_at` and `enriched_by` on a match so callers
    know the lead was enriched. When `include_person` is False (blocked country), only company-level
    details and the country are stored. Returns (row, changes) with stringified old/new values.
    """
    answered_country = iso_from_name(match.country) if match.country else None
    company_values: tuple[tuple[str, object], ...] = (
        ("industry", match.organization_industry),
        ("employee_count", match.organization_employees),
        ("website", match.organization_website),
        ("country", answered_country),
    )
    if include_person:
        values: tuple[tuple[str, object], ...] = (
            ("title", match.title),
            ("linkedin_url", match.linkedin_url),
            ("city", match.city),
            ("region", match.state),
            ("email_status", match.email_status),
            *company_values,
        )
    else:
        values = company_values
    updates: list[tuple[str, object]] = []
    for column, value in values:
        if value is None:
            continue
        if isinstance(value, str):
            trimmed = value.strip()
            if not trimmed:
                continue
            value = fit_enrichment(column, trimmed)
        updates.append((column, value))
    now = _now()
    if row is None:
        row = LeadEnrichment(organization_id=org_id, lead_id=lead_id, created_at=now, updated_at=now)
        session.add(row)
    changes: dict[str, dict[str, Optional[str]]] = {}
    for column, value in updates:
        old = getattr(row, column)
        if old != value:
            changes[column] = {
                "from": None if old is None else str(old),
                "to": None if value is None else str(value),
            }
            setattr(row, column, value)
    row.enriched_at = now
    row.enriched_by = actor_user_id
    row.updated_at = now
    return row, changes


async def find_lead_contact(
    session: AsyncSession, org_id: uuid.UUID, lead_id: uuid.UUID, actor: Actor, apollo: ApolloClient
) -> FindContactResult:
    """Finds the email of a lead's contact. Fills blank details only and records them in the lead's history."""
    lead = await _get_lead(session, org_id, lead_id)
    domain, company, first_name, last_name = _find_inputs(lead)
    if lead.status in DETAILS_FROZEN_STATUSES:
        raise LeadDetailsFrozenError(lead.status)
    if lead.owner_user_id is not None:
        _ensure_can_work(actor, lead)
    try:  # read now, raised in its place below (after "already searched")
        known_country = _known_lead_country(lead)
        if known_country is not None:
            require_rule_allows(effective_rule(known_country, await country_overrides(session, org_id)), "email")
        await require_not_do_not_contact(
            session, org_id, phones=[lead.contact_phone], domains=[domain], phone_country=_lead_country(lead)
        )
        listed: Optional[RevenueServiceError] = None
    except RevenueServiceError as exc:
        listed = exc
    await session.rollback()  # see reveal_email: the reservation re-checks in a transaction that starts with locks
    await credits.lock_month(session, org_id)
    lead = await _get_lead(session, org_id, lead_id, for_update=True)
    if lead.status in DETAILS_FROZEN_STATUSES:
        raise LeadDetailsFrozenError(lead.status)
    paid_before = (
        await session.execute(
            select(func.count()).select_from(ProspectCreditUse).where(
                ProspectCreditUse.organization_id == org_id, ProspectCreditUse.lead_id == lead.id,
                ProspectCreditUse.status == "settled", ProspectCreditUse.spent > 0,
            ).with_for_update()
        )
    ).scalar_one()
    if paid_before or await credits.open_use(session, org_id, None, lead_id=lead.id, lock=True) is not None:
        response = await _enrich_lead_response(session, org_id, lead)
        await session.rollback()
        return FindContactResult(lead=response, filled=[], already_searched=True)
    if (lead.contact_email or "").strip():
        raise FindContactNothingToFillError()
    domain, company, first_name, last_name = _find_inputs(lead)
    if not first_name or not (company or domain):
        raise FindContactNeedsDetailsError()
    if listed is not None:
        raise listed
    use = await credits.reserve(
        session, org_id, kind="email", credits=credits.EMAIL_CREDITS, actor_user_id=actor.user_id, lead_id=lead.id
    )

    try:
        match = await apollo.match_person(
            first_name=first_name, last_name=last_name, organization_name=company, domain=domain
        )
    except ApolloError as exc:
        await _end_failed_call(session, use.id, exc)
        raise apollo_http_error(exc) from exc

    lead = (
        await session.execute(
            select(Lead).where(Lead.id == lead_id, Lead.organization_id == org_id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()
    spent = credits.EMAIL_CREDITS if match.found else 0
    await credits.settle(session, use.id, spent)
    if lead is None:  # deleted while Apollo was asked: the credit it cost stays recorded
        await session.commit()
        raise LeadNotFoundError(str(lead_id))
    changes: dict = {}
    reason: Optional[str] = None if match.found else "nothing_found"
    if match.found:
        overrides = await country_overrides(session, org_id)
        answered = iso_from_name(match.country) if match.country else None
        if match.country:
            country_is_blocked = effective_rule(answered, overrides).rule == BLOCKED
        else:
            known = _known_lead_country(lead)
            country_is_blocked = known is not None and effective_rule(known, overrides).rule == BLOCKED
        enrichment_row = (
            await session.execute(
                select(LeadEnrichment)
                .where(LeadEnrichment.organization_id == org_id, LeadEnrichment.lead_id == lead.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().first()
        apply_enrichment_extras(
            session, org_id, lead.id, enrichment_row, match, actor.user_id,
            include_person=not country_is_blocked,
        )
        email = normalize_email(match.email)
        listed = await do_not_contact_entries(
            session, org_id, emails=[email], domains=[match.organization_domain, match.organization_website],
            phone_country=_lead_country(lead),
        )
        # Apollo's own country for the person: when we know it and the rule blocks email, nothing is stored.
        if answered is not None and not rule_allows(effective_rule(answered, overrides), "email"):
            reason = "country_rule"  # the credit is spent, but the contact is not written onto the lead
        elif listed:
            reason = "do_not_contact"  # the credit is spent, but a listed contact is not written onto the lead
        else:
            changes = await fill_lead_blanks(
                session, lead, actor.user_id, email=email, company=fit("company_name", match.organization_name)
            )
            if not changes:
                reason = "nothing_found"
    response: LeadResponse = await _enrich_lead_response(session, org_id, lead)
    await session.commit()
    return FindContactResult(lead=response, filled=list(changes), credits_spent=spent, not_filled_reason=reason)
