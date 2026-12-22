"""
Transactional outbox worker for events Money relays to other services (Assets and Revenue).

Writes happen inside the caller's database transaction via `queue_event`, so saving a vendor
never fails when Assets or Revenue is unreachable. Transient errors (network, 404, 429, 5xx)
retry with exponential backoff; permanent 4xx errors are logged and parked (marked with
`published_at` and `last_error` so they stop retrying and stay visible).
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import AsyncSessionLocal
from models.outbox import Outbox

logger = logging.getLogger("finance.outbox")

VENDOR_ASSETS_UPSERT = "assets.vendor.upsert.v1"
VENDOR_REVENUE_UPSERT = "revenue.service_provider.upsert.v1"
DELIVERY_LINKED_TASK_UPSERT = "delivery.linked_task.upsert.v1"
RAZORPAY_PAYMENT_LINK_CANCEL = "razorpay.payment_link.cancel.v1"

ASSETS_VENDORS_PATH = "/api/assets/v1/internal/vendors"
REVENUE_PROVIDERS_PATH = "/api/revenue/v1/internal/service-providers"
DELIVERY_LINKED_TASKS_PATH = "/api/delivery/v1/internal/linked-tasks"

BATCH_SIZE = 50
BACKOFF_BASE_SECONDS = 30
MAX_BACKOFF_SECONDS = 1800


@dataclass(frozen=True)
class DeliveryOutcome:
    status: str  # "sent" | "deferred" | "parked"
    error: Optional[str] = None


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(BACKOFF_BASE_SECONDS * (2 ** max(0, attempts - 1)), MAX_BACKOFF_SECONDS))


def queue_event(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    payload: dict,
) -> Outbox:
    row = Outbox(
        id=uuid.uuid4(),
        organization_id=organization_id,
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload,
    )
    session.add(row)
    return row


def _route_for(event_type: str, targets: dict[str, Optional[httpx.AsyncClient]]) -> tuple[Optional[httpx.AsyncClient], Optional[str]]:
    if event_type == VENDOR_ASSETS_UPSERT:
        return targets.get("assets"), ASSETS_VENDORS_PATH
    if event_type == VENDOR_REVENUE_UPSERT:
        return targets.get("revenue"), REVENUE_PROVIDERS_PATH
    if event_type == DELIVERY_LINKED_TASK_UPSERT:
        return targets.get("delivery"), DELIVERY_LINKED_TASKS_PATH
    return None, None


async def _deliver_row(
    targets: dict[str, Optional[httpx.AsyncClient]],
    internal_token: str,
    row: Outbox,
) -> DeliveryOutcome:
    client, path = _route_for(row.event_type, targets)
    if path is None:
        msg = f"Unknown outbox event type: {row.event_type}"
        logger.warning("Finance outbox event %s parked: %s", row.id, msg)
        return DeliveryOutcome("parked", msg)
    if client is None:
        return DeliveryOutcome("deferred", f"Target service not configured for {row.event_type}")
    headers = {"X-FBOS-Internal-Token": internal_token} if internal_token else {}
    try:
        resp = await client.post(path, json=row.payload, headers=headers)
    except httpx.HTTPError as exc:
        return DeliveryOutcome("deferred", f"{type(exc).__name__}: {exc}"[:500])
    if resp.status_code < 300:
        return DeliveryOutcome("sent")
    err = f"HTTP {resp.status_code}: {resp.text[:300]}"
    if resp.status_code == 429 or resp.status_code >= 500 or resp.status_code == 404:
        return DeliveryOutcome("deferred", err)
    logger.warning("Finance outbox event %s permanently refused (%s): %s", row.id, resp.status_code, resp.text[:300])
    return DeliveryOutcome("parked", err)


async def _deliver_payment_link_cancel(
    session_factory: async_sessionmaker[AsyncSession],
    razorpay_client,
    row: Outbox,
) -> DeliveryOutcome:
    """Cancel a superseded/settled Razorpay payment link outside the accounting transaction."""
    from exceptions import EncryptionUnavailableError, GatewayRequestError
    from models.payment_link import PaymentLink
    from services import crypto, gateway_settings

    if razorpay_client is None:
        return DeliveryOutcome("deferred", "Razorpay client not configured")

    payload = row.payload or {}
    provider_link_id = payload.get("provider_link_id")
    if not provider_link_id:
        return DeliveryOutcome("parked", "Missing provider_link_id in outbox payload")

    async with session_factory() as session:
        conn = await gateway_settings.get_by_org(session, row.organization_id)
        if conn is None or not conn.key_id or not conn.key_secret_encrypted:
            return DeliveryOutcome("parked", "Razorpay credentials not configured")
        try:
            key_id = conn.key_id
            key_secret = crypto.decrypt(conn.key_secret_encrypted)
        except EncryptionUnavailableError:
            return DeliveryOutcome("deferred", "FIELD_ENCRYPTION_KEY unavailable")

    try:
        cancelled = await razorpay_client.cancel_payment_link(key_id, key_secret, str(provider_link_id))
    except GatewayRequestError as exc:
        return DeliveryOutcome("deferred", str(exc.detail)[:500])

    if not cancelled:
        # P7R.10: Razorpay refused the cancel (400) — the customer may have already paid.
        link_id_raw = payload.get("payment_link_id")
        if link_id_raw:
            async with session_factory() as session:
                link = await session.get(PaymentLink, uuid.UUID(str(link_id_raw)))
                if link is not None and link.organization_id == row.organization_id:
                    link.cancel_reason = "not cancellable at gateway"
                    await session.commit()
    return DeliveryOutcome("sent")


async def relay_pending(
    session_factory: async_sessionmaker[AsyncSession],
    targets: dict[str, Optional[httpx.AsyncClient]],
    internal_token: str,
    *,
    now: Optional[datetime] = None,
    razorpay_client=None,
) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    async with session_factory() as session:
        # Track pending rows per (aggregate_type, aggregate_id, event_type) in order so a deferred
        # older event blocks newer versions for the same target from overtaking it (R4.3).
        all_pending = (
            await session.execute(
                select(Outbox.aggregate_type, Outbox.aggregate_id, Outbox.event_type, Outbox.created_at, Outbox.id)
                .where(Outbox.published_at.is_(None))
                .order_by(Outbox.created_at.asc(), Outbox.id.asc())
            )
        ).all()
        pending_by_key: dict[tuple, list[uuid.UUID]] = {}
        for agg_type, agg_id, evt_type, _created_at, rid in all_pending:
            pending_by_key.setdefault((agg_type, agg_id, evt_type), []).append(rid)

        rows = list(
            (
                await session.execute(
                    select(Outbox)
                    .where(
                        Outbox.published_at.is_(None),
                        or_(Outbox.next_attempt_at.is_(None), Outbox.next_attempt_at <= now),
                    )
                    .order_by(Outbox.created_at.asc(), Outbox.id.asc())
                    .limit(BATCH_SIZE)
                )
            ).scalars().all()
        )
        session.expunge_all()

    counts = {"sent": 0, "deferred": 0, "parked": 0}
    blocked_keys: set[tuple] = set()
    for row in rows:
        key = (row.aggregate_type, row.aggregate_id, row.event_type)
        queue = pending_by_key.get(key) or []
        if key in blocked_keys or not queue or queue[0] != row.id:
            continue
        if row.event_type == RAZORPAY_PAYMENT_LINK_CANCEL:
            outcome = await _deliver_payment_link_cancel(session_factory, razorpay_client, row)
        else:
            outcome = await _deliver_row(targets, internal_token, row)
        attempts = row.attempts + 1
        async with session_factory() as session:
            if outcome.status == "sent":
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(published_at=now, attempts=attempts, last_error=None, next_attempt_at=None)
                )
                queue.pop(0)
            elif outcome.status == "parked":
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(published_at=now, attempts=attempts, last_error=outcome.error, next_attempt_at=None)
                )
                queue.pop(0)
            else:
                blocked_keys.add(key)
                await session.execute(
                    update(Outbox)
                    .where(Outbox.id == row.id)
                    .values(attempts=attempts, last_error=outcome.error, next_attempt_at=now + _retry_delay(attempts))
                )
            await session.commit()
        counts[outcome.status] += 1
    return counts


async def run_forever(
    targets: dict[str, Optional[httpx.AsyncClient]],
    internal_token: str,
    interval_seconds: float = 5.0,
    razorpay_client=None,
) -> None:
    while True:
        try:
            await relay_pending(AsyncSessionLocal, targets, internal_token, razorpay_client=razorpay_client)
        except (SQLAlchemyError, httpx.HTTPError) as exc:
            logger.warning("Finance outbox relay sweep error: %s", exc)
        await asyncio.sleep(max(1.0, interval_seconds))


def start_outbox_loop(
    targets: dict[str, Optional[httpx.AsyncClient]],
    internal_token: str,
    interval_seconds: float,
    razorpay_client=None,
) -> asyncio.Task:
    task = asyncio.create_task(run_forever(targets, internal_token, interval_seconds, razorpay_client=razorpay_client))

    def _log_crash(done: asyncio.Task) -> None:
        if not done.cancelled() and done.exception():
            logger.error("Finance outbox loop stopped", exc_info=done.exception())

    task.add_done_callback(_log_crash)
    return task
