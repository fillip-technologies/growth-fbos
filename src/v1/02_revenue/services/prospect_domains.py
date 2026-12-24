"""
The domain run: newly registered domains, and what becomes of them.

newreg.in lists only the latest new domains, so it is polled on its own interval and every name worth a
look is kept as a CANDIDATE (not a prospect: nearly all are not businesses). A week later (many sites are
not live at first) the candidate's website is read; only a real business site with a published email or
phone becomes a prospect (kind domain, source domain_feed). Everything else is dropped, and old candidates
and untouched prospects are cleaned up.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid

import httpx
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.prospect import Prospect, ProspectCreditUse, ProspectDomainCandidate, ProspectRun, ProspectSourceSetting
from services import prospect_credits as credits
from services.db_retry import retry_on_conflict
from services.client_matches import name_key
from services.company_sources import http_get, json_object
from services.prospect_rules import (
    BLOCKED,
    CALL_ONLY,
    country_overrides,
    do_not_contact_entries,
    effective_rule,
    normalize_email,
)
from services.prospect_runs import SessionFactory, for_each_organization, india_today
from services.prospect_service import fit
from services.prospect_sources import load_filters
from services.website_reader import SiteReading, WebsiteReader, plausible_host

logger = logging.getLogger("revenue.prospect_domains")

DOMAIN_FEED = "domain_feed"
UNKNOWN_COUNTRY = "ZZ"
# Free hosting and site builders: the name is theirs, not a business's own.
FREE_HOSTING = (
    "blogspot.com", "wordpress.com", "wixsite.com", "weebly.com", "github.io", "netlify.app", "vercel.app",
    "herokuapp.com", "pages.dev", "web.app", "firebaseapp.com", "onrender.com", "ngrok.io", "duckdns.org",
    "000webhostapp.com", "webflow.io", "myshopify.com", "square.site", "carrd.co", "godaddysites.com",
)
VOWELS = frozenset("aeiouy")
BATCH = 500


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- the feed


@dataclass(frozen=True)
class NewDomain:
    domain: str
    tld: str
    detected_at: datetime


class NewregConnector:
    """`GET {base}/api/v1/recent?tld=in&limit=100` (checked against a live answer, 2026-12-23)."""

    LIMIT = 100

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def recent(self, tld: str) -> list[NewDomain]:
        response = await http_get(self._http, "/api/v1/recent", params={"tld": tld, "limit": str(self.LIMIT)})
        domains = json_object(response).get("domains")
        if not isinstance(domains, list):
            return []
        found = []
        for item in domains:
            entry = self._entry(item, tld)
            if entry is not None:
                found.append(entry)
        return found

    @staticmethod
    def _entry(item: object, tld: str) -> Optional[NewDomain]:
        if not isinstance(item, dict) or not isinstance(item.get("domain"), str):
            return None
        domain = item["domain"].strip().lower()
        detected = item.get("detected_at")
        try:
            moment = datetime.fromisoformat(detected.replace("Z", "+00:00")) if isinstance(detected, str) else None
        except ValueError:
            moment = None
        if moment is not None:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment
        return NewDomain(domain=domain, tld=tld, detected_at=moment or _now())


def name_rejection(domain: str, tld: str) -> Optional[str]:
    """A cheap look at the name alone: why it is not worth reading (wildcard, punycode, free hosting, random), or None."""
    if "*" in domain or not plausible_host(domain):
        return "wildcard"
    if "xn--" in domain:
        return "punycode"
    if any(domain == host or domain.endswith("." + host) for host in FREE_HOSTING):
        return "free_hosting"
    suffix = "." + tld
    if not domain.endswith(suffix):
        return "other_tld"
    label = domain[: -len(suffix)]
    if "." in label:
        return "subdomain"
    if len(label) > 40 or label.count("-") >= 4:
        return "random_name"
    letters = [ch for ch in label if ch.isalpha()]
    digits = sum(ch.isdigit() for ch in label)
    if len(label) >= 6 and digits / len(label) >= 0.5:
        return "random_name"
    if len(letters) >= 6 and not any(ch in VOWELS for ch in letters):
        return "random_name"
    run = longest = 0
    for ch in letters:
        run = 0 if ch in VOWELS else run + 1
        longest = max(longest, run)
    if longest >= 7 or any(label[i] == label[i + 1] == label[i + 2] == label[i + 3] for i in range(len(label) - 3)):
        return "random_name"
    return None


async def poll_feed(factory: SessionFactory, org_id: uuid.UUID, feed: NewregConnector) -> int:
    """One poll of every ending one company watches; adds the new names as waiting candidates. Returns how many."""
    async with factory() as session:
        filters = await load_filters(session, org_id, DOMAIN_FEED)
    if not filters.enabled:
        return 0
    return sum((await _poll_endings(factory, feed, {org_id: list(filters.tlds)})).values())


async def poll_all_feeds(factory: SessionFactory, feed: NewregConnector) -> dict[uuid.UUID, int]:
    """
    One pass of the feed for every company that switched it on. Each ending is fetched ONCE, whatever number of
    companies chose it, and its names are added for each of those companies. Returns how many each company got.
    """
    async with factory() as session:
        rows = (
            await session.execute(
                select(ProspectSourceSetting.organization_id, ProspectSourceSetting.tlds).where(
                    ProspectSourceSetting.source == DOMAIN_FEED, ProspectSourceSetting.enabled.is_(True)
                )
            )
        ).all()
    wanted = {org_id: [tld for tld in tlds if isinstance(tld, str)] for org_id, tlds in rows}
    return await _poll_endings(factory, feed, wanted)


async def _poll_endings(
    factory: SessionFactory, feed: NewregConnector, wanted: dict[uuid.UUID, list[str]]
) -> dict[uuid.UUID, int]:
    added = {org_id: 0 for org_id in wanted}
    for tld in dict.fromkeys(tld for tlds in wanted.values() for tld in tlds):  # each ending once, in the order asked
        try:
            found = await feed.recent(tld)
        except Exception as exc:  # noqa: BLE001 - one ending failing, however oddly, never stops the others
            logger.warning("newreg.in (%s) not read: %s", tld, type(exc).__name__)
            continue
        names = [d for d in found if name_rejection(d.domain, d.tld) is None]
        for org_id, tlds in wanted.items():
            if tld not in tlds:
                continue
            try:
                added[org_id] += await _add_candidates(factory, org_id, names)
            except Exception as exc:  # noqa: BLE001 - one company's failure never stops another's
                logger.warning("New domains for organization %s not stored: %s", org_id, type(exc).__name__)
    return added


async def _add_candidates(factory: SessionFactory, org_id: uuid.UUID, domains: list[NewDomain]) -> int:
    if not domains:
        return 0
    return await retry_on_conflict(lambda: _add_new_candidates(factory, org_id, domains))


async def _add_new_candidates(factory: SessionFactory, org_id: uuid.UUID, domains: list[NewDomain]) -> int:
    async with factory() as reading:
        known = set(
            (
                await reading.execute(
                    select(ProspectDomainCandidate.domain).where(
                        ProspectDomainCandidate.organization_id == org_id,
                        ProspectDomainCandidate.domain.in_([d.domain for d in domains]),
                    )
                )
            ).scalars()
        )
    added = 0
    async with factory() as session:  # holds no snapshot: a duplicate is reported as one (see prospect_runs.claim_run)
        for item in domains:
            if item.domain in known:
                continue
            known.add(item.domain)
            candidate = ProspectDomainCandidate(
                organization_id=org_id, domain=item.domain, tld=item.tld, detected_at=item.detected_at,
                check_after=item.detected_at + timedelta(days=settings.prospect_domain_check_delay_days),
                status="waiting", attempts=0,
            )
            try:
                async with session.begin_nested():
                    session.add(candidate)
            except IntegrityError:  # another process added it a moment ago
                continue
            added += 1
        await session.commit()
    return added


# ---------------------------------------------------------------- checking the websites


async def claim_candidate(factory: SessionFactory, org_id: uuid.UUID, candidate_id: uuid.UUID) -> Optional[str]:
    """
    Takes one waiting, due candidate for this process and returns its domain, or None when another process
    took it, or it is not due. The conditional UPDATE is the first statement of its transaction, so two
    processes never both succeed; the time of the claim also counts toward the day's cap.
    """
    now = _now()
    stale = now - timedelta(minutes=settings.prospect_run_stale_minutes)
    async with factory() as session:
        taken = await session.execute(
            update(ProspectDomainCandidate)
            .where(
                ProspectDomainCandidate.id == candidate_id, ProspectDomainCandidate.organization_id == org_id,
                ProspectDomainCandidate.status == "waiting", ProspectDomainCandidate.check_after <= now,
                (ProspectDomainCandidate.claimed_at.is_(None)) | (ProspectDomainCandidate.claimed_at < stale),
            )
            .values(claimed_at=now, last_checked_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if taken.rowcount != 1:
            await session.rollback()
            return None
        domain = (
            await session.execute(select(ProspectDomainCandidate.domain).where(ProspectDomainCandidate.id == candidate_id))
        ).scalar_one()
        await session.commit()
        return domain


async def _checks_today(session: AsyncSession, org_id: uuid.UUID) -> int:
    return (
        await session.execute(
            select(func.count()).select_from(ProspectDomainCandidate).where(
                ProspectDomainCandidate.organization_id == org_id,
                ProspectDomainCandidate.last_checked_at >= credits.day_start_utc(),
            )
        )
    ).scalar_one()


async def check_due_candidates(
    factory: SessionFactory, org_id: uuid.UUID, reader: WebsiteReader, *, pass_limit: Optional[int] = None
) -> int:
    """
    Reads the websites of the due candidates, a few at a time, up to the company's daily cap (and `pass_limit`, the
    company's share of the server's daily total in this pass). Returns how many were read.
    """
    async with factory() as session:
        filters = await load_filters(session, org_id, DOMAIN_FEED)
        if not filters.enabled:
            return 0
        room = settings.prospect_domain_check_daily_cap - await _checks_today(session, org_id)
        if pass_limit is not None:
            room = min(room, pass_limit)
        if room <= 0:
            return 0
        now = _now()
        stale = now - timedelta(minutes=settings.prospect_run_stale_minutes)
        due = list(
            (
                await session.execute(
                    select(ProspectDomainCandidate.id)
                    .where(
                        ProspectDomainCandidate.organization_id == org_id, ProspectDomainCandidate.status == "waiting",
                        ProspectDomainCandidate.check_after <= now,
                        (ProspectDomainCandidate.claimed_at.is_(None)) | (ProspectDomainCandidate.claimed_at < stale),
                    )
                    .order_by(ProspectDomainCandidate.check_after, ProspectDomainCandidate.id)
                    .limit(min(room, BATCH))
                )
            ).scalars()
        )
    gate = asyncio.Semaphore(max(1, settings.prospect_domain_check_concurrency))
    done = 0

    async def one(candidate_id: uuid.UUID) -> bool:
        async with gate:
            domain = await claim_candidate(factory, org_id, candidate_id)
            if domain is None:
                return False
            try:
                reading = await reader.read(domain)
                await record_reading(factory, org_id, candidate_id, reading)
            except Exception as exc:  # noqa: BLE001 - one bad site must not stop the pass, or end it for good
                logger.warning("A domain check failed unexpectedly (%s)", type(exc).__name__)
                await _count_failed_attempt(factory, candidate_id)
                return False
            return True

    for finished in await asyncio.gather(*(one(candidate_id) for candidate_id in due)):
        if finished:
            done += 1
    return done


async def _count_failed_attempt(factory: SessionFactory, candidate_id: uuid.UUID) -> None:
    """An unexpected failure counts as an attempt, so a candidate that always fails is dropped in the end."""
    try:
        now = _now()
        async with factory() as session:
            attempts = (
                await session.execute(
                    select(ProspectDomainCandidate.attempts).where(ProspectDomainCandidate.id == candidate_id)
                )
            ).scalar_one_or_none()
            if attempts is None:
                return
            values: dict = {"attempts": attempts + 1, "claimed_at": None, "updated_at": now, "reason": "error"}
            if attempts + 1 >= settings.prospect_domain_max_attempts:
                values["status"] = "dropped"
            else:
                values["check_after"] = now + timedelta(days=1)
            await _update_candidate(session, candidate_id, values)
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - it then stays claimed and is looked at again after the stale time
        logger.warning("A failed domain check could not be noted (%s)", type(exc).__name__)


async def record_reading(
    factory: SessionFactory, org_id: uuid.UUID, candidate_id: uuid.UUID, reading: SiteReading
) -> None:
    """Applies what the site said: a retry, a drop, or a new prospect."""
    outcome = await _outcome(factory, org_id, reading)
    await retry_on_conflict(lambda: _write_reading(factory, org_id, candidate_id, reading, outcome))


async def _write_reading(
    factory: SessionFactory, org_id: uuid.UUID, candidate_id: uuid.UUID, reading: SiteReading, outcome: "_Outcome"
) -> None:
    """The candidate's new state, its prospect and the day's tally, in one transaction (run again after a deadlock)."""
    now = _now()
    prospect = outcome.prospect
    async with factory() as session:
        values: dict = {"claimed_at": None, "updated_at": now, "last_checked_at": now}
        if outcome.retry:
            attempts = (
                await session.execute(
                    select(ProspectDomainCandidate.attempts).where(ProspectDomainCandidate.id == candidate_id)
                )
            ).scalar_one() + 1
            if attempts < settings.prospect_domain_max_attempts:
                values.update(attempts=attempts, reason=outcome.reason, check_after=now + timedelta(days=1))
                await _update_candidate(session, candidate_id, values)
                await session.commit()
                return
            values.update(attempts=attempts, status="dropped", reason=f"unreachable: {outcome.reason}")
        else:
            values.update(status=outcome.status, reason=outcome.reason, prospect_id=outcome.prospect_id)
        prospect_country = None
        if prospect is not None:
            try:
                async with session.begin_nested():
                    session.add(prospect)
            except IntegrityError:  # the same domain was saved a moment ago
                values.update(status="checked", reason="already_known", prospect_id=None)
                prospect = None
            else:
                values["prospect_id"] = prospect.id
                prospect_country = prospect.country
        await _update_candidate(session, candidate_id, values)
        await _tally(
            session, org_id, prospect_country or reading.country or UNKNOWN_COUNTRY, pages=reading.pages_read,
            created=1 if prospect is not None else 0,
            already_known=1 if values.get("reason") == "already_known" else 0,
            dropped=1 if values.get("status") == "dropped" else 0,
        )
        await session.commit()


async def _update_candidate(session: AsyncSession, candidate_id: uuid.UUID, values: dict) -> None:
    await session.execute(
        update(ProspectDomainCandidate).where(ProspectDomainCandidate.id == candidate_id).values(**values)
        .execution_options(synchronize_session=False)
    )


@dataclass
class _Outcome:
    status: str = "checked"
    reason: Optional[str] = None
    retry: bool = False
    prospect: Optional[Prospect] = None
    prospect_id: Optional[uuid.UUID] = None


async def _outcome(factory: SessionFactory, org_id: uuid.UUID, reading: SiteReading) -> _Outcome:
    if not reading.ok:
        if reading.transient:
            return _Outcome(retry=True, reason=reading.failure)
        return _Outcome(status="dropped", reason=reading.failure)
    if not reading.emails and not reading.phones:
        return _Outcome(status="dropped", reason="no_contact")
    async with factory() as session:
        listed = await do_not_contact_entries(
            session, org_id, emails=reading.emails, phones=reading.phones, domains=[reading.domain],
            phone_country=reading.country,
        )
        values = {(entry.kind, entry.value) for entry in listed}
        if any(kind == "domain" for kind, _ in values):
            return _Outcome(status="dropped", reason="do_not_contact")
        emails = [e for e in reading.emails if ("email", e) not in values]
        phones = [p for p in reading.phones if ("phone", p) not in values]
        if not emails and not phones:
            return _Outcome(status="dropped", reason="do_not_contact")
        known = (
            await session.execute(
                select(Prospect.id).where(Prospect.organization_id == org_id, Prospect.domain == reading.domain).limit(1)
            )
        ).scalars().first()
        overrides = await country_overrides(session, org_id)
    if known is not None:
        return _Outcome(status="checked", reason="already_known", prospect_id=known)
    # The country rule decides what may be stored, as it decides what may be contacted everywhere else.
    if reading.country is None:
        emails, phones = [], []  # country unknown: kept, with no contact; a person sets it and runs the website check
    else:
        rule = effective_rule(reading.country, overrides)
        if rule.rule == BLOCKED:
            return _Outcome(status="dropped", reason="country_blocked")
        if rule.rule == CALL_ONLY:
            emails = []
            if not phones:
                return _Outcome(status="dropped", reason="country_rule")
    name = reading.business_name or reading.domain
    prospect = Prospect(
        organization_id=org_id, kind="domain", source=DOMAIN_FEED, source_ref=fit("source_ref", reading.domain),
        company_name=fit("company_name", name), name_key=fit("name_key", name_key(name)),
        country=reading.country, website=fit("website", f"https://{reading.domain}"), domain=fit("domain", reading.domain),
        contact_email=fit("contact_email", normalize_email(emails[0])) if emails else None,
        contact_phone=fit("contact_phone", phones[0]) if phones else None, status="new", version=1,
        details={"other_emails": emails[1:5], "other_phones": phones[1:3], "pages_read": reading.pages_read} if (emails or phones) else {"pages_read": reading.pages_read},
    )
    return _Outcome(status="checked", prospect=prospect)


async def _tally(
    session: AsyncSession, org_id: uuid.UUID, country: str, *, pages: int, created: int, already_known: int, dropped: int
) -> None:
    """Adds to the domain feed's row for today and country in the runs table (the results page reads it)."""
    today = india_today()
    increments = dict(
        calls_used=ProspectRun.calls_used + pages, found=ProspectRun.found + created + already_known,
        created=ProspectRun.created + created, already_known=ProspectRun.already_known + already_known,
        filtered_out=ProspectRun.filtered_out + dropped, heartbeat_at=_now(), finished_at=_now(),
    )
    where = (
        ProspectRun.organization_id == org_id, ProspectRun.source == DOMAIN_FEED, ProspectRun.country == country,
        ProspectRun.run_date == today, ProspectRun.sequence == 0,
    )
    done = await session.execute(update(ProspectRun).where(*where).values(**increments).execution_options(synchronize_session=False))
    if done.rowcount == 1:
        return
    now = _now()
    tally = ProspectRun(
        organization_id=org_id, source=DOMAIN_FEED, country=country, run_date=today, sequence=0, running_flag=None,
        status="done", reason=None, trigger="schedule", window_from=today, window_to=today, chain_to=today,
        calls_used=pages, found=created + already_known, created=created, already_known=already_known,
        filtered_out=dropped, started_at=now, heartbeat_at=now, finished_at=now,
    )
    try:
        async with session.begin_nested():
            session.add(tally)
    except IntegrityError:  # another process made today's row first
        await session.execute(update(ProspectRun).where(*where).values(**increments).execution_options(synchronize_session=False))


