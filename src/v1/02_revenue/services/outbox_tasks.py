"""
Transactional outbox for automatic linked tasks pushed to Delivery (T5-2), and for the customer
copies Money keeps (services/customer_sync.py, Money plan phase 2).
Mutations write rows into `outbox` inside their own database transaction so saving a
lead, opportunity, quotation, contract or client never fails when Delivery or Money is unreachable.
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
import logging
from typing import Any, Optional
import uuid

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import async_session_factory
from models.client import Client
from models.client_service import ClientServiceRecord, ServiceProvider
from models.contract import Contract
from models.finance_settings import BillingSettings
from models.outbox import Outbox
from services import contract_term_sync, customer_sync

logger = logging.getLogger("revenue.outbox")

DELIVERY_API = "/api/delivery/v1"
UPSERT_EVENT = "delivery.linked_task.upsert.v1"
CLOSE_EVENT = "delivery.linked_task.close.v1"
BATCH_SIZE = 50
BACKOFF_BASE_SECONDS = 30
MAX_BACKOFF_SECONDS = 1800
CONTRACT_RENEWAL_WINDOW_DAYS = 30
# Default for finance_settings.subscription_renewal_task_days (an organization without a row uses it).
SUBSCRIPTION_RENEWAL_TASK_DAYS = 15
# The company setting can be at most 90 days (schemas/tax.py), so nothing further out is ever due.
SUBSCRIPTION_RENEWAL_MAX_DAYS = 90
# Renewals move by the day: looking for them once an hour is enough (the relay itself runs every few seconds).
RENEWAL_SCAN_EVERY = timedelta(hours=1)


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
    if assignee_user_id is not None:
        body["assignee_user_id"] = str(assignee_user_id)
    if assignee_rule is not None:
        body["assignee_rule"] = assignee_rule
    if due_at is not None:
        body["due_at"] = due_at.isoformat()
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


async def enqueue_due_contract_renewals(
    session: AsyncSession,
    *,
    organization_id: Optional[uuid.UUID] = None,
    today: Optional[date] = None,
    window_days: int = CONTRACT_RENEWAL_WINDOW_DAYS,
) -> int:
    """Queue upcoming contract renewal tasks within `end_date - window_days` (W5 table)."""
    today = today or date.today()
    horizon = today + timedelta(days=window_days)
    query = select(Contract, Client.owner_user_id).join(Client, Client.id == Contract.client_id).where(
        Contract.status == "active",
        Contract.end_date.is_not(None),
        Contract.end_date >= today,
        Contract.end_date <= horizon,
    )
    if organization_id is not None:
        query = query.where(Contract.organization_id == organization_id)

    rows = (await session.execute(query)).all()
    if not rows:
        return 0

    # Only the outbox rows of the contracts found, never the whole (ever-growing) outbox.
    existing_payloads = (
        await session.execute(
            select(Outbox.payload).where(
                Outbox.event_type == UPSERT_EVENT,
                Outbox.aggregate_type == "contract",
                Outbox.aggregate_id.in_([contract.id for contract, _ in rows]),
            )
        )
    ).scalars().all()
    existing_keys = {p.get("link_key") for p in existing_payloads if isinstance(p, dict) and p.get("link_key")}
    queued = 0
    for contract, client_owner_id in rows:
        key = f"revenue.contract:{contract.id}:renewal:{contract.end_date.isoformat()}"
        if key in existing_keys:
            continue
        due_day = max(today, contract.end_date - timedelta(days=7))
        due_at = datetime.combine(due_day, time(17, 0), tzinfo=timezone.utc)
        queue_linked_task(
            session,
            contract.organization_id,
            aggregate_type="contract",
            aggregate_id=contract.id,
            link_key=key,
            event_key="revenue.contract.renewal",
            title=f"Renewal: {contract.contract_no}",
            subject_type="revenue.contract",
            subject_id=contract.id,
            task_type_code="task",
            assignee_user_id=client_owner_id,
            assignee_rule={"type": "record_owner"},
            due_at=due_at,
        )
        queued += 1
    return queued


def subscription_renewal_link_key(record_id: uuid.UUID, renewal_date: date) -> str:
    """The linked-task key of one client subscription's renewal on one date."""
    return f"revenue.client_service:{record_id}:renewal:{renewal_date.isoformat()}"


