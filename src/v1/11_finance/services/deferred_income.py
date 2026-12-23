"""
Recognising advance billing month by month (Money plan phase 8, D5 / P5-f).

With `recognise_advance_billing_monthly` on, a subscription billed in advance for more than a month
posts its value to "Income received in advance". Each finished month then moves its share to income,
by the days of the service period in that month (a full month weighs the same as any other). What is
deferred is fixed when the invoice is first posted (`Invoice.deferred_amount`), so switching the
setting changes new invoices only. A credit note takes from what is still deferred first.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.money import ZERO, round_money, to_decimal
from finance.recurring import add_months
from models.deferred import DeferredRelease
from models.finance import FinanceSettings
from models.invoice import Invoice, InvoiceLine
from models.ledger import JournalEntry, JournalLine
from models.recurring import Subscription
from services import chart_of_accounts
from services.books_lock import india_today
from services.fixed_assets import month_end
from services.posting import BOOKS_CURRENCY, POSTED, LineSpec, Source, post_entry

SOURCE = "deferred_income"


def month_weights(start: date, end: date) -> dict[str, Decimal]:
    """YYYY-MM → how much of that calendar month the service period covers (1 = all of it)."""
    weights: dict[str, Decimal] = {}
    day = start
    while day <= end:
        days = monthrange(day.year, day.month)[1]
        last = min(date(day.year, day.month, days), end)
        weights[day.strftime("%Y-%m")] = Decimal((last - day).days + 1) / days
        day = last + timedelta(days=1)
    return weights


async def _advance_lines(session: AsyncSession, invoice: Invoice) -> list[InvoiceLine]:
    """The invoice's lines of subscriptions billed in advance."""
    return list((await session.execute(
        select(InvoiceLine).join(Subscription, Subscription.id == InvoiceLine.subscription_id)
        .where(InvoiceLine.invoice_id == invoice.id, Subscription.bill_timing == "advance")
        .order_by(InvoiceLine.line_no)
    )).scalars())


def still_deferred():
    """SQL condition: the invoice has deferred income not yet released or taken back by a credit note."""
    released_sum = (
        select(func.coalesce(func.sum(DeferredRelease.amount), 0))
        .where(DeferredRelease.invoice_id == Invoice.id).scalar_subquery()
    )
    note = aliased(Invoice)
    credited_sum = (
        select(func.coalesce(func.sum(note.deferred_amount), 0))
        .where(note.original_invoice_id == Invoice.id, note.doc_type == "credit_note").scalar_subquery()
    )
    return Invoice.deferred_amount > released_sum + credited_sum


async def released(session: AsyncSession, invoice_id: uuid.UUID) -> Decimal:
    total = await session.scalar(
        select(func.sum(DeferredRelease.amount)).where(DeferredRelease.invoice_id == invoice_id)
    )
    return to_decimal(total or 0)


async def credited(session: AsyncSession, invoice_id: uuid.UUID) -> Decimal:
    """What credit notes have already taken out of the invoice's deferred amount."""
    total = await session.scalar(select(func.sum(Invoice.deferred_amount)).where(
        Invoice.original_invoice_id == invoice_id, Invoice.doc_type == "credit_note",
    ))
    return to_decimal(total or 0)


async def amount_to_defer(session: AsyncSession, invoice: Invoice) -> Decimal:
    """Decided once, when the document is first posted."""
    if invoice.doc_type == "credit_note":
        original = await session.get(Invoice, invoice.original_invoice_id) if invoice.original_invoice_id else None
        if original is None or not original.deferred_amount:
            return ZERO
        still = to_decimal(original.deferred_amount) - await released(session, original.id) - await credited(session, original.id)
        value = await session.scalar(
            select(func.sum(InvoiceLine.taxable_value)).where(InvoiceLine.invoice_id == invoice.id)
        )
        return max(min(still, to_decimal(value or 0)), ZERO)
    on = await session.scalar(select(FinanceSettings.recognise_advance_billing_monthly).where(
        FinanceSettings.organization_id == invoice.organization_id
    ))
    start, end = invoice.service_period_start, invoice.service_period_end
    if not on or invoice.doc_type != "tax_invoice" or not start or not end:
        return ZERO
    if end < add_months(start, 1, anchor_day=start.day):  # one month or less
        return ZERO
    return sum((to_decimal(line.taxable_value) for line in await _advance_lines(session, invoice)), ZERO)


