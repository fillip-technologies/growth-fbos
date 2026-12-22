"""
The background worker: sends the outbox (models/outbox.py) every `worker_interval_seconds`:
notifications to the communication service's /internal/notifications, activities for revenue's
timelines (services/revenue_activities.py) to revenue's /internal/activities, and billing milestones
reached (services/billing_milestones.py) to revenue's /internal/billing-milestones/reached.

Every environment shares one database, so only the live server runs it (the interval is 0
elsewhere): a worker on each developer's machine would send everyone's notifications several
times over. Communication ignores an event id it has seen, so a resend is harmless anyway.

Each run reads a batch and closes the transaction before calling communication, then records
the outcomes in a new one, so no database transaction waits on the network.
- accepted (2xx): sent;
- busy or down (429, 5xx, no connection): tried again later, waiting longer each time, and
  given up after a few attempts;
- refused (any other 4xx): failed at once, with communication's answer kept;
- older than a day before it could be sent (the worker was off): failed as stale, rather than
  telling people about something long past;
- nobody left to tell (a team without a head, or only the person who acted): skipped.
Sent, failed and skipped events are deleted after two weeks.

An event for revenue (an activity, a billing milestone) is a record, not an alert: it is never
dropped for being old, it is tried for longer, and a 404 without an error code (a revenue that
doesn't know the route yet, mid-deploy) is tried again rather than given up. Without a revenue
client they wait.

An event may name a unit instead of people (`unit_heads`): its head (or the n-th head up the
chain) is asked of identity just before sending, outside any transaction; identity being down
leaves the event for the next run. Each run first makes the tasks recurring rules are due for
(services/recurring.py), and every few minutes the worker also checks time limits
(services/sla_alerts.py) and opens and closes the months of ongoing projects (services/periods.py).
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Optional, Protocol
import uuid

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from exceptions import TeamMembersUnavailableError
from models.outbox import OutboxEvent
from services.assignees import PeopleDirectory
from services.billing_milestones import BILLING_MILESTONE_REACHED
from services.periods import sync_periods
from services.recurring import run_due_rules
from services.sla_alerts import check_time_limits

logger = logging.getLogger("delivery.outbox")

NOTIFICATIONS_PATH = "/internal/notifications"
ACTIVITIES_PATH = "/api/revenue/v1/internal/activities"
BILLING_MILESTONES_PATH = "/api/revenue/v1/internal/billing-milestones/reached"
AMC_USAGE_PATH = "/api/revenue/v1/internal/amcs/{amc_id}/usage"
AMC_USAGE_RECORD = "delivery.amc_usage.record.v1"
# Where in revenue each kind of event goes; any other is an activity.
_REVENUE_PATHS = {BILLING_MILESTONE_REACHED: BILLING_MILESTONES_PATH}
PENDING, SENT, FAILED, SKIPPED = "pending", "sent", "failed", "skipped"
COMMUNICATION, REVENUE = "communication", "revenue"
BATCH_SIZE = 50
MAX_ATTEMPTS = 8
# About a day of tries, at most an hour apart.
ACTIVITY_MAX_ATTEMPTS = 30
FIRST_RETRY = timedelta(seconds=30)
LONGEST_WAIT = timedelta(hours=1)
STALE_AFTER = timedelta(hours=24)
KEEP_FOR = timedelta(days=14)
# How often the worker checks time limits (it sends every `worker_interval_seconds`).
TIME_LIMIT_CHECK_SECONDS = 300
# What the worker adds to the event for communication, and keeps to itself.
_RECIPIENT_KEYS = ("unit_heads", "exclude_user_ids", "recipient_user_ids", "recipients_by_role")


class UnitHeads(Protocol):
    """Who heads a unit and the units above it: identity, through `IdentityClient.unit_heads`."""

    async def unit_heads(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> list[uuid.UUID]: ...


@dataclass(frozen=True)
class Outcome:
    status: str  # SENT, FAILED, SKIPPED, or PENDING to try again
    error: Optional[str] = None


def retry_wait(attempts: int) -> timedelta:
    """30 s after the first failed attempt, doubling each time, at most an hour."""
    return min(FIRST_RETRY * 2 ** (attempts - 1), LONGEST_WAIT)


async def _recipients(heads: UnitHeads, event: OutboxEvent) -> tuple[list[str], dict[str, list[str]]]:
    """
    Whom the event names, less whoever acted: the people always told (rows saved before the
    settings existed list everyone here) and the people by role, with the unit head the row asks
    for added as the `unit_head` role. Communication keeps the roles the organization chose.
    """
    payload = event.payload
    excluded = set(payload.get("exclude_user_ids", []))
    always = sorted(set(payload.get("recipient_user_ids", [])) - excluded)
    roles = {role: sorted(set(ids) - excluded) for role, ids in payload.get("recipients_by_role", {}).items()}
    spec = payload.get("unit_heads")
    if spec:
        chain = await heads.unit_heads(event.organization_id, uuid.UUID(spec["unit_id"]))
        if len(chain) > spec["skip"] and str(chain[spec["skip"]]) not in excluded:
            roles["unit_head"] = sorted({*roles.get("unit_head", []), str(chain[spec["skip"]])})
    return always, {role: ids for role, ids in roles.items() if ids}


async def _deliver(http: httpx.AsyncClient, internal_token: str, heads: UnitHeads, event: OutboxEvent) -> Outcome:
    try:
        always, roles = await _recipients(heads, event)
    except TeamMembersUnavailableError:
        return Outcome(PENDING, "Identity couldn't name the team's head")
    if not always and not roles:
        return Outcome(SKIPPED, "Nobody to tell")
    payload = {
        **{key: value for key, value in event.payload.items() if key not in _RECIPIENT_KEYS},
        "recipient_user_ids": always,
        "recipients_by_role": roles,
        "organization_id": str(event.organization_id),
        "event_type": event.event_type,
        "source_event_id": str(event.id),
    }
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    try:
        response = await http.post(NOTIFICATIONS_PATH, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return Outcome(PENDING, f"{type(exc).__name__}: {exc}"[:500])
    if response.status_code < 300:
        return Outcome(SENT)
    error = f"{response.status_code}: {response.text[:400]}"
    if response.status_code == 429 or response.status_code >= 500:
        return Outcome(PENDING, error)
    return Outcome(FAILED, error)


def _detail_code(response: httpx.Response) -> Optional[str]:
    """The error code of a `{detail: {code}}` answer (revenue's), if it carries one."""
    try:
        body = response.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


async def _deliver_activity(revenue: httpx.AsyncClient, internal_token: str, event: OutboxEvent) -> Outcome:
    if event.event_type == AMC_USAGE_RECORD:
        amc_id = event.payload.get("amc_id")
        if not amc_id:
            return Outcome(FAILED, "Missing amc_id in AMC usage outbox payload")
        url = AMC_USAGE_PATH.format(amc_id=amc_id)
        payload = {
            "organization_id": str(event.organization_id),
            "kind": event.payload["kind"],
            "quantity": event.payload.get("quantity", 1),
            "source": event.payload.get("source", "ticket"),
            "source_id": event.payload["source_id"],
            "used_on": event.payload["used_on"],
        }
    else:
        url = _REVENUE_PATHS.get(event.event_type, ACTIVITIES_PATH)
        payload = {**event.payload, "organization_id": str(event.organization_id), "source_event_id": str(event.id)}
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    try:
        response = await revenue.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return Outcome(PENDING, f"{type(exc).__name__}: {exc}"[:500])
    if response.status_code < 300:
        return Outcome(SENT)
    error = f"{response.status_code}: {response.text[:400]}"
    if response.status_code == 429 or response.status_code >= 500:
        return Outcome(PENDING, error)
    if response.status_code == 404 and _detail_code(response) is None:
        return Outcome(PENDING, error)
    return Outcome(FAILED, error)


async def _record(session: AsyncSession, event: OutboxEvent, outcome: Outcome, now: datetime) -> None:
    values: dict = {"last_error": outcome.error}
    if outcome.status == PENDING:
        attempts = event.attempts + 1
        values["attempts"] = attempts
        if attempts >= (ACTIVITY_MAX_ATTEMPTS if event.destination == REVENUE else MAX_ATTEMPTS):
            values.update(status=FAILED, finished_at=now)
        else:
            values["next_attempt_at"] = now + retry_wait(attempts)
    else:
        values.update(status=outcome.status, attempts=event.attempts + 1, finished_at=now)
    await session.execute(update(OutboxEvent).where(OutboxEvent.id == event.id).values(**values))


def _created(event: OutboxEvent) -> datetime:
    created = event.created_at
    return created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created


async def send_pending(
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    internal_token: str,
    heads: UnitHeads,
    now: Optional[datetime] = None,
    revenue: Optional[httpx.AsyncClient] = None,
) -> int:
    """One run: sends the events that are due, records how each went, and clears out old ones. Returns how many were sent."""
    now = now or datetime.now(timezone.utc)
    due_query = select(OutboxEvent).where(OutboxEvent.status == PENDING, OutboxEvent.next_attempt_at <= now)
    if revenue is None:
        due_query = due_query.where(OutboxEvent.destination != REVENUE)  # they wait for a revenue client
    async with session_factory() as session:
        due = list(
            (await session.execute(due_query.order_by(OutboxEvent.created_at, OutboxEvent.id).limit(BATCH_SIZE))).scalars().all()
        )
        session.expunge_all()

    outcomes: list[tuple[OutboxEvent, Outcome]] = []
    for event in due:
        if event.destination == REVENUE:
            outcomes.append((event, await _deliver_activity(revenue, internal_token, event)))
        elif now - _created(event) > STALE_AFTER:
            outcomes.append((event, Outcome(FAILED, "Stale: not sent within a day")))
        else:
            outcomes.append((event, await _deliver(http, internal_token, heads, event)))

    async with session_factory() as session:
        for event, outcome in outcomes:
            await _record(session, event, outcome, now)
        await session.execute(
            delete(OutboxEvent).where(OutboxEvent.status != PENDING, OutboxEvent.created_at < now - KEEP_FOR)
        )
        await session.commit()

    sent = sum(1 for _, outcome in outcomes if outcome.status == SENT)
    failed = [(event.id, outcome.error) for event, outcome in outcomes if outcome.status == FAILED]
    if failed:
        logger.warning("Outbox events given up: %s", failed)
    return sent


async def run_worker(
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    internal_token: str,
    heads: UnitHeads,
    people: PeopleDirectory,
    interval_seconds: int,
    revenue: Optional[httpx.AsyncClient] = None,
    revenue_lookup=None,
    people_hr=None,
) -> None:
    logger.info(
        "Delivery worker on: recurring tasks and notifications every %d s, time limits every %d s",
        interval_seconds, TIME_LIMIT_CHECK_SECONDS,
    )
    last_check: Optional[float] = None
    while True:
        try:
            if last_check is None or time.monotonic() - last_check >= TIME_LIMIT_CHECK_SECONDS:
                last_check = time.monotonic()
                await check_time_limits(session_factory)
                await sync_periods(session_factory)
            await run_due_rules(session_factory, people, revenue=revenue_lookup, people_hr=people_hr)
            await send_pending(session_factory, http, internal_token, heads, revenue=revenue)
        except SQLAlchemyError as exc:
            # The database was unreachable this time: the work waits for the next run.
            logger.warning("Delivery worker run skipped: %s", exc)
        await asyncio.sleep(interval_seconds)


def _report_stopped(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Delivery worker stopped", exc_info=task.exception())


def start_worker(
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    internal_token: str,
    heads: UnitHeads,
    people: PeopleDirectory,
    interval_seconds: int,
    revenue: Optional[httpx.AsyncClient] = None,
    revenue_lookup=None,
    people_hr=None,
) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(
        run_worker(
            session_factory,
            http,
            internal_token,
            heads,
            people,
            interval_seconds,
            revenue,
            revenue_lookup=revenue_lookup,
            people_hr=people_hr,
        )
    )
    task.add_done_callback(_report_stopped)
    return task