async def enqueue_due_subscription_renewals(
    session: AsyncSession,
    *,
    organization_id: Optional[uuid.UUID] = None,
    today: Optional[date] = None,
) -> int:
    """Queue a renewal task for each active client subscription renewing within its company's
    `subscription_renewal_task_days` (default 15; 0 = off). Each renewal date is queued once."""
    today = today or date.today()
    query = (
        select(
            ClientServiceRecord,
            Client.name,
            Client.owner_user_id,
            ServiceProvider.name,
            BillingSettings.subscription_renewal_task_days,
        )
        .join(Client, Client.id == ClientServiceRecord.client_id)
        .join(ServiceProvider, ServiceProvider.id == ClientServiceRecord.provider_id)
        .outerjoin(BillingSettings, BillingSettings.organization_id == ClientServiceRecord.organization_id)
        .where(
            ClientServiceRecord.status == "active",
            ClientServiceRecord.renewal_date.is_not(None),
            ClientServiceRecord.renewal_date >= today,
            ClientServiceRecord.renewal_date <= today + timedelta(days=SUBSCRIPTION_RENEWAL_MAX_DAYS),
        )
    )
    if organization_id is not None:
        query = query.where(ClientServiceRecord.organization_id == organization_id)

    # The company's window is applied per row here, after the widest possible window in SQL.
    rows = []
    for record, client_name, client_owner_id, provider_name, setting in (await session.execute(query)).all():
        days = SUBSCRIPTION_RENEWAL_TASK_DAYS if setting is None else setting
        if days > 0 and record.renewal_date <= today + timedelta(days=days):
            rows.append((record, client_name, client_owner_id, provider_name))
    if not rows:
        return 0

    existing_payloads = (
        await session.execute(
            select(Outbox.payload).where(
                Outbox.event_type == UPSERT_EVENT,
                Outbox.aggregate_type == "client_service",
                Outbox.aggregate_id.in_([record.id for record, *_ in rows]),
            )
        )
    ).scalars().all()
    existing_keys = {p.get("link_key") for p in existing_payloads if isinstance(p, dict) and p.get("link_key")}
    queued = 0
    for record, client_name, client_owner_id, provider_name in rows:
        key = subscription_renewal_link_key(record.id, record.renewal_date)
        if key in existing_keys:
            continue
        due_day = max(today, record.renewal_date - timedelta(days=7))
        due_at = datetime.combine(due_day, time(17, 0), tzinfo=timezone.utc)
        how = "It renews automatically." if record.auto_renew else "It has to be renewed by hand."
        queue_linked_task(
            session,
            record.organization_id,
            aggregate_type="client_service",
            aggregate_id=record.id,
            link_key=key,
            event_key="revenue.client_service.renewal",
            title=f"Renew {record.name} for {client_name}",
            subject_type="revenue.client_service",
            subject_id=record.id,
            task_type_code="task",
            assignee_user_id=client_owner_id,
            assignee_rule={"type": "record_owner"},
            due_at=due_at,
            description=f"{provider_name} · renews on {record.renewal_date.isoformat()}. {how}",
        )
        queued += 1
    return queued


FINANCE_CUSTOMERS_PATH = "/api/finance/v1/internal/customers"
FINANCE_CONTRACT_TERMS_PATH = "/api/finance/v1/internal/subscriptions/contract-terms"


