"""
Transactional outbox for automatic linked tasks pushed from Identity to Delivery (T5-4).
"""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import async_session_factory
from models.outbox import Outbox

logger = logging.getLogger("identity.outbox")

DELIVERY_API = "/api/delivery/v1"
UPSERT_EVENT = "delivery.linked_task.upsert.v1"
CLOSE_EVENT = "delivery.linked_task.close.v1"
ORG_INIT_EVENT = "delivery.organization.initialize.v1"
BATCH_SIZE = 50
BACKOFF_BASE_SECONDS = 30
MAX_BACKOFF_SECONDS = 1800


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_BASE_SECONDS * (2 ** max(0, attempts - 1)), MAX_BACKOFF_SECONDS))


def queue_linked_task(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    link_key: str,
    event_key: str,
    title: str,
    subject_type: str,
    subject_id: uuid.UUID,
    task_type_code: str = "task",
    owning_unit_id: Optional[uuid.UUID] = None,
    assignee_user_id: Optional[uuid.UUID] = None,
    assignee_rule: Optional[dict[str, Any]] = None,
    due_at: Optional[datetime] = None,
    due_in_days: Optional[int] = None,
    description: Optional[str] = None,
    created_by: Optional[uuid.UUID] = None,
) -> Outbox:
    body: dict[str, Any] = {
        "organization_id": str(organization_id),
        "link_key": link_key,
        "event_key": event_key,
        "title": title[:255],
        "task_type_code": task_type_code,
        "subject": {"type": subject_type, "id": str(subject_id)},
    }
    if owning_unit_id is not None:
        body["owning_unit_id"] = str(owning_unit_id)
    if assignee_user_id is not None:
        body["assignee_user_id"] = str(assignee_user_id)
    if assignee_rule is not None:
        body["assignee_rule"] = assignee_rule
    if due_at is not None:
        aware = due_at.replace(tzinfo=timezone.utc) if due_at.tzinfo is None else due_at
        body["due_at"] = aware.isoformat()
    if due_in_days is not None:
        body["due_in_days"] = due_in_days
    if description:
        body["description"] = description
    if created_by is not None:
        body["created_by"] = str(created_by)

    row = Outbox(
        organization_id=organization_id,
        event_type=UPSERT_EVENT,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=body,
    )
    session.add(row)
    return row


def queue_linked_task_close(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    link_key: str,
    outcome: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    note: Optional[str] = None,
) -> Outbox:
    body: dict[str, Any] = {
        "organization_id": str(organization_id),
        "link_key": link_key,
    }
    if outcome:
        body["outcome"] = outcome
    if actor_user_id is not None:
        body["actor_user_id"] = str(actor_user_id)
    if note:
        body["note"] = note

    row = Outbox(
        organization_id=organization_id,
        event_type=CLOSE_EVENT,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=body,
    )
    session.add(row)
    return row


def queue_org_initialization(session: AsyncSession, organization_id: uuid.UUID) -> Outbox:
    """Queue Delivery new-company initialization (W-T3: revenue_activities on by default for new companies)."""
    row = Outbox(
        organization_id=organization_id,
        event_type=ORG_INIT_EVENT,
        aggregate_type="organization",
        aggregate_id=organization_id,
        payload={"organization_id": str(organization_id)},
    )
    session.add(row)
    return row


async def _deliver_row(http: httpx.AsyncClient, internal_token: str, row: Outbox) -> Optional[str]:
    if row.event_type == UPSERT_EVENT:
        path = f"{DELIVERY_API}/internal/linked-tasks"
    elif row.event_type == CLOSE_EVENT:
        path = f"{DELIVERY_API}/internal/linked-tasks/close"
    else:
        path = f"{DELIVERY_API}/internal/organizations/initialize"
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    try:
        resp = await http.post(path, json=row.payload, headers=headers)
    except httpx.HTTPError as exc:
        return f"{type(exc).__name__}: {exc}"[:500]
    if resp.status_code < 300:
        return None
    if resp.status_code == 429 or resp.status_code >= 500 or resp.status_code == 404:
        return f"HTTP {resp.status_code}: {resp.text[:300]}"
    logger.warning("Identity outbox event %s permanently refused (%s): %s", row.id, resp.status_code, resp.text[:300])
    return None


async def relay_pending(
    session_factory: async_sessionmaker[AsyncSession],
    delivery_http: httpx.AsyncClient,
    internal_token: str,
    *,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        rows = list(
            (
                await session.execute(
                    select(Outbox)
                    .where(
                        Outbox.published_at.is_(None),
                        Outbox.event_type.in_((UPSERT_EVENT, CLOSE_EVENT, ORG_INIT_EVENT)),
                        or_(Outbox.next_attempt_at.is_(None), Outbox.next_attempt_at <= now),
                    )
                    .order_by(Outbox.created_at.asc(), Outbox.id.asc())
                    .limit(BATCH_SIZE)
                )
            ).scalars().all()
        )
        session.expunge_all()

    sent = 0
    deferred = 0
    for row in rows:
        err = await _deliver_row(delivery_http, internal_token, row)
        attempts = row.attempts + 1
        async with session_factory() as session:
            if err is None:
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(published_at=now, attempts=attempts, last_error=None, next_attempt_at=None)
                )
                sent += 1
            else:
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(attempts=attempts, last_error=err, next_attempt_at=now + _retry_delay(attempts))
                )
                deferred += 1
            await session.commit()
    return {"sent": sent, "deferred": deferred}


async def run_forever(
    delivery_http: httpx.AsyncClient,
    internal_token: str,
    interval_seconds: float = 5.0,
) -> None:
    while True:
        try:
            await relay_pending(async_session_factory, delivery_http, internal_token)
        except (SQLAlchemyError, httpx.HTTPError) as exc:
            logger.warning("Identity task outbox relay error: %s", exc)
        await asyncio.sleep(max(1.0, interval_seconds))


def log_if_stopped(done: asyncio.Task) -> None:
    """Attached to the relay task: an unexpected error ends it, so say so in the log."""
    if not done.cancelled() and done.exception():
        logger.error("Task outbox relay stopped", exc_info=done.exception())
