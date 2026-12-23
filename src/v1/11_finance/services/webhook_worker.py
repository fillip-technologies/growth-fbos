"""
Background worker for verified Razorpay webhook events in `webhook_inbox` (Money plan step 7.5).

Off unless `WEBHOOK_INTERVAL_SECONDS` is set (dev and live share databases).

Rules:
- Disabled company (P7R.2 / P7R.11): excluded from the batch query so their events stay
  `pending` without blocking other companies' payments.
- Idempotent on `(organization_id, "razorpay", gateway_payment_id)`: duplicate `payment_link.paid`
  and `payment.captured` events never double-record a payment.
- Cancelled link or already-settled invoice (P7R.10): still record the payment; allocate up to
  the invoice's open balance in the same currency and leave the rest as unapplied customer advance.
- Retries (P7R.12): transient errors (DB errors, closed period, unavailable services) retry with
  exponential backoff (1 min doubling, max 6 h) up to 10 attempts before marking `failed`. Bad
  payload data fails immediately.
- Noise (P7R.13): an unmatched `payment.captured` without a link or `invoice_id` note is marked
  `ignored` (the matching `payment_link.paid` records the payment).
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from typing import Optional
import uuid

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import AsyncSessionLocal
from exceptions import (
    BooksLockedError,
    ConflictError,
    CrmUnavailableError,
    FinanceServiceError,
    NotFoundError,
    PeriodClosedError,
)
from finance.money import ZERO, as_float, money_quantum, round_money, to_decimal
from finance.receivables import settlement
from models.gateway import PaymentGatewaySettings
from models.invoice import Invoice
from models.payment import Payment
from models.payment_link import PaymentLink
from models.webhook import WebhookInbox
from schemas.common import Money
from schemas.gateway import WebhookEventListResponse, WebhookEventResponse
from schemas.payment import PaymentAllocationInput, PaymentCreate
from services import gateway_settings
from services.payment_service import PaymentService

logger = logging.getLogger("finance.webhook_worker")

SYSTEM_USER_ID = uuid.UUID(int=0)
BATCH_SIZE = 50
MAX_ATTEMPTS = 10
BACKOFF_BASE_SECONDS = 60
MAX_BACKOFF_SECONDS = 6 * 3600
HANDLED_EVENTS = ("payment_link.paid", "payment.captured")
PAYABLE_DOC_TYPES = ("tax_invoice", "debit_note")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _retry_delay(attempts: int) -> timedelta:
    seconds = min(BACKOFF_BASE_SECONDS * (2 ** max(0, attempts - 1)), MAX_BACKOFF_SECONDS)
    return timedelta(seconds=seconds)


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, (SQLAlchemyError, PeriodClosedError, BooksLockedError, CrmUnavailableError)):
        return True
    if isinstance(exc, FinanceServiceError) and exc.status_code >= 500:
        return True
    return False


def _minor_to_decimal(amount_minor, currency: str) -> Optional[Decimal]:
    if amount_minor is None or isinstance(amount_minor, bool):
        return None
    try:
        minor = Decimal(str(amount_minor))
    except (ValueError, ArithmeticError):
        return None
    if minor <= ZERO or minor != minor.to_integral_value():
        return None
    quantum = money_quantum(currency)
    return round_money(minor * quantum, currency)


def _payment_date(payment_entity: dict, fallback: datetime):
    created_at = payment_entity.get("created_at")
    if isinstance(created_at, (int, float)) and created_at > 0:
        return datetime.fromtimestamp(created_at, tz=timezone.utc).date()
    return fallback.date()


def _parse_uuid(value) -> Optional[uuid.UUID]:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _extract_entities(payload: dict) -> tuple[dict, dict]:
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    payment_entity = (inner.get("payment") or {}).get("entity") if isinstance(inner.get("payment"), dict) else {}
    link_entity = (inner.get("payment_link") or {}).get("entity") if isinstance(inner.get("payment_link"), dict) else {}
    return (
        payment_entity if isinstance(payment_entity, dict) else {},
        link_entity if isinstance(link_entity, dict) else {},
    )


async def _find_link_and_invoice(
    session: AsyncSession,
    org_id: uuid.UUID,
    link_entity: dict,
    payment_entity: dict,
    *,
    for_update: bool = True,
) -> tuple[Optional[PaymentLink], Optional[Invoice]]:
    link: Optional[PaymentLink] = None
    provider_link_id = link_entity.get("id")
    if provider_link_id:
        link = (
            await session.execute(
                select(PaymentLink).where(
                    PaymentLink.organization_id == org_id,
                    PaymentLink.provider == "razorpay",
                    PaymentLink.provider_link_id == str(provider_link_id),
                )
            )
        ).scalars().first()
        if link is not None:
            stmt = select(Invoice).where(Invoice.id == link.invoice_id, Invoice.organization_id == org_id)
            if for_update:
                stmt = stmt.with_for_update()
            invoice = (await session.execute(stmt)).scalars().first()
            return link, invoice

    for notes in (payment_entity.get("notes"), link_entity.get("notes")):
        if not isinstance(notes, dict):
            continue
        inv_id = _parse_uuid(notes.get("invoice_id"))
        if inv_id is None:
            continue
        stmt = select(Invoice).where(Invoice.id == inv_id, Invoice.organization_id == org_id)
        if for_update:
            stmt = stmt.with_for_update()
        invoice = (await session.execute(stmt)).scalars().first()
        if invoice is not None:
            return None, invoice

    return None, None


async def _record_error(
    session_factory: async_sessionmaker[AsyncSession],
    inbox_id: uuid.UUID,
    error: str,
    *,
    now: datetime,
    retryable: bool,
) -> str:
    async with session_factory() as session:
        row = await session.get(WebhookInbox, inbox_id)
        if row is None or row.status != "pending":
            return "skipped"
        attempts = (row.attempts or 0) + 1
        row.attempts = attempts
        row.last_error = error[:1000]
        if retryable and attempts < MAX_ATTEMPTS:
            row.status = "pending"
            row.next_attempt_at = now + _retry_delay(attempts)
            await session.commit()
            return "deferred"
        row.status = "failed"
        row.next_attempt_at = None
        await session.commit()
        return "failed"


async def _process_one(
    session_factory: async_sessionmaker[AsyncSession],
    inbox_id: uuid.UUID,
    now: datetime,
) -> str:
    """Process one pending inbox row in its own transaction.
    Returns one of: processed | ignored | deferred | skipped | failed."""
    try:
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(WebhookInbox)
                    .where(WebhookInbox.id == inbox_id)
                    .with_for_update(skip_locked=True)
                )
            ).scalars().first()
            if row is None or row.status != "pending":
                return "skipped"

            if row.organization_id is None:
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "Missing organization_id on webhook event"
                row.next_attempt_at = None
                await session.commit()
                return "failed"

            # Re-check enabled under lock in case the connection was toggled after batch selection.
            conn = await gateway_settings.get_by_org(session, row.organization_id)
            if conn is None or not conn.enabled:
                return "skipped"

            payload = row.payload if isinstance(row.payload, dict) else {}
            event_name = str(payload.get("event") or row.event_type or "").strip()
            row.event_type = event_name[:100] if event_name else None

            if event_name not in HANDLED_EVENTS:
                row.status = "ignored"
                row.processed_at = now
                row.last_error = None
                await session.commit()
                return "ignored"

            payment_entity, link_entity = _extract_entities(payload)
            gateway_payment_id = str(payment_entity.get("id") or "").strip()
            if not gateway_payment_id:
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "Missing payment entity id in webhook payload"
                row.next_attempt_at = None
                await session.commit()
                return "failed"

            existing_payment = (
                await session.execute(
                    select(Payment).where(
                        Payment.organization_id == row.organization_id,
                        Payment.gateway == "razorpay",
                        Payment.gateway_payment_id == gateway_payment_id,
                    )
                )
            ).scalars().first()
            if existing_payment is not None:
                link, _ = await _find_link_and_invoice(session, row.organization_id, link_entity, payment_entity)
                if link is not None and link.status == "active":
                    link.status = "paid"
                row.status = "processed"
                row.processed_at = now
                row.last_error = None
                row.next_attempt_at = None
                await session.commit()
                return "processed"

            currency = str(payment_entity.get("currency") or link_entity.get("currency") or "INR").strip().upper()
            amount = _minor_to_decimal(payment_entity.get("amount"), currency)
            if amount is None:
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "Missing or invalid payment amount in webhook payload"
                row.next_attempt_at = None
                await session.commit()
                return "failed"

            link, invoice = await _find_link_and_invoice(session, row.organization_id, link_entity, payment_entity)
            if invoice is None:
                # P7R.13: Razorpay sends payment.captured alongside payment_link.paid; an unmatched
                # payment.captured without a link or invoice_id note is noise, not a failure.
                if event_name == "payment.captured":
                    row.status = "ignored"
                    row.processed_at = now
                    row.last_error = "No matching payment link or invoice found"
                    row.next_attempt_at = None
                    await session.commit()
                    return "ignored"
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "No matching payment link or invoice found for this payment"
                row.next_attempt_at = None
                await session.commit()
                return "failed"

            # Mark the paid active link BEFORE recording payment so cancel_for_balance_change
            # does not overwrite status="paid" with "cancelled" or queue a pointless remote cancel.
            if link is not None and link.status == "active":
                link.status = "paid"
                await session.flush()

            allocations: list[PaymentAllocationInput] = []
            if (
                invoice.doc_type in PAYABLE_DOC_TYPES
                and invoice.status in settlement.OPEN_STATUSES
                and invoice.currency.upper() == currency
                and to_decimal(invoice.balance_due) > ZERO
            ):
                alloc_amount = min(amount, round_money(to_decimal(invoice.balance_due), currency))
                if alloc_amount > ZERO:
                    allocations.append(
                        PaymentAllocationInput(
                            invoice_id=invoice.id,
                            amount=Money(amount=as_float(alloc_amount), currency=currency),
                        )
                    )

            pay_create = PaymentCreate(
                client_id=invoice.client_id,
                received_on=_payment_date(payment_entity, row.received_at or now),
                amount=Money(amount=as_float(amount), currency=currency),
                method="gateway",
                gateway="razorpay",
                gateway_payment_id=gateway_payment_id,
                allocations=allocations,
            )

            try:
                async with session.begin_nested():
                    await PaymentService.record_payment(
                        session,
                        row.organization_id,
                        SYSTEM_USER_ID,
                        pay_create,
                        refresh_customer=False,
                    )
            except IntegrityError:
                # Concurrent worker already inserted this Razorpay payment id.
                pass

            row.status = "processed"
            row.processed_at = now
            row.last_error = None
            row.next_attempt_at = None
            row.attempts = (row.attempts or 0) + 1
            await session.commit()
            return "processed"
    except (FinanceServiceError, ValueError, SQLAlchemyError) as exc:
        err_msg = str(exc.detail.get("message") if isinstance(exc, FinanceServiceError) and isinstance(exc.detail, dict) else (exc.detail if isinstance(exc, FinanceServiceError) else exc))
        retryable = _is_retryable(exc)
        logger.warning("Webhook inbox row %s error (retryable=%s): %s", inbox_id, retryable, err_msg)
        return await _record_error(session_factory, inbox_id, err_msg, now=now, retryable=retryable)


async def process_pending_webhooks(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: Optional[datetime] = None,
    limit: int = BATCH_SIZE,
) -> dict[str, int]:
    """Process due pending Razorpay webhook events for enabled companies only (P7R.11)."""
    current = now or _utcnow()
    async with session_factory() as session:
        ids = list(
            (
                await session.execute(
                    select(WebhookInbox.id)
                    .join(
                        PaymentGatewaySettings,
                        and_(
                            PaymentGatewaySettings.organization_id == WebhookInbox.organization_id,
                            PaymentGatewaySettings.provider == "razorpay",
                            PaymentGatewaySettings.enabled.is_(True),
                        ),
                    )
                    .where(
                        WebhookInbox.provider == "razorpay",
                        WebhookInbox.status == "pending",
                        or_(WebhookInbox.next_attempt_at.is_(None), WebhookInbox.next_attempt_at <= current),
                    )
                    .order_by(WebhookInbox.received_at.asc(), WebhookInbox.id.asc())
                    .limit(limit)
                )
            ).scalars().all()
        )

    counts = {"processed": 0, "ignored": 0, "deferred": 0, "skipped": 0, "failed": 0}
    for inbox_id in ids:
        outcome = await _process_one(session_factory, inbox_id, current)
        counts[outcome] += 1
    return counts


async def _format_event(session: AsyncSession, org_id: uuid.UUID, row: WebhookInbox) -> WebhookEventResponse:
    payload = row.payload if isinstance(row.payload, dict) else {}
    payment_entity, link_entity = _extract_entities(payload)
    currency = str(payment_entity.get("currency") or link_entity.get("currency") or "INR").strip().upper()
    amount_dec = _minor_to_decimal(payment_entity.get("amount"), currency)
    _, invoice = await _find_link_and_invoice(session, org_id, link_entity, payment_entity, for_update=False)
    invoice_no = invoice.invoice_no if invoice is not None else None
    if invoice_no is None:
        for notes in (payment_entity.get("notes"), link_entity.get("notes")):
            if isinstance(notes, dict) and notes.get("invoice_no"):
                invoice_no = str(notes["invoice_no"])
                break
    return WebhookEventResponse(
        id=row.id,
        provider_event_id=row.provider_event_id,
        event_type=row.event_type or (str(payload.get("event")) if payload.get("event") else None),
        status=row.status,
        amount=f"{amount_dec:.2f}" if amount_dec is not None else None,
        currency=currency if amount_dec is not None else None,
        payment_id=str(payment_entity["id"]) if payment_entity.get("id") else None,
        invoice_no=invoice_no,
        attempts=row.attempts or 0,
        last_error=row.last_error,
        next_attempt_at=row.next_attempt_at,
        received_at=row.received_at,
        processed_at=row.processed_at,
    )


async def list_events(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    status: Optional[str] = None,
    limit: int = 50,
) -> WebhookEventListResponse:
    """List this company's Razorpay webhook events newest first, plus the failed count (P7R.12)."""
    query = select(WebhookInbox).where(
        WebhookInbox.organization_id == org_id,
        WebhookInbox.provider == "razorpay",
    )
    if status:
        query = query.where(WebhookInbox.status == status)
    query = query.order_by(WebhookInbox.received_at.desc(), WebhookInbox.id.desc()).limit(max(1, min(limit, 100)))
    rows = list((await session.execute(query)).scalars().all())
    failed_count = int(
        await session.scalar(
            select(func.count())
            .select_from(WebhookInbox)
            .where(
                WebhookInbox.organization_id == org_id,
                WebhookInbox.provider == "razorpay",
                WebhookInbox.status == "failed",
            )
        )
        or 0
    )
    return WebhookEventListResponse(
        data=[await _format_event(session, org_id, row) for row in rows],
        failed_count=failed_count,
    )