async def _send_to_finance(http: httpx.AsyncClient, headers: dict[str, str], row: Outbox) -> httpx.Response:
    if row.event_type == customer_sync.SYNC_EVENT:
        return await http.post(FINANCE_CUSTOMERS_PATH, json=row.payload, headers=headers)
    if row.event_type == contract_term_sync.SYNC_EVENT:
        return await http.post(FINANCE_CONTRACT_TERMS_PATH, json=row.payload, headers=headers)
    if row.event_type == contract_term_sync.DELETE_EVENT:
        return await http.delete(
            f"{FINANCE_CONTRACT_TERMS_PATH}/{row.payload['id']}",
            params={"organization_id": row.payload["organization_id"]},
            headers=headers,
        )
    return await http.delete(
        f"{FINANCE_CUSTOMERS_PATH}/{row.payload['id']}", params={"organization_id": row.payload["organization_id"]},
        headers=headers,
    )


async def _deliver_row(
    http: httpx.AsyncClient,
    internal_token: str,
    row: Outbox,
    finance_http: Optional[httpx.AsyncClient] = None,
) -> Optional[str]:
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    path = f"{DELIVERY_API}/internal/linked-tasks" if row.event_type == UPSERT_EVENT else f"{DELIVERY_API}/internal/linked-tasks/close"
    try:
        if row.event_type in customer_sync.EVENTS or row.event_type in contract_term_sync.EVENTS:
            if finance_http is None:
                return "Money is not set up"
            resp = await _send_to_finance(finance_http, headers, row)
        else:
            resp = await http.post(path, json=row.payload, headers=headers)
    except httpx.HTTPError as exc:
        return f"{type(exc).__name__}: {exc}"[:500]
    if resp.status_code < 300:
        return None
    if resp.status_code == 429 or resp.status_code >= 500 or resp.status_code == 404:
        return f"HTTP {resp.status_code}: {resp.text[:300]}"
    # Permanent 4xx should still stop infinite retries, log cleanly and mark handled/failed error
    logger.warning("Outbox event %s permanently refused (%s): %s", row.id, resp.status_code, resp.text[:300])
    return None


async def relay_pending(
    session_factory: async_sessionmaker[AsyncSession],
    delivery_http: httpx.AsyncClient,
    internal_token: str,
    *,
    now: Optional[datetime] = None,
    finance_http: Optional[httpx.AsyncClient] = None,
) -> dict[str, int]:
    """Deliver pending outbox rows to Delivery (and, given `finance_http`, customer copies to Money);
    returns `{sent, deferred}` counts."""
    event_types = (UPSERT_EVENT, CLOSE_EVENT) + (
        (customer_sync.EVENTS + contract_term_sync.EVENTS) if finance_http is not None else ()
    )
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        rows = list(
            (
                await session.execute(
                    select(Outbox)
                    .where(
                        Outbox.published_at.is_(None),
                        Outbox.event_type.in_(event_types),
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
        err = await _deliver_row(delivery_http, internal_token, row, finance_http)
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
    finance_http: Optional[httpx.AsyncClient] = None,
) -> None:
    last_renewal_scan: Optional[datetime] = None
    while True:
        try:
            now = datetime.now(timezone.utc)
            if last_renewal_scan is None or now - last_renewal_scan >= RENEWAL_SCAN_EVERY:
                async with async_session_factory() as session:
                    queued = await enqueue_due_contract_renewals(session)
                    queued += await enqueue_due_subscription_renewals(session)
                    if queued > 0:
                        await session.commit()
                last_renewal_scan = now
            await relay_pending(async_session_factory, delivery_http, internal_token, finance_http=finance_http)
        except (SQLAlchemyError, httpx.HTTPError) as exc:
            logger.warning("Revenue task outbox relay sweep error: %s", exc)
        await asyncio.sleep(max(1.0, interval_seconds))


def start_task_outbox_loop(
    delivery_http: httpx.AsyncClient,
    internal_token: str,
    interval_seconds: float,
    finance_http: Optional[httpx.AsyncClient] = None,
) -> asyncio.Task:
    task = asyncio.create_task(run_forever(delivery_http, internal_token, interval_seconds, finance_http))

    def _log_crash(done: asyncio.Task) -> None:
        if not done.cancelled() and done.exception():
            logger.error("Revenue task outbox loop stopped", exc_info=done.exception())

    task.add_done_callback(_log_crash)
    return task
