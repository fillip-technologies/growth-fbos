"""
The company run: new companies of one country from one registry become prospects (kind company).

How a run goes, and why:

- It is CLAIMED through the database before anything is asked (`claim_run`): a unique key allows one
  scheduled run per organization, source, country and India date, and a second unique key (`running_flag`)
  one running run per source and country, so two server processes, or the schedule and a person, never
  do the same run twice. A run whose process died (no progress for `prospect_run_stale_minutes`) is taken
  over; every write of a run names the take-over count it holds, so the old process cannot overwrite it.
- Its window of incorporation dates continues where the last finished run ended, a few days earlier (late
  registrations). A run stopped early (run size or call limit) records the part it did not fetch, and the
  next run does that part first, so nothing is skipped.
- Nothing stays open on the database during an HTTP call: every page is its own short transaction.
- OpenCorporates calls are counted before they are made (services/prospect_credits.reserve_call).
"""

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Awaitable, Callable, Optional
import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.prospect import Prospect, ProspectRun
from models.prospect import ProspectSourceSetting
from services import prospect_credits as credits
from services.client_matches import name_key
from services.db_retry import retry_on_conflict
from services.company_sources import (
    COMPANY_SOURCES,
    ONLY_COUNTRY,
    NEWEST_FIRST,
    OPENCORPORATES,
    UNORDERED,
    CompanyConnector,
    CompanyConnectors,
    CompanyPage,
    CompanyQuery,
    CompanyRecord,
    SourceAuthError,
    SourceBadResponse,
    SourceError,
    SourceRateLimited,
    SourceUnavailable,
)
from services.prospect_rules import BLOCKED, country_overrides, effective_rule
from services.prospect_service import fit
from services.prospect_sources import SourceFilters, enabled_sources, load_filters

logger = logging.getLogger("revenue.prospect_runs")