async def retry_event(session: AsyncSession, org_id: uuid.UUID, event_id: uuid.UUID) -> WebhookEventResponse:
    """Put a failed Razorpay event back into `pending` for the next worker sweep (P7R.12)."""
    row = (
        await session.execute(
            select(WebhookInbox).where(
                WebhookInbox.id == event_id,
                WebhookInbox.organization_id == org_id,
                WebhookInbox.provider == "razorpay",
            )
        )
    ).scalars().first()
    if row is None:
        raise NotFoundError("WEBHOOK_EVENT_NOT_FOUND", "Webhook event")
    if row.status != "failed":
        raise ConflictError("WEBHOOK_EVENT_NOT_FAILED", "Only failed webhook events can be retried.")
    row.status = "pending"
    row.attempts = 0
    row.last_error = None
    row.next_attempt_at = None
    await session.flush()
    return await _format_event(session, org_id, row)


async def run_forever(interval_seconds: int) -> None:
    while True:
        try:
            await process_pending_webhooks(AsyncSessionLocal)
        except (SQLAlchemyError, ValueError) as exc:
            logger.warning("Webhook worker sweep error: %s", exc)
        await asyncio.sleep(max(1, interval_seconds))


def start_webhook_loop(interval_seconds: int) -> asyncio.Task:
    task = asyncio.create_task(run_forever(interval_seconds))

    def _log_crash(done: asyncio.Task) -> None:
        if not done.cancelled() and done.exception():
            logger.error("Webhook worker loop stopped", exc_info=done.exception())

    task.add_done_callback(_log_crash)
    return task
