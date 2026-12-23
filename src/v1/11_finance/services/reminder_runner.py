"""
Payment reminders for unpaid invoices (Money plan step 7.8).

Off unless `REMINDER_INTERVAL_SECONDS` is set (dev and live share databases), and for each company
until it switches `invoice_reminders_enabled` on.

- Each stage of an invoice is claimed by a conditional UPDATE of `invoices.reminder_offset`, so two
  runners never send it twice and an earlier stage is never sent after a later one.
- The claim is given back only when the email certainly did not leave; when that is unknown the
  stage counts as sent, because a missed reminder is better than the same one over and over.
- Not reminded: customers who opted out, customers whose live collection case is `promised` and the
  promised date (if any) has not passed, and those whose last follow-up by a person on it says
  `disputed`.
- The runner never opens or resolves collection cases; it only logs on a case staff already opened.
"""
import asyncio
from datetime import date, timedelta
import logging
from typing import Optional
import uuid

from pydantic import ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import AsyncSessionLocal
from exceptions import FinanceServiceError
from finance import policies, reminders
from finance.receivables import settlement
from models.collection import CollectionCase, CollectionFollowup
from models.customer import Customer
from models.document_email import DocumentEmail
from models.finance import FinanceSettings
from models.invoice import Invoice
from services import customer_emails, mail_client, payment_links
from services.collection_service import LIVE_CASE_STATUSES
from services.razorpay_client import RazorpayClient

logger = logging.getLogger("finance.reminder_runner")

SYSTEM_USER_ID = uuid.UUID(int=0)


async def _enabled_schedules(session: AsyncSession) -> list[tuple[uuid.UUID, list[int]]]:
    rows = await session.execute(
        select(FinanceSettings.organization_id, FinanceSettings.invoice_reminder_days).where(
            FinanceSettings.invoice_reminders_enabled.is_(True)
        )
    )
    return [(org_id, days or list(reminders.DEFAULT_REMINDER_DAYS)) for org_id, days in rows.all()]


async def _resumed_after_promise(session: AsyncSession, org_id: uuid.UUID, today: date) -> dict[uuid.UUID, date]:
    """Customers whose promised date passed recently: the day their reminders started again."""
    rows = await session.execute(
        select(CollectionCase.client_id, CollectionCase.promised_date).where(
            CollectionCase.organization_id == org_id,
            CollectionCase.status == "promised",
            CollectionCase.promised_date < today,
            CollectionCase.promised_date >= today - timedelta(days=reminders.CATCH_UP_DAYS + 1),
        )
    )
    return {customer_id: promised + timedelta(days=1) for customer_id, promised in rows.all()}


async def _due_invoices(
    session: AsyncSession, org_id: uuid.UUID, schedule: list[int], today: date
) -> list[tuple[uuid.UUID, int]]:
    """(invoice, stage) for every open invoice with a reminder stage due and not yet claimed."""
    resumed = await _resumed_after_promise(session, org_id, today)
    rows = await session.execute(
        select(Invoice.id, Invoice.client_id, Invoice.due_date, Invoice.reminder_offset)
        .join(Customer, Customer.id == Invoice.client_id)
        .where(
            Invoice.organization_id == org_id,
            Invoice.doc_type.in_(payment_links.PAYABLE_DOC_TYPES),
            Invoice.status.in_(settlement.OPEN_STATUSES),
            Invoice.balance_due > 0,
            or_(
                Invoice.due_date >= today - timedelta(days=max(schedule) + reminders.CATCH_UP_DAYS),
                Invoice.client_id.in_(resumed),
            ),
            Invoice.due_date <= today - timedelta(days=min(schedule)),
            Customer.reminders_opted_out.is_(False),
        )
        .order_by(Invoice.due_date, Invoice.id)
    )
    due = []
    for invoice_id, customer_id, due_date, claimed in rows.all():
        resumed_on = resumed.get(customer_id)
        stage = reminders.stage_due(
            (today - due_date).days, schedule, None if resumed_on is None else (resumed_on - due_date).days
        )
        if stage is not None and (claimed is None or claimed < stage):
            due.append((invoice_id, stage))
    return due


async def _live_case(session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID) -> Optional[CollectionCase]:
    return (
        await session.execute(
            select(CollectionCase).where(
                CollectionCase.organization_id == org_id,
                CollectionCase.client_id == customer_id,
                CollectionCase.status.in_(LIVE_CASE_STATUSES),
            )
        )
    ).scalars().first()


async def _held(session: AsyncSession, case: Optional[CollectionCase], today: date) -> bool:
    """Promised to pay, or disputing: a person is dealing with it."""
    if case is None:
        return False
    if case.status == "promised" and (case.promised_date is None or today <= case.promised_date):
        return True
    last_outcome = await session.scalar(
        select(CollectionFollowup.outcome)
        .where(CollectionFollowup.case_id == case.id, CollectionFollowup.by_user_id != SYSTEM_USER_ID)
        .order_by(CollectionFollowup.followed_up_at.desc())
        .limit(1)
    )
    return last_outcome == "disputed"


