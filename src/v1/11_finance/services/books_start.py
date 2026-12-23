"""
The books start date: the day the company's books begin in FBOS.

A payment or expense dated before it is `history_only` (kept for its customer and project, never
posted). The server decides it from the record's own date (`is_history`); nothing a client sends can
change it. A record dated on the start date is normal.

The date moves only when it leaves the books consistent: nothing posted may lie before it, no history
record may lie on or after it. With no date set nothing is history and nothing changes from before.
"""
from datetime import date, datetime
from typing import Optional
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from models.banking import BankTransactionMatch
from models.finance import Expense, FinanceSettings
from models.ledger import JournalEntry
from models.payment import Payment, PaymentAllocation
from schemas.ledger import BooksStartResponse, BooksStartUpdate
from services import settings_service
from services.books_lock import india_today
from services.posting import POSTED

# What the books hold from payments and expenses: the receipt, what settles invoices, and the expense.
POSTED_RECORD_TYPES = ("payment", "payment_allocation", "expense")


def is_history(start: Optional[date], day: Optional[date]) -> bool:
    return start is not None and day is not None and day < start


async def start_date(session: AsyncSession, organization_id: uuid.UUID) -> Optional[date]:
    # The column, not the settings object: the session may hold a copy from before the date moved.
    return await session.scalar(
        select(FinanceSettings.books_start_date).where(FinanceSettings.organization_id == organization_id)
    )


def _midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time())


async def refuse_before(session: AsyncSession, organization_id: uuid.UUID, day: Optional[date], field: str, what: str) -> None:
    """For work that must be posted or matched: refused when `day` is before the books start date."""
    start = await start_date(session, organization_id)
    if is_history(start, day):
        raise ValidationFailedError(
            field, f"{what} is dated before the books start date ({start.isoformat()}), so it cannot be used here"
        )


async def read(session: AsyncSession, organization_id: uuid.UUID) -> BooksStartResponse:
    history_payments = await session.scalar(
        select(func.count()).select_from(Payment).where(Payment.organization_id == organization_id, Payment.history_only.is_(True))
    )
    history_expenses = await session.scalar(
        select(func.count()).select_from(Expense).where(Expense.organization_id == organization_id, Expense.history_only.is_(True))
    )
    return BooksStartResponse(
        start_date=await start_date(session, organization_id),
        history_payments=int(history_payments or 0),
        history_expenses=int(history_expenses or 0),
    )


async def _count(session: AsyncSession, query) -> int:
    return int(await session.scalar(query) or 0)


async def _check_can_move(session: AsyncSession, organization_id: uuid.UUID, new: Optional[date]) -> None:
    if new is not None:
        posted = await _count(session, select(func.count()).select_from(JournalEntry).where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.source_service == "finance",
            JournalEntry.source_type.in_(POSTED_RECORD_TYPES),
            JournalEntry.status == POSTED,
            JournalEntry.reversal_of_id.is_(None),
            JournalEntry.entry_date < new,
        ))
        if posted:
            raise ValidationFailedError(
                "start_date",
                f"{posted} payment or expense entries are already in the books before {new.isoformat()}. "
                "Choose an earlier date, or a date on or before the first of them.",
            )
        settling = await _count(session, select(func.count()).select_from(Payment).where(
            Payment.organization_id == organization_id,
            Payment.received_at < _midnight(new),
            Payment.id.in_(select(PaymentAllocation.payment_id)),
        ))
        if settling:
            raise ValidationFailedError(
                "start_date", f"{settling} payment(s) dated before {new.isoformat()} already settle invoices"
            )
        matched = await _count(session, select(func.count()).select_from(BankTransactionMatch).where(
            BankTransactionMatch.organization_id == organization_id,
            (
                (BankTransactionMatch.record_type == "payment")
                & BankTransactionMatch.record_id.in_(
                    select(Payment.id).where(Payment.organization_id == organization_id, Payment.received_at < _midnight(new))
                )
            ) | (
                (BankTransactionMatch.record_type == "expense")
                & BankTransactionMatch.record_id.in_(
                    select(Expense.id).where(Expense.organization_id == organization_id, Expense.expense_date < new)
                )
            ),
        ))
        if matched:
            raise ValidationFailedError(
                "start_date", f"{matched} record(s) dated before {new.isoformat()} are matched to bank statement lines"
            )

    payments_after = Payment.history_only.is_(True) if new is None else (
        Payment.history_only.is_(True) & (Payment.received_at >= _midnight(new))
    )
    expenses_after = Expense.history_only.is_(True) if new is None else (
        Expense.history_only.is_(True) & (Expense.expense_date >= new)
    )
    history_after = await _count(session, select(func.count()).select_from(Payment).where(
        Payment.organization_id == organization_id, payments_after
    )) + await _count(session, select(func.count()).select_from(Expense).where(
        Expense.organization_id == organization_id, expenses_after
    ))
    if history_after:
        # The newest history record decides: the date has to come after it.
        latest_payment = await session.scalar(
            select(func.max(Payment.received_at)).where(Payment.organization_id == organization_id, Payment.history_only.is_(True))
        )
        latest_expense = await session.scalar(
            select(func.max(Expense.expense_date)).where(Expense.organization_id == organization_id, Expense.history_only.is_(True))
        )
        latest = max(d for d in (latest_payment.date() if latest_payment else None, latest_expense) if d is not None)
        if new is None:
            raise ValidationFailedError(
                "start_date",
                f"The date cannot be removed: {history_after} payment(s) or expense(s) are kept as history from before "
                f"it, the latest dated {latest.isoformat()}.",
            )
        raise ValidationFailedError(
            "start_date",
            f"{history_after} payment(s) or expense(s) kept as history are dated on or after {new.isoformat()}. "
            f"Choose a date after the latest of them, {latest.isoformat()}.",
        )


async def update_start_date(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: BooksStartUpdate
) -> BooksStartResponse:
    new = body.start_date
    if new is not None and new > india_today():
        raise ValidationFailedError("start_date", "the books start date cannot be in the future")
    row = await settings_service.load(session, organization_id)
    if row is None:
        row = FinanceSettings(organization_id=organization_id, default_currency=settings_service.DEFAULT_CURRENCY)
        session.add(row)
    old = await start_date(session, organization_id)
    if new != old:
        await _check_can_move(session, organization_id, new)
        row.books_start_date = new
        row.updated_by = user_id
        if new is not None:
            # Records already dated before it that never posted (waiting, rejected, another currency)
            # become history too, so "dated before" and "history" always agree.
            await session.execute(
                update(Payment)
                .where(Payment.organization_id == organization_id, Payment.received_at < _midnight(new), Payment.history_only.is_(False))
                .values(history_only=True, unapplied_amount=0)
            )
            await session.execute(
                update(Expense)
                .where(Expense.organization_id == organization_id, Expense.expense_date < new, Expense.history_only.is_(False))
                .values(history_only=True)
            )
        await session.commit()
    return await read(session, organization_id)