async def _deferred_lines(session: AsyncSession, invoice: Invoice) -> list[JournalLine]:
    """The lines of the invoice's own entry that went to deferred income; they carry who and what."""
    account = await chart_of_accounts.system_account(session, invoice.organization_id, "deferred_income")
    return list((await session.execute(
        select(JournalLine).join(JournalEntry, JournalEntry.id == JournalLine.entry_id).where(
            JournalEntry.organization_id == invoice.organization_id, JournalEntry.source_type == "invoice",
            JournalEntry.source_id == invoice.id, JournalEntry.status == POSTED,
            JournalEntry.reversal_of_id.is_(None), JournalLine.account_id == account.id,
        ).order_by(JournalLine.line_no)
    )).scalars())


async def _release(session: AsyncSession, invoice: Invoice, month: str, amount: Decimal, user_id: uuid.UUID) -> None:
    row = DeferredRelease(
        id=uuid.uuid4(), organization_id=invoice.organization_id, invoice_id=invoice.id, month=month, amount=amount,
    )
    session.add(row)
    await session.flush()
    held = await _deferred_lines(session, invoice)
    income = await chart_of_accounts.system_account(session, invoice.organization_id, "service_income")
    total = sum((to_decimal(line.credit) for line in held), ZERO)
    memo = f"Income for {month}: {invoice.invoice_no}"
    lines, left = [], amount
    for index, line in enumerate(held):  # in the proportions it was deferred; the last takes the paise
        share = left if index == len(held) - 1 else round_money(amount * to_decimal(line.credit) / total, BOOKS_CURRENCY)
        left -= share
        dimensions = {
            name: getattr(line, name) for name in ("party_type", "party_id", "offering_id", "subscription_id", "work_unit_id")
            if getattr(line, name) is not None
        }
        lines.append(LineSpec(line.account_id, debit=share, memo=memo, dimensions=dimensions))
        lines.append(LineSpec(income.id, credit=share, memo=memo, dimensions=dimensions))
    await post_entry(
        session, Source(invoice.organization_id, "finance", SOURCE, row.id), "posted",
        max(month_end(month), invoice.issue_date), lines, memo=memo, created_by=user_id,
    )


async def run_month(session: AsyncSession, org_id: uuid.UUID, month: str, user_id: uuid.UUID) -> tuple[int, Decimal]:
    """Move every due share up to `month` to income. Months already moved are skipped."""
    if month_end(month) >= india_today():
        raise ValidationFailedError("month", "the month is not over yet")
    invoices = list((await session.execute(
        select(Invoice).where(
            Invoice.organization_id == org_id, Invoice.doc_type == "tax_invoice", Invoice.deferred_amount > 0, still_deferred(),
        )
        .order_by(Invoice.issue_date, Invoice.id).with_for_update()
    )).scalars())
    posted, total = 0, ZERO
    for invoice in invoices:
        done = set((await session.execute(
            select(DeferredRelease.month).where(DeferredRelease.invoice_id == invoice.id)
        )).scalars())
        left = to_decimal(invoice.deferred_amount) - await released(session, invoice.id) - await credited(session, invoice.id)
        weights = month_weights(invoice.service_period_start, invoice.service_period_end)
        pending = [name for name in weights if name not in done]
        for index, name in enumerate(pending):
            if name > month or left <= ZERO:
                break
            rest = sum((weights[later] for later in pending[index:]), ZERO)
            share = left if index == len(pending) - 1 else round_money(left * weights[name] / rest, BOOKS_CURRENCY)
            if share <= ZERO:
                continue
            await _release(session, invoice, name, share, user_id)
            left -= share
            posted, total = posted + 1, total + share
    return posted, total
