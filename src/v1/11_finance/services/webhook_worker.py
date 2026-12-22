"""
Background worker for verified Razorpay webhook events in `webhook_inbox` (Money plan step 7.5).

Off unless `WEBHOOK_INTERVAL_SECONDS` is set (dev and live share databases).

Rules:
- Disabled company (P7R.2): keep events `pending` so nothing is dropped while switched off.
- Idempotent on `(organization_id, "razorpay", gateway_payment_id)`: duplicate `payment_link.paid`
  and `payment.captured` events never double-record a payment.
- Cancelled link or already-settled invoice (P7R.10): still record the payment; allocate up to
  the invoice's open balance in the same currency and leave the rest as unapplied customer advance.
- Failures stay in `webhook_inbox` with `status="failed"` and `last_error`.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import logging
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import AsyncSessionLocal
from exceptions import FinanceServiceError
from finance.money import ZERO, as_float, money_quantum, round_money, to_decimal
from finance.receivables import settlement
from models.invoice import Invoice
from models.payment import Payment
from models.payment_link import PaymentLink
from models.webhook import WebhookInbox
from schemas.common import Money
from schemas.payment import PaymentAllocationInput, PaymentCreate
from services import gateway_settings
from services.payment_service import PaymentService

logger = logging.getLogger("finance.webhook_worker")

SYSTEM_USER_ID = uuid.UUID(int=0)
BATCH_SIZE = 50
HANDLED_EVENTS = ("payment_link.paid", "payment.captured")
PAYABLE_DOC_TYPES = ("tax_invoice", "debit_note")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


async def _find_link_and_invoice(
    session: AsyncSession,
    org_id: uuid.UUID,
    link_entity: dict,
    payment_entity: dict,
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
            invoice = (
                await session.execute(
                    select(Invoice)
                    .where(Invoice.id == link.invoice_id, Invoice.organization_id == org_id)
                    .with_for_update()
                )
            ).scalars().first()
            return link, invoice

    for notes in (payment_entity.get("notes"), link_entity.get("notes")):
        if not isinstance(notes, dict):
            continue
        inv_id = _parse_uuid(notes.get("invoice_id"))
        if inv_id is None:
            continue
        invoice = (
            await session.execute(
                select(Invoice)
                .where(Invoice.id == inv_id, Invoice.organization_id == org_id)
                .with_for_update()
            )
        ).scalars().first()
        if invoice is not None:
            return None, invoice

    return None, None


async def _mark_failed(
    session_factory: async_sessionmaker[AsyncSession],
    inbox_id: uuid.UUID,
    error: str,
) -> None:
    async with session_factory() as session:
        row = await session.get(WebhookInbox, inbox_id)
        if row is not None and row.status == "pending":
            row.status = "failed"
            row.attempts = (row.attempts or 0) + 1
            row.last_error = error[:1000]
            row.next_attempt_at = None
            await session.commit()


async def _process_one(
    session_factory: async_sessionmaker[AsyncSession],
    inbox_id: uuid.UUID,
    now: datetime,
) -> str:
    """Process one pending inbox row in its own transaction.
    Returns one of: processed | ignored | skipped | failed."""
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
                await session.commit()
                return "failed"

            # P7R.2: keep events of a disabled company pending (never drop them).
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

            inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
            payment_entity = ((inner.get("payment") or {}).get("entity")) if isinstance(inner.get("payment"), dict) else {}
            link_entity = ((inner.get("payment_link") or {}).get("entity")) if isinstance(inner.get("payment_link"), dict) else {}
            if not isinstance(payment_entity, dict):
                payment_entity = {}
            if not isinstance(link_entity, dict):
                link_entity = {}

            gateway_payment_id = str(payment_entity.get("id") or "").strip()
            if not gateway_payment_id:
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "Missing payment entity id in webhook payload"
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
                await session.commit()
                return "processed"

            currency = str(payment_entity.get("currency") or link_entity.get("currency") or "INR").strip().upper()
            amount = _minor_to_decimal(payment_entity.get("amount"), currency)
            if amount is None:
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "Missing or invalid payment amount in webhook payload"
                await session.commit()
                return "failed"

            link, invoice = await _find_link_and_invoice(session, row.organization_id, link_entity, payment_entity)
            if invoice is None:
                row.status = "failed"
                row.attempts = (row.attempts or 0) + 1
                row.last_error = "No matching payment link or invoice found for this payment"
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
            row.attempts = (row.attempts or 0) + 1
            await session.commit()
            return "processed"
    except (FinanceServiceError, ValueError, SQLAlchemyError) as exc:
        err_msg = str(exc.detail) if isinstance(exc, FinanceServiceError) else str(exc)
        logger.warning("Failed to process webhook inbox row %s: %s", inbox_id, err_msg)
        await _mark_failed(session_factory, inbox_id, err_msg)
        return "failed"


async def process_pending_webhooks(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: Optional[datetime] = None,
    limit: int = BATCH_SIZE,
) -> dict[str, int]:
    """Process due pending Razorpay webhook events from `webhook_inbox`."""
    current = now or _utcnow()
    async with session_factory() as session:
        ids = list(
            (
                await session.execute(
                    select(WebhookInbox.id)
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

    counts = {"processed": 0, "ignored": 0, "skipped": 0, "failed": 0}
    for inbox_id in ids:
        outcome = await _process_one(session_factory, inbox_id, current)
        counts[outcome] += 1
    return counts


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