# ---------------------------------------------------------------- cleanup

RUN_MADE_SOURCES = ("opencorporates", "companies_house", "colorado", DOMAIN_FEED)


async def clean_up(factory: SessionFactory, org_id: uuid.UUID, now: Optional[datetime] = None) -> tuple[int, int]:
    """
    Deletes checked and dropped candidates older than the retention, waiting ones detected too long ago, and prospects a run made that nobody ever
    touched (status new, never changed, assigned, revealed, linked to a lead or a person, or paid for). 0 turns
    each off. Works in batches. Returns (candidates deleted, prospects deleted).
    """
    now = now or _now()
    candidates = prospects = 0
    if settings.prospect_candidate_retention_days > 0:
        cutoff = now - timedelta(days=settings.prospect_candidate_retention_days)
        while True:
            async with factory() as session:
                ids = list(
                    (
                        await session.execute(
                            select(ProspectDomainCandidate.id).where(
                                ProspectDomainCandidate.organization_id == org_id,
                                ProspectDomainCandidate.status.in_(("checked", "dropped")),
                                ProspectDomainCandidate.updated_at < cutoff,
                            ).limit(BATCH)
                        )
                    ).scalars()
                )
            if not ids:
                break
            async with factory() as session:
                done = await session.execute(
                    delete(ProspectDomainCandidate).where(
                        ProspectDomainCandidate.id.in_(ids), ProspectDomainCandidate.status.in_(("checked", "dropped"))
                    ).execution_options(synchronize_session=False)
                )
                await session.commit()
            candidates += done.rowcount
            if len(ids) < BATCH:
                break
    if settings.prospect_waiting_retention_days > 0:  # a backlog the daily cap can never catch up with is let go
        cutoff = now - timedelta(days=settings.prospect_waiting_retention_days)
        while True:
            async with factory() as session:
                ids = list(
                    (
                        await session.execute(
                            select(ProspectDomainCandidate.id).where(
                                ProspectDomainCandidate.organization_id == org_id,
                                ProspectDomainCandidate.status == "waiting", ProspectDomainCandidate.detected_at < cutoff,
                            ).limit(BATCH)
                        )
                    ).scalars()
                )
            if not ids:
                break
            async with factory() as session:
                done = await session.execute(
                    delete(ProspectDomainCandidate).where(
                        ProspectDomainCandidate.id.in_(ids), ProspectDomainCandidate.status == "waiting"
                    ).execution_options(synchronize_session=False)
                )
                await session.commit()
            candidates += done.rowcount
            if len(ids) < BATCH:
                break
    if settings.prospect_untouched_retention_days > 0:
        cutoff = now - timedelta(days=settings.prospect_untouched_retention_days)
        while True:
            async with factory() as session:
                ids = list((await session.execute(_untouched(org_id, cutoff).with_only_columns(Prospect.id).limit(BATCH))).scalars())
            if not ids:
                break
            async with factory() as session:
                done = await session.execute(
                    delete(Prospect).where(Prospect.id.in_(ids), *_untouched_conditions(org_id, cutoff))
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
            prospects += done.rowcount
            if len(ids) < BATCH:
                break
    return candidates, prospects


def _untouched_conditions(org_id: uuid.UUID, cutoff: datetime) -> tuple:
    child = Prospect.__table__.alias("child")
    return (
        Prospect.organization_id == org_id, Prospect.source.in_(RUN_MADE_SOURCES), Prospect.status == "new",
        Prospect.version == 1, Prospect.owner_user_id.is_(None), Prospect.lead_id.is_(None),
        Prospect.email_revealed_at.is_(None), Prospect.phone_status.is_(None), Prospect.parent_prospect_id.is_(None),
        Prospect.created_at < cutoff,
        ~exists().where(ProspectCreditUse.prospect_id == Prospect.id),
        ~exists().where(child.c.parent_prospect_id == Prospect.id),
    )


def _untouched(org_id: uuid.UUID, cutoff: datetime):
    return select(Prospect).where(*_untouched_conditions(org_id, cutoff))


# ---------------------------------------------------------------- the loops


async def checks_and_cleanup(
    factory: SessionFactory, org_id: uuid.UUID, reader: WebsiteReader, *, pass_limit: Optional[int] = None
) -> None:
    """The part of each pass of the run loop that is about domains, for one company."""
    try:
        await check_due_candidates(factory, org_id, reader, pass_limit=pass_limit)
    except Exception as exc:  # noqa: BLE001 - the cleanup below and the next pass still happen
        logger.warning("Domain checks failed: %s", type(exc).__name__)
    try:
        await clean_up(factory, org_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Prospect cleanup failed: %s", type(exc).__name__)


async def _checks_today_all(factory: SessionFactory) -> int:
    async with factory() as session:
        return (
            await session.execute(
                select(func.count()).select_from(ProspectDomainCandidate).where(
                    ProspectDomainCandidate.last_checked_at >= credits.day_start_utc()
                )
            )
        ).scalar_one()


async def organizations_with_rows(factory: SessionFactory) -> list[uuid.UUID]:
    """
    Every company the pass must look at: those with a source switched on, and also those that switched
    everything off but still have source settings, candidates or run-made prospects (clean-up still applies).
    """
    async with factory() as session:
        found: set[uuid.UUID] = set()
        for query in (
            select(ProspectSourceSetting.organization_id).distinct(),
            select(ProspectDomainCandidate.organization_id).distinct(),
            select(Prospect.organization_id).where(Prospect.source.in_(RUN_MADE_SOURCES)).distinct(),
        ):
            found.update((await session.execute(query)).scalars())
    return sorted(found)


async def checks_and_cleanup_all(factory: SessionFactory, reader: WebsiteReader) -> None:
    """
    The domain part of each pass for every company. The server's total daily cap on website reads is shared out
    evenly: each company may read at most its share of what is left today in this pass, so the first company
    cannot use it all (the next pass shares out what is still left).
    """
    org_ids = await organizations_with_rows(factory)
    if not org_ids:
        return
    left = max(0, settings.prospect_domain_check_total_daily_cap - await _checks_today_all(factory))
    share = -(-left // len(org_ids))  # rounded up, so a small remainder is still used

    async def one(org_id: uuid.UUID) -> None:
        await checks_and_cleanup(factory, org_id, reader, pass_limit=share)

    await for_each_organization(org_ids, one, "Domain checks")


async def poll_loop(factory: SessionFactory, feed: NewregConnector, interval_seconds: int) -> None:
    while True:
        try:
            await poll_all_feeds(factory, feed)
        except Exception as exc:  # noqa: BLE001 - a bad poll must not end the loop for good (cancelling still does)
            logger.warning("Domain feed poll failed: %s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)