async def remind_one(
    session_factory: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    stage: int,
    schedule: list[int],
    today: date,
    rzp_client: Optional[RazorpayClient],
) -> str:
    """Returns one of: sent | held | no_contact | skipped | failed."""
    async with session_factory() as session:
        invoice = await session.get(Invoice, invoice_id)
        if invoice is None or invoice.organization_id != org_id:
            return "skipped"
        customer_id, previous_stage = invoice.client_id, invoice.reminder_offset
        case = await _live_case(session, org_id, customer_id)
        if await _held(session, case, today):
            return "held"
        try:
            email = await customer_emails.reminder_email(session, invoice, today)
        except ValidationError as error:
            logger.warning("Invoice %s: the customer's email address is unusable: %s", invoice_id, error)
            return "no_contact"
        if email is None:
            return "no_contact"

        claimed = await session.execute(
            update(Invoice)
            .where(
                Invoice.id == invoice_id,
                Invoice.status.in_(settlement.OPEN_STATUSES),
                Invoice.balance_due > 0,
                or_(Invoice.reminder_offset.is_(None), Invoice.reminder_offset < stage),
            )
            .values(reminder_offset=stage)
        )
        if claimed.rowcount != 1:
            return "skipped"
        follow_up = None
        if case is not None:
            follow_up = CollectionFollowup(
                case_id=case.id,
                channel="email",
                by_user_id=SYSTEM_USER_ID,
                notes=f"Payment reminder for invoice {invoice.invoice_no} emailed to {', '.join(email.to)}.",
            )
        key = f"{customer_emails.REMINDER_KEY_PREFIX}{invoice_id}:{stage}"
        try:
            await customer_emails.send_reminder(
                session, org_id, invoice_id, email, key, rzp_client,
                follow_up=follow_up, level=reminders.dunning_level(stage, schedule),
            )
        except (FinanceServiceError, SQLAlchemyError) as error:
            await session.rollback()
            logger.warning("Reminder for invoice %s (stage %s) not sent: %s", invoice_id, stage, error)
            if not getattr(error, "maybe_sent", False):
                await _release(session, org_id, invoice_id, stage, previous_stage, key)
            return "failed"
    return "sent"


async def _release(
    session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID, stage: int, previous: Optional[int], key: str
) -> None:
    """Let a later sweep try again, but only if the email is recorded as not sent."""
    status = await session.scalar(
        select(DocumentEmail.status).where(
            DocumentEmail.organization_id == org_id, DocumentEmail.idempotency_key == key
        )
    )
    if status != "failed":
        return
    await session.execute(
        update(Invoice).where(Invoice.id == invoice_id, Invoice.reminder_offset == stage).values(reminder_offset=previous)
    )
    await session.commit()


async def send_due_reminders(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    today: Optional[date] = None,
    rzp_client: Optional[RazorpayClient] = None,
) -> dict[str, int]:
    """One pass over every company with reminders on."""
    counts = {"sent": 0, "held": 0, "no_contact": 0, "skipped": 0, "failed": 0}
    if mail_client.current() is None:
        return counts
    run_date = today or date.today()
    async with session_factory() as session:
        schedules = await _enabled_schedules(session)

    for org_id, schedule in schedules:
        try:
            async with session_factory() as session:
                due = await _due_invoices(session, org_id, schedule, run_date)
        except Exception:  # one company's bad data must not stop the others
            logger.exception("Reminders for organization %s skipped", org_id)
            continue
        for invoice_id, stage in due:
            try:
                outcome = await remind_one(
                    session_factory, org_id, invoice_id, stage, schedule, run_date, rzp_client
                )
            except Exception:  # a PDF that won't render, odd contact data: skip this invoice only
                logger.exception("Reminder for invoice %s failed", invoice_id)
                outcome = "failed"
            counts[outcome] += 1
    if counts["sent"] or counts["failed"]:
        logger.info("Payment reminder sweep: %s", counts)
    return counts


async def run_forever(interval_seconds: int, rzp_client: Optional[RazorpayClient]) -> None:
    while True:
        try:
            await send_due_reminders(AsyncSessionLocal, rzp_client=rzp_client)
        except Exception:  # the loop must survive to the next sweep
            logger.exception("Payment reminder sweep failed")
        await asyncio.sleep(max(60, interval_seconds))


def start_reminder_loop(interval_seconds: int, rzp_client: Optional[RazorpayClient]) -> asyncio.Task:
    task = asyncio.create_task(run_forever(interval_seconds, rzp_client))

    def _log_crash(done: asyncio.Task) -> None:
        if not done.cancelled() and done.exception():
            logger.error("Payment reminder loop stopped", exc_info=done.exception())

    task.add_done_callback(_log_crash)
    return task
