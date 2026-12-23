"""
Background billing runner for Money subscriptions (Money plan phase 5, step 5.4).

Off unless `RECURRING_INTERVAL_SECONDS` is set (dev and live share databases).
Each period is claimed by inserting its `subscription_periods` row (unique `(subscription_id,
period_start)`) in the same transaction that drafts/issues the invoice and advances
`next_bill_date`, so two concurrent runners never bill the same period twice.
"""
import asyncio
from datetime import date, timedelta
import logging
from typing import Optional
import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.session import AsyncSessionLocal
from finance.money import to_decimal
from finance.recurring import (
    add_months,
    bill_date_for_period,
    is_recurring_period,
    period_bounds,
    period_containing,
    period_label,
    period_length_months,
    prorate_amount,
)
from models.customer import Customer
from models.finance import FinanceSettings
from models.recurring import (
    Subscription,
    SubscriptionCharge,
    SubscriptionItem,
    SubscriptionPeriod,
)
from services.invoice_service import DraftLine, InvoiceService, create_draft
from services.tax_service import DocumentLineSpec

logger = logging.getLogger("finance.recurring_runner")

# System actor id for automatically drafted/issued recurring invoices.
SYSTEM_USER_ID = uuid.UUID(int=0)


async def _invoice_mode(session: AsyncSession, org_id: uuid.UUID) -> str:
    mode = await session.scalar(
        select(FinanceSettings.subscription_invoice_mode).where(FinanceSettings.organization_id == org_id)
    )
    return mode or "draft"


def _compute_period(sub: Subscription) -> tuple[date, date, date, int]:
    """Return `(full_start, full_end, served_end, anchor_day)` for the next period to bill."""
    anchor_day = sub.start_date.day if sub.start_date else (sub.next_bill_date.day if sub.next_bill_date else 1)
    if sub.billed_through is not None:
        raw_start = sub.billed_through + timedelta(days=1)
        full_start, full_end = period_bounds(raw_start, sub.period, anchor_day=anchor_day)
    elif sub.next_bill_date is not None:
        if sub.bill_timing == "arrears":
            target_end = sub.next_bill_date - timedelta(days=1)
            if sub.start_date is not None and sub.start_date <= target_end:
                full_start, full_end = period_containing(sub.start_date, target_end, sub.period)
            else:
                months = period_length_months(sub.period) or 1
                raw_start = add_months(sub.next_bill_date, -months, anchor_day=anchor_day)
                full_start, full_end = period_bounds(raw_start, sub.period, anchor_day=anchor_day)
        else:
            full_start, full_end = period_bounds(sub.next_bill_date, sub.period, anchor_day=anchor_day)
    else:
        raw_start = sub.start_date
        full_start, full_end = period_bounds(raw_start, sub.period, anchor_day=anchor_day)
    served_end = min(full_end, sub.end_date) if sub.end_date is not None else full_end
    return full_start, full_end, served_end, anchor_day


def _advance_subscription(sub: Subscription, served_end: date, anchor_day: int) -> None:
    sub.billed_through = served_end
    next_start = served_end + timedelta(days=1)
    if sub.end_date is not None and next_start > sub.end_date:
        sub.next_bill_date = None
        sub.status = "expired"
        return
    np_start, np_end = period_bounds(next_start, sub.period, anchor_day=anchor_day)
    sub.next_bill_date = bill_date_for_period(np_start, np_end, sub.bill_timing)


async def _record_failure(
    session_factory: async_sessionmaker[AsyncSession],
    subscription_id: uuid.UUID,
    period_start: date,
    period_end: date,
    error_message: str,
) -> None:
    async with session_factory() as session:
        existing = await session.scalar(
            select(SubscriptionPeriod).where(
                SubscriptionPeriod.subscription_id == subscription_id,
                SubscriptionPeriod.period_start == period_start,
            )
        )
        if existing is not None:
            if existing.status == "failed":
                existing.error = error_message[:1000]
                await session.commit()
            return
        session.add(
            SubscriptionPeriod(
                id=uuid.uuid4(),
                subscription_id=subscription_id,
                period_start=period_start,
                period_end=period_end,
                status="failed",
                error=error_message[:1000],
            )
        )
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()