SessionFactory = Callable[[], AsyncSession]
# Gives a company's connectors, carrying its own keys as they are right now (services/provider_clients.connectors_for).
ConnectorsFor = Callable[[uuid.UUID], Awaitable[CompanyConnectors]]
RUNNING, DONE, FAILED, SKIPPED = "running", "done", "failed", "skipped"
IST = credits.IST


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def india_today(now: Optional[datetime] = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(IST).date()


class RunLost(Exception):
    """Another process took this run over: stop quietly, it is theirs now."""


class RunAlreadyRunning(Exception):
    """A person asked for a run while one of the same source and country is running."""


@dataclass(frozen=True)
class ClaimedRun:
    id: uuid.UUID
    organization_id: uuid.UUID
    source: str
    country: str
    takeovers: int
    window_from: date
    window_to: date
    chain_to: date
    # What an earlier attempt of this same run (taken over) already counted.
    found: int = 0
    created: int = 0
    already_known: int = 0
    filtered_out: int = 0
    calls_used: int = 0


def _claimed(run: ProspectRun) -> ClaimedRun:
    return ClaimedRun(
        id=run.id, organization_id=run.organization_id, source=run.source, country=run.country,
        takeovers=run.takeovers, window_from=run.window_from, window_to=run.window_to, chain_to=run.chain_to,
        found=run.found, created=run.created, already_known=run.already_known, filtered_out=run.filtered_out,
        calls_used=run.calls_used,
    )


# ---------------------------------------------------------------- the window


async def plan_window(
    session: AsyncSession, org_id: uuid.UUID, source: str, country: str, today: date
) -> tuple[date, date, date]:
    """(from, to, chain_to) of the next run: the unfinished part of the last one, else from a few days before it ended."""
    last = (
        await session.execute(
            select(ProspectRun)
            .where(
                ProspectRun.organization_id == org_id, ProspectRun.source == source, ProspectRun.country == country,
                ProspectRun.status == DONE,
            )
            .order_by(ProspectRun.started_at.desc(), ProspectRun.id.desc())
            .limit(1)
        )
    ).scalars().first()
    if last is None:
        return today - timedelta(days=settings.prospect_run_lookback_days), today, today
    if last.resume_from is not None and last.resume_to is not None:
        return last.resume_from, last.resume_to, last.chain_to
    window_from = min(last.chain_to - timedelta(days=settings.prospect_run_overlap_days), today)
    return window_from, today, today


# ---------------------------------------------------------------- claiming


async def _plan(
    factory: SessionFactory, org_id: uuid.UUID, source: str, country: str, today: date, manual: bool
) -> tuple[date, date, date, int]:
    """(window from, to, chain_to, sequence) for a new run. Read in a transaction of its own, closed before the claim."""
    async with factory() as session:
        window_from, window_to, chain_to = await plan_window(session, org_id, source, country, today)
        sequence = 0
        if manual:
            sequence = 1 + (
                await session.execute(
                    select(func.coalesce(func.max(ProspectRun.sequence), 0)).where(
                        ProspectRun.organization_id == org_id, ProspectRun.source == source,
                        ProspectRun.country == country, ProspectRun.run_date == today,
                    )
                )
            ).scalar_one()
    return window_from, window_to, chain_to, sequence


async def claim_run(
    factory: SessionFactory, org_id: uuid.UUID, source: str, country: str, *, today: date,
    manual_by: Optional[uuid.UUID] = None, skip_reason: Optional[str] = None,
) -> Optional[ClaimedRun]:
    """
    Claims a run, or None when it is not ours: the day's scheduled run exists, or another is running.
    A person's run (`manual_by`) raises RunAlreadyRunning instead. `skip_reason` records a run that is
    not going to happen (blocked country, no key) as `skipped`, once a day.

    The claiming transaction reads nothing before it writes: MariaDB fixes a transaction's snapshot at
    its first plain SELECT, and a duplicate key against a row committed after that snapshot is then
    reported as error 1020 instead of a duplicate. So the window is planned in a transaction of its own.
    Two processes inserting the same day's run at once can be picked as a deadlock victim; the loser then
    simply asks again and finds the other's run.
    """
    return await retry_on_conflict(
        lambda: _claim_once(factory, org_id, source, country, today=today, manual_by=manual_by, skip_reason=skip_reason)
    )


async def _claim_once(
    factory: SessionFactory, org_id: uuid.UUID, source: str, country: str, *, today: date,
    manual_by: Optional[uuid.UUID], skip_reason: Optional[str],
) -> Optional[ClaimedRun]:
    manual = manual_by is not None
    window_from, window_to, chain_to, sequence = await _plan(factory, org_id, source, country, today, manual)
    async with factory() as session:
        # An abandoned run (its process died) is taken over.
        cutoff = _now() - timedelta(minutes=settings.prospect_run_stale_minutes)
        taken = await session.execute(
            update(ProspectRun)
            .where(
                ProspectRun.organization_id == org_id, ProspectRun.source == source, ProspectRun.country == country,
                ProspectRun.running_flag == 1, ProspectRun.status == RUNNING, ProspectRun.heartbeat_at < cutoff,
            )
            .values(heartbeat_at=_now(), takeovers=ProspectRun.takeovers + 1, reason="taken_over")
            .execution_options(synchronize_session=False)
        )
        if taken.rowcount == 1:
            await session.commit()
            return await _running_run(factory, org_id, source, country)

        now = _now()
        run = ProspectRun(
            organization_id=org_id, source=source, country=country, run_date=today, sequence=sequence,
            running_flag=None if skip_reason else 1, status=SKIPPED if skip_reason else RUNNING, reason=skip_reason,
            trigger="manual" if manual else "schedule", started_by=manual_by, window_from=window_from,
            window_to=window_to, chain_to=chain_to, started_at=now, heartbeat_at=now,
            finished_at=now if skip_reason else None,
        )
        try:
            async with session.begin_nested():
                session.add(run)
        except IntegrityError:
            await session.rollback()
            if manual:
                raise RunAlreadyRunning() from None
            if skip_reason is not None:
                await _update_skip_reason(factory, org_id, source, country, today, skip_reason)
                return None
            return await _restart_skipped_run(factory, org_id, source, country, today, window_from, window_to, chain_to)
        claimed = _claimed(run)
        await session.commit()
        return None if skip_reason else claimed


async def _update_skip_reason(
    factory: SessionFactory, org_id: uuid.UUID, source: str, country: str, today: date, skip_reason: str,
) -> None:
    """Updates today's scheduled skipped row when the reason changed (no read before the write)."""
    async with factory() as session:
        await session.execute(
            update(ProspectRun)
            .where(
                ProspectRun.organization_id == org_id, ProspectRun.source == source, ProspectRun.country == country,
                ProspectRun.run_date == today, ProspectRun.sequence == 0, ProspectRun.trigger == "schedule",
                ProspectRun.status == SKIPPED, or_(ProspectRun.reason.is_(None), ProspectRun.reason != skip_reason),
            )
            .values(reason=skip_reason)
            .execution_options(synchronize_session=False)
        )
        await session.commit()


async def _restart_skipped_run(
    factory: SessionFactory, org_id: uuid.UUID, source: str, country: str, today: date,
    window_from: date, window_to: date, chain_to: date,
) -> Optional[ClaimedRun]:
    """
    Turns today's scheduled skipped row into a running one with a single conditional UPDATE (no read before the
    write). Returns the run only if this transaction changed it; if another run is running (unique running_flag),
    or it is no longer skipped, returns None.
    """
    now = _now()
    async with factory() as session:
        try:
            restarted = await session.execute(
                update(ProspectRun)
                .where(
                    ProspectRun.organization_id == org_id, ProspectRun.source == source, ProspectRun.country == country,
                    ProspectRun.run_date == today, ProspectRun.sequence == 0, ProspectRun.trigger == "schedule",
                    ProspectRun.status == SKIPPED,
                )
                .values(
                    running_flag=1, status=RUNNING, reason=None, started_at=now, heartbeat_at=now,
                    finished_at=None, window_from=window_from, window_to=window_to, chain_to=chain_to,
                )
                .execution_options(synchronize_session=False)
            )
        except IntegrityError:
            await session.rollback()
            return None
        if restarted.rowcount != 1:
            await session.rollback()
            return None
        await session.commit()
    return await _running_run(factory, org_id, source, country)


async def _running_run(factory: SessionFactory, org_id: uuid.UUID, source: str, country: str) -> ClaimedRun:
    async with factory() as session:
        run = (
            await session.execute(
                select(ProspectRun).where(
                    ProspectRun.organization_id == org_id, ProspectRun.source == source,
                    ProspectRun.country == country, ProspectRun.running_flag == 1,
                )
            )
        ).scalars().one()
        return _claimed(run)


# ---------------------------------------------------------------- one run


@dataclass
class RunState:
    found: int
    created: int
    already_known: int
    filtered_out: int
    calls_used: int
    # The incorporation date of the last dated record handled (kept or filtered out), to know where an early stop left off.
    last_date: Optional[date] = None
    stop_reason: Optional[str] = None
    # The window part not fetched when the run stopped early.
    resume: Optional[tuple[date, date]] = None
    seen_dates: list = field(default_factory=list)


def _passes_filters(record: CompanyRecord, filters: SourceFilters, today: date) -> bool:
    if record.incorporated_on is None or record.dissolved or record.incorporated_on > today:
        return False
    if filters.regions:
        place = " ".join(p for p in (record.region, record.city, record.address, record.postal_code) if p).casefold()
        if not any(region.casefold() in place for region in filters.regions):
            return False
    if filters.industry_keywords:
        text = f"{record.name} {record.industry or ''}".casefold()
        if not any(word.casefold() in text for word in filters.industry_keywords):
            return False
    return True


def _new_prospect(org_id: uuid.UUID, record: CompanyRecord) -> Prospect:
    details = {"company_type": record.company_type, "industry_codes": list(record.industry_codes[:10])}
    return Prospect(
        organization_id=org_id, kind="company", source=record.source, source_ref=fit("source_ref", record.source_ref),
        company_name=fit("company_name", record.name), name_key=fit("name_key", name_key(record.name)),
        registry_number=fit("registry_number", record.registry_number), jurisdiction=fit("jurisdiction", record.jurisdiction),
        country=record.country, region=fit("region", record.region), city=fit("city", record.city),
        address=fit("address", record.address), postal_code=fit("postal_code", record.postal_code),
        industry=fit("industry", record.industry), incorporated_on=record.incorporated_on, status="new", version=1,
        details={key: value for key, value in details.items() if value},
    )


async def _known_keys(
    session: AsyncSession, org_id: uuid.UUID, source: str, country: str, records: list[CompanyRecord]
) -> tuple[set[str], set[tuple[Optional[str], str]]]:
    """Of these records: the source refs already saved for this source, and the (jurisdiction, number) of any source."""
    refs = [record.source_ref for record in records]
    numbers = [record.registry_number for record in records]
    known_refs = set(
        (
            await session.execute(
                select(Prospect.source_ref).where(
                    Prospect.organization_id == org_id, Prospect.source == source, Prospect.source_ref.in_(refs)
                )
            )
        ).scalars()
    )
    known_registry = {
        (jurisdiction, number)
        for jurisdiction, number in (
            await session.execute(
                select(Prospect.jurisdiction, Prospect.registry_number).where(
                    Prospect.organization_id == org_id, Prospect.country == country,
                    Prospect.registry_number.in_(numbers),
                )
            )
        ).all()
    }
    return known_refs, known_registry


async def store_page(
    factory: SessionFactory, claimed: ClaimedRun, connector: CompanyConnector, filters: SourceFilters,
    page: CompanyPage, state: RunState, today: date,
) -> bool:
    """
    Makes the page's new companies into prospects and saves the run's counters, in one transaction.
    False when the run's size was reached part-way through the page (the rest is left for the next run).
    """
    # What is already saved is read in a transaction of its own, closed before the writing one starts: the
    # writing one then holds no snapshot, so a duplicate key against a row another process committed
    # meanwhile is reported as a duplicate (see claim_run).
    wanted = [record for record in page.records if _passes_filters(record, filters, today)]
    async with factory() as reading:
        known_refs, known_registry = await _known_keys(
            reading, claimed.organization_id, connector.source, claimed.country, wanted
        )
    before = dict(vars(state))

    async def write() -> bool:
        vars(state).update(before)  # a run again after a deadlock starts from the counters it started with
        refs, registry = set(known_refs), set(known_registry)
        return await _write_page(factory, claimed, filters, page, state, today, refs, registry)

    return await retry_on_conflict(write)


async def _write_page(
    factory: SessionFactory, claimed: ClaimedRun, filters: SourceFilters, page: CompanyPage, state: RunState,
    today: date, known_refs: set, known_registry: set,
) -> bool:
    room = True
    async with factory() as session:
        for record in page.records:
            if not _passes_filters(record, filters, today):
                state.filtered_out += 1
                if record.incorporated_on is not None and record.incorporated_on <= today:
                    state.last_date = record.incorporated_on  # handled: a stop after it must not read it again
                continue
            if state.created >= filters.max_new_per_run:
                room = False  # stopped here: last_date stays at the record before
                break
            key = (record.jurisdiction, record.registry_number)
            state.found += 1
            if record.source_ref in known_refs or key in known_registry:
                state.already_known += 1
            else:
                prospect = _new_prospect(claimed.organization_id, record)
                try:
                    async with session.begin_nested():
                        session.add(prospect)
                except IntegrityError:  # saved at the same moment by another process, or by another source
                    state.already_known += 1
                else:
                    state.created += 1
                known_refs.add(record.source_ref)
                known_registry.add(key)
            state.last_date = record.incorporated_on
        await _save_progress(session, claimed, state)
        await session.commit()
    return room


async def _save_progress(session: AsyncSession, claimed: ClaimedRun, state: RunState, **extra) -> None:
    """The counters (absolute values) and the heartbeat; RunLost when another process holds the run now."""
    done = await session.execute(
        update(ProspectRun)
        .where(ProspectRun.id == claimed.id, ProspectRun.takeovers == claimed.takeovers, ProspectRun.status == RUNNING)
        .values(
            found=state.found, created=state.created, already_known=state.already_known,
            filtered_out=state.filtered_out, calls_used=state.calls_used, heartbeat_at=_now(), **extra,
        )
        .execution_options(synchronize_session=False)
    )
    if done.rowcount != 1:
        await session.rollback()
        raise RunLost()


async def _finish(
    factory: SessionFactory, claimed: ClaimedRun, state: RunState, status: str, reason: Optional[str]
) -> None:
    async with factory() as session:
        resume_from, resume_to = state.resume if state.resume else (None, None)
        await _save_progress(
            session, claimed, state, status=status, reason=reason, running_flag=None, finished_at=_now(),
            resume_from=resume_from, resume_to=resume_to,
        )
        await session.commit()


def _windows(connector: CompanyConnector, claimed: ClaimedRun) -> list[tuple[date, date]]:
    """One window, or (a registry that cannot say in what order it answers) one day at a time, oldest first."""
    if connector.order != UNORDERED:
        return [(claimed.window_from, claimed.window_to)]
    days = (claimed.window_to - claimed.window_from).days
    return [(claimed.window_from + timedelta(days=n),) * 2 for n in range(days + 1)]


def _resume_after(connector: CompanyConnector, claimed: ClaimedRun, window: tuple[date, date], state: RunState) -> tuple[date, date]:
    """The part of the claimed window not fetched, when stopping inside `window` after `state.last_date`."""
    last = state.last_date
    if connector.order == UNORDERED:
        return window[0], claimed.window_to  # the day we were in, in full, and every later day
    if last is None:
        return claimed.window_from, claimed.window_to
    if connector.order == NEWEST_FIRST:
        return claimed.window_from, max(claimed.window_from, min(last, claimed.window_to))
    return min(claimed.window_to, max(last, claimed.window_from)), claimed.window_to


async def _reserve_call(factory: SessionFactory, org_id: uuid.UUID) -> uuid.UUID:
    """Counts an OpenCorporates call before it is made; CallLimitReached when a limit is reached."""
    async with factory() as session:  # the company's own limit, read and closed before the calls are counted
        monthly_limit = await credits.provider_limit(session, org_id, OPENCORPORATES)
    async with factory() as session:
        use = await credits.reserve_call(
            session, org_id, OPENCORPORATES, monthly_limit=monthly_limit,
            daily_limit=settings.opencorporates_daily_call_limit,
        )
        return use.id


async def _finish_call(factory: SessionFactory, use_id: uuid.UUID, made: bool) -> None:
    async with factory() as session:
        await credits.finish_call(session, use_id, made=made)


FAILURE_REASONS = {
    SourceAuthError: "auth_failed", SourceRateLimited: "rate_limited", SourceUnavailable: "unavailable",
    SourceBadResponse: "bad_response",
}


async def execute_run(
    factory: SessionFactory, claimed: ClaimedRun, connector: CompanyConnector, today: Optional[date] = None
) -> None:
    """Fetches the claimed run's window page by page and finishes the run row. Never raises a source's failure."""
    today = today or india_today()
    async with factory() as session:
        filters = await load_filters(session, claimed.organization_id, claimed.source)
    state = RunState(
        found=claimed.found, created=claimed.created, already_known=claimed.already_known,
        filtered_out=claimed.filtered_out, calls_used=claimed.calls_used,
    )
    try:
        stopped = await _fetch_windows(factory, claimed, connector, filters, state, today)
    except SourceError as exc:
        reason = next((text for kind, text in FAILURE_REASONS.items() if isinstance(exc, kind)), "unavailable")
        logger.warning("%s run for %s failed: %s", claimed.source, claimed.country, reason)
        await _finish_if_ours(factory, claimed, state, FAILED, reason)
        return
    except RunLost:
        logger.warning("%s run for %s was taken over by another process", claimed.source, claimed.country)
        return
    except Exception as exc:  # noqa: BLE001 - whatever else a provider's answer causes ends this run, not the loop
        logger.error("%s run for %s failed unexpectedly (%s)", claimed.source, claimed.country, type(exc).__name__)
        await _finish_if_ours(factory, claimed, state, FAILED, "error")
        return
    if not stopped:
        await _finish_if_ours(factory, claimed, state, DONE, None)
        return
    status = SKIPPED if (state.stop_reason == "call_limit" and state.calls_used == claimed.calls_used) else DONE
    await _finish_if_ours(factory, claimed, state, status, state.stop_reason)


async def _finish_if_ours(
    factory: SessionFactory, claimed: ClaimedRun, state: RunState, status: str, reason: Optional[str]
) -> None:
    """Finishes the run; when another process took it over meanwhile, there is nothing left to write."""
    try:
        await _finish(factory, claimed, state, status, reason)
    except RunLost:
        logger.warning("%s run for %s was taken over before it finished", claimed.source, claimed.country)


async def _fetch_windows(
    factory: SessionFactory, claimed: ClaimedRun, connector: CompanyConnector, filters: SourceFilters,
    state: RunState, today: date,
) -> bool:
    """Reads every window; True when it stopped early (`state.stop_reason`, `state.resume` say why and where)."""
    for window in _windows(connector, claimed):
        query = CompanyQuery(
            country=claimed.country, date_from=window[0], date_to=window[1], industry_codes=filters.industry_codes
        )
        cursor: Optional[int] = 1
        while cursor is not None:
            if state.created >= filters.max_new_per_run:
                return _stop(connector, claimed, window, state, "cap_reached")
            use_id = None
            if connector.counts_calls:
                try:
                    use_id = await _reserve_call(factory, claimed.organization_id)
                except credits.CallLimitReached:
                    return _stop(connector, claimed, window, state, "call_limit")
            try:
                page = await connector.fetch_page(query, cursor)
            except SourceUnavailable as exc:
                if use_id is not None:
                    await _finish_call(factory, use_id, made=exc.request_sent)
                state.calls_used += 1 if exc.request_sent else 0
                raise
            except SourceError:
                if use_id is not None:
                    await _finish_call(factory, use_id, made=True)
                state.calls_used += 1
                raise
            if use_id is not None:
                await _finish_call(factory, use_id, made=True)
            state.calls_used += 1
            room = await store_page(factory, claimed, connector, filters, page, state, today)
            if not room:
                return _stop(connector, claimed, window, state, "cap_reached")
            if page.truncated:
                return _stop(connector, claimed, window, state, "page_limit")
            cursor = page.next_cursor
    return False


def _stop(connector: CompanyConnector, claimed: ClaimedRun, window: tuple[date, date], state: RunState, reason: str) -> bool:
    state.stop_reason = reason
    state.resume = _resume_after(connector, claimed, window, state)
    return True


# ---------------------------------------------------------------- the daily loop and starting by hand


async def run_source_country(
    factory: SessionFactory, connectors_for: ConnectorsFor, org_id: uuid.UUID, source: str, country: str, *,
    today: Optional[date] = None,
) -> Optional[uuid.UUID]:
    """The scheduled run of one source and country; returns its id when this process ran it."""
    today = today or india_today()
    connector = (await connectors_for(org_id)).get(source)  # the company's keys, read just now
    skip = await _skip_reason(factory, org_id, connector, country)
    claimed = await claim_run(factory, org_id, source, country, today=today, skip_reason=skip)
    if claimed is None:
        return None
    if skip is not None or connector is None:
        # A stale run was taken over, but its key is now gone or its country blocked: end it without calling out.
        state = RunState(
            found=claimed.found, created=claimed.created, already_known=claimed.already_known,
            filtered_out=claimed.filtered_out, calls_used=claimed.calls_used,
        )
        await _finish_if_ours(factory, claimed, state, FAILED, skip or "not_configured")
        return None
    await execute_run(factory, claimed, connector, today)
    return claimed.id


async def _skip_reason(
    factory: SessionFactory, org_id: uuid.UUID, connector: Optional[CompanyConnector], country: str
) -> Optional[str]:
    if connector is None or not connector.configured:
        return "not_configured"
    if ONLY_COUNTRY.get(connector.source, country) != country:
        return "country_not_supported"
    async with factory() as session:
        rule = effective_rule(country, await country_overrides(session, org_id))
    return "country_blocked" if rule.rule == BLOCKED else None


async def run_due_sources(factory: SessionFactory, connectors_for: ConnectorsFor, org_id: uuid.UUID) -> int:
    """One pass over every enabled source and country of one company. One failing source never stops the others."""
    async with factory() as session:
        enabled = await enabled_sources(session, org_id)
    ran = 0
    for filters in enabled:
        if filters.source not in COMPANY_SOURCES:
            continue
        for country in filters.countries:
            try:
                if await run_source_country(factory, connectors_for, org_id, filters.source, country):
                    ran += 1
            except Exception as exc:  # noqa: BLE001 - one source or country failing never stops the others
                logger.warning("%s run for %s not finished: %s", filters.source, country, type(exc).__name__)
    return ran


async def organizations_with_a_source_on(factory: SessionFactory) -> list[uuid.UUID]:
    """Every company that has at least one source switched on (one query)."""
    async with factory() as session:
        return list(
            (
                await session.execute(
                    select(ProspectSourceSetting.organization_id)
                    .where(ProspectSourceSetting.enabled.is_(True))
                    .distinct()
                    .order_by(ProspectSourceSetting.organization_id)
                )
            ).scalars()
        )


async def for_each_organization(
    org_ids: list[uuid.UUID], work: Callable[[uuid.UUID], Awaitable[object]], what: str
) -> dict[uuid.UUID, object]:
    """
    Runs `work(org_id)` for every company, a few at a time (prospect_run_organizations_at_once). A company whose work
    fails, however oddly, is logged by id and skipped: it never stops another company's. Returns what each returned.
    """
    gate = asyncio.Semaphore(max(1, settings.prospect_run_organizations_at_once))
    results: dict[uuid.UUID, object] = {}

    async def one(org_id: uuid.UUID) -> None:
        async with gate:
            try:
                results[org_id] = await work(org_id)
            except Exception as exc:  # noqa: BLE001 - isolation: one company's failure never stops another's
                logger.warning("%s for organization %s not finished: %s", what, org_id, type(exc).__name__)

    await asyncio.gather(*(one(org_id) for org_id in org_ids))
    return results


async def run_all_organizations(factory: SessionFactory, connectors_for: ConnectorsFor) -> int:
    """One pass of the schedule over every company with a source on. Returns how many runs were made."""
    org_ids = await organizations_with_a_source_on(factory)
    results = await for_each_organization(
        org_ids, lambda org_id: run_due_sources(factory, connectors_for, org_id), "Prospect runs"
    )
    return sum(count for count in results.values() if isinstance(count, int))


async def start_manual_run(
    factory: SessionFactory, connectors: CompanyConnectors, org_id: uuid.UUID, user_id: uuid.UUID, source: str,
    country: str,
) -> tuple[ProspectRun, Callable[[], Awaitable[None]]]:
    """
    Claims a run for a person. Returns the run row and the coroutine function that executes it (the caller
    puts it in the background). Raises RunAlreadyRunning; the caller checks the key and the country first.
    """
    today = india_today()
    claimed = await claim_run(factory, org_id, source, country, today=today, manual_by=user_id)
    assert claimed is not None  # a manual claim returns a run or raises
    connector = connectors.get(source)

    async def execute() -> None:
        try:
            await execute_run(factory, claimed, connector, today)
        except Exception as exc:  # noqa: BLE001 - the run stays 'running' and is taken over when stale
            logger.warning("%s run for %s not finished: %s", source, country, type(exc).__name__)

    async with factory() as session:
        run = (await session.execute(select(ProspectRun).where(ProspectRun.id == claimed.id))).scalars().one()
    return run, execute


async def run_loop(
    factory: SessionFactory, connectors_for: ConnectorsFor, interval_seconds: int,
    after_pass: Optional[Callable[[], Awaitable[None]]] = None,
) -> None:
    while True:
        try:
            await run_all_organizations(factory, connectors_for)
        except Exception as exc:  # noqa: BLE001 - a bad pass must not end the loop for good (cancelling still does)
            logger.warning("Prospect run pass failed: %s", type(exc).__name__)
        try:
            if after_pass is not None:
                await after_pass()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Prospect after-pass work failed: %s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)


def report_stopped_loop(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Prospect run loop stopped", exc_info=task.exception())