async def bill_one_subscription(
    session_factory: async_sessionmaker[AsyncSession],
    subscription_id: uuid.UUID,
    today: date,
) -> str:
    """Attempt to bill one due subscription. Returns: 'invoiced' | 'expired' | 'skipped' | 'failed'."""
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    claiming = False
    error_to_record: Optional[str] = None
    try:
        async with session_factory() as session:
            try:
                sub = await session.get(Subscription, subscription_id)
                if (
                    sub is None
                    or sub.status != "active"
                    or sub.billing != "invoice"
                    or sub.next_bill_date is None
                    or sub.next_bill_date > today
                    or not is_recurring_period(sub.period)
                ):
                    return "skipped"

                full_start, full_end, served_end, anchor_day = _compute_period(sub)
                period_start, period_end = full_start, served_end

                if sub.end_date is not None and full_start > sub.end_date:
                    sub.next_bill_date = None
                    sub.status = "expired"
                    await session.commit()
                    return "expired"

                # Remove any previously failed claim for this period so it can be retried cleanly.
                existing = await session.scalar(
                    select(SubscriptionPeriod).where(
                        SubscriptionPeriod.subscription_id == sub.id,
                        SubscriptionPeriod.period_start == full_start,
                    )
                )
                if existing is not None:
                    if existing.status != "failed":
                        return "skipped"
                    await session.execute(delete(SubscriptionPeriod).where(SubscriptionPeriod.id == existing.id))
                    await session.flush()

                # Unique (subscription_id, period_start) acts as the claim lock across runners.
                # `claiming` stays True only across this flush so unrelated IntegrityErrors fail loudly.
                period_row = SubscriptionPeriod(
                    id=uuid.uuid4(),
                    subscription_id=sub.id,
                    period_start=full_start,
                    period_end=served_end,
                    status="invoiced",
                )
                claiming = True
                session.add(period_row)
                await session.flush()
                claiming = False

                items = list(
                    (await session.execute(
                        select(SubscriptionItem)
                        .where(SubscriptionItem.subscription_id == sub.id)
                        .order_by(SubscriptionItem.line_no)
                    )).scalars().all()
                )
                if not items:
                    raise ValueError("Subscription has no items to bill.")

                client = await session.get(Customer, sub.customer_id)
                if client is None or client.organization_id != sub.organization_id:
                    raise ValueError(f"Customer {sub.customer_id} not found.")

                should_prorate = sub.prorate_first_period and served_end < full_end
                label = period_label(full_start, served_end)
                drafted: list[DraftLine] = []
                line_no = 1
                for item in items:
                    unit_price = to_decimal(item.unit_price)
                    if should_prorate:
                        unit_price = prorate_amount(unit_price, full_start, served_end, full_start, full_end, sub.currency)
                    desc = f"{item.description} ({label})"
                    drafted.append(
                        DraftLine(
                            description=desc[:500],
                            offering_id=item.offering_id,
                            subscription_id=sub.id,
                            spec=DocumentLineSpec(
                                line_no=line_no,
                                quantity=to_decimal(item.quantity),
                                unit_price=unit_price,
                                category_code=item.tax_category_code,
                                classification_code=item.hsn_sac,
                            ),
                        )
                    )
                    line_no += 1

                unbilled_charges = list(
                    (await session.execute(
                        select(SubscriptionCharge)
                        .where(
                            SubscriptionCharge.subscription_id == sub.id,
                            SubscriptionCharge.period_id.is_(None),
                        )
                        .order_by(SubscriptionCharge.created_at, SubscriptionCharge.id)
                    )).scalars().all()
                )
                for ch in unbilled_charges:
                    drafted.append(
                        DraftLine(
                            description=ch.description[:500],
                            offering_id=ch.offering_id,
                            subscription_id=sub.id,
                            spec=DocumentLineSpec(
                                line_no=line_no,
                                quantity=to_decimal(ch.quantity),
                                unit_price=to_decimal(ch.unit_price),
                                category_code=ch.tax_category_code,
                            ),
                        )
                    )
                    ch.period_id = period_row.id
                    line_no += 1

                invoice = await create_draft(
                    session,
                    sub.organization_id,
                    SYSTEM_USER_ID,
                    client,
                    drafted,
                    contract_id=sub.contract_id,
                    currency=sub.currency,
                    service_period=(full_start, served_end),
                )
                period_row.invoice_id = invoice.id

                if await _invoice_mode(session, sub.organization_id) == "issue":
                    await InvoiceService.issue_invoice(
                        session, invoice.id, sub.organization_id, SYSTEM_USER_ID, if_match=f'"{invoice.version}"'
                    )

                _advance_subscription(sub, served_end, anchor_day)
                sub.version += 1
                await session.commit()
                return "invoiced"
            except IntegrityError as exc:
                await session.rollback()
                if claiming:
                    return "skipped"
                logger.warning("Failed to bill subscription %s: %s", subscription_id, exc)
                error_to_record = str(exc)
            except Exception as exc:
                await session.rollback()
                logger.warning("Failed to bill subscription %s: %s", subscription_id, exc)
                error_to_record = str(exc)
    except Exception as exc:
        logger.warning("Failed to bill subscription %s: %s", subscription_id, exc)
        error_to_record = str(exc)

    if period_start is not None and period_end is not None and error_to_record is not None:
        await _record_failure(session_factory, subscription_id, period_start, period_end, error_to_record)
    return "failed"


async def run_subscription_billing(
    session_factory: async_sessionmaker[AsyncSession],
    today: Optional[date] = None,
) -> dict[str, int]:
    """Run one billing pass across all organizations for due active subscriptions."""
    run_date = today or date.today()
    async with session_factory() as session:
        due_ids = list(
            (await session.execute(
                select(Subscription.id)
                .where(
                    Subscription.status == "active",
                    Subscription.billing == "invoice",
                    Subscription.next_bill_date.is_not(None),
                    Subscription.next_bill_date <= run_date,
                )
                .order_by(Subscription.organization_id, Subscription.next_bill_date, Subscription.id)
            )).scalars().all()
        )
    counts = {"invoiced": 0, "expired": 0, "skipped": 0, "failed": 0}
    for sub_id in due_ids:
        outcome = await bill_one_subscription(session_factory, sub_id, run_date)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


async def run_once(today: Optional[date] = None) -> dict[str, int]:
    run_date = today or date.today()
    try:
        counts = await run_subscription_billing(AsyncSessionLocal, run_date)
    except SQLAlchemyError as exc:
        logger.warning("Recurring billing sweep failed: %s", exc)
        return {"invoiced": 0, "expired": 0, "skipped": 0, "failed": 0}
    if counts["invoiced"] or counts["failed"]:
        logger.info("Recurring billing sweep: %s", counts)
    return counts


async def run_forever(
    interval_seconds: int,
) -> None:
    from services.depreciation_runner import run_depreciation
    from services.recurring_bills import run_recurring_bills
    from services.subscription_reminders import remind_due_subscriptions

    while True:
        await run_once()
        try:
            await run_recurring_bills(AsyncSessionLocal, date.today())
        except SQLAlchemyError as exc:
            logger.warning("Recurring bills sweep failed: %s", exc)
        try:
            await run_depreciation(AsyncSessionLocal)
        except SQLAlchemyError as exc:
            logger.warning("Depreciation sweep failed: %s", exc)
        try:
            await remind_due_subscriptions(
                AsyncSessionLocal
            )
        except SQLAlchemyError as exc:
            logger.warning("Renewal reminder sweep failed: %s", exc)
        await asyncio.sleep(max(10, interval_seconds))


def start_recurring_loop(
    interval_seconds: int,
) -> asyncio.Task:
    task = asyncio.create_task(
        run_forever(interval_seconds)
    )

    def _log_crash(done: asyncio.Task) -> None:
        if not done.cancelled() and done.exception():
            logger.error("Recurring runner loop stopped", exc_info=done.exception())

    task.add_done_callback(_log_crash)
    return task
