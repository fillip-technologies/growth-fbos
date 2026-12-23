"""
Accounting periods: the months of the company's fiscal year, made on demand when something is first
dated in them. A month starts on the fiscal year's start day (the 1st for a year starting 1 April).
A closed month refuses postings until an accountant opens it again with a reason.
Apart from months, the company may lock its books up to a day: nothing on or before it can change.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from exceptions import AccountingPeriodNotFoundError, BooksLockedError, PeriodClosedError, PeriodStateError
from finance.fiscal import FiscalYear, fiscal_year_of, safe_date
from models.finance import FinanceSettings
from models.ledger import AccountingPeriod
from services import org_fiscal

_PERIOD_NAMESPACE = uuid.UUID("5e2b9d4a-1c7f-4a3e-8b6d-11f1a2b3c0b2")
OPEN, CLOSED = "open", "closed"


@dataclass(frozen=True)
class PeriodSpan:
    starts_on: date
    ends_on: date


def _add_months(day: date, months: int, start_day: int) -> date:
    index = day.year * 12 + (day.month - 1) + months
    return safe_date(index // 12, index % 12 + 1, start_day)


def months_of(fiscal_year: FiscalYear) -> list[PeriodSpan]:
    start_day = fiscal_year.starts.day
    spans = []
    for month in range(12):
        starts = _add_months(fiscal_year.starts, month, start_day)
        ends = _add_months(fiscal_year.starts, month + 1, start_day) - timedelta(days=1) if month < 11 else fiscal_year.ends
        spans.append(PeriodSpan(starts, ends))
    return spans


def period_label(period: AccountingPeriod) -> str:
    if period.starts_on.day == 1:
        return period.starts_on.strftime("%B %Y")
    return f"{period.starts_on:%d %b %Y} to {period.ends_on:%d %b %Y}"


def period_id(organization_id: uuid.UUID, starts_on: date) -> uuid.UUID:
    return uuid.uuid5(_PERIOD_NAMESPACE, f"{organization_id}:{starts_on.isoformat()}")


async def fiscal_year_for(organization_id: uuid.UUID, day: date) -> FiscalYear:
    return fiscal_year_of(day, await org_fiscal.fiscal_year_start(organization_id))


async def ensure_fiscal_year(session: AsyncSession, organization_id: uuid.UUID, fiscal_year: FiscalYear) -> None:
    rows = [
        {
            "id": period_id(organization_id, span.starts_on),
            "organization_id": organization_id,
            "fiscal_year": fiscal_year.label,
            "starts_on": span.starts_on,
            "ends_on": span.ends_on,
            "status": OPEN,
        }
        for span in months_of(fiscal_year)
    ]
    await session.execute(insert_ignore(AccountingPeriod), rows)


async def period_on(session: AsyncSession, organization_id: uuid.UUID, day: date) -> AccountingPeriod:
    """The period `day` falls in, made (with the rest of its fiscal year) when it does not exist yet."""
    # Latest start first: if the company ever moves its fiscal year start, the newer months win.
    query = (
        select(AccountingPeriod)
        .where(
            AccountingPeriod.organization_id == organization_id,
            AccountingPeriod.starts_on <= day,
            AccountingPeriod.ends_on >= day,
        )
        .order_by(AccountingPeriod.starts_on.desc())
        .limit(1)
    )
    period = await session.scalar(query)
    if period is None:
        await ensure_fiscal_year(session, organization_id, await fiscal_year_for(organization_id, day))
        period = await session.scalar(query)
    if period is None:
        raise PeriodStateError(f"No accounting month covers {day.isoformat()}; check the company's fiscal year start")
    return period


async def locked_through(session: AsyncSession, organization_id: uuid.UUID) -> Optional[date]:
    # The column, not the settings object: the session may hold a copy from before the lock moved.
    return await session.scalar(
        select(FinanceSettings.books_locked_through).where(FinanceSettings.organization_id == organization_id)
    )


async def check_unlocked(session: AsyncSession, organization_id: uuid.UUID, day: date) -> None:
    locked = await locked_through(session, organization_id)
    if locked is not None and day <= locked:
        raise BooksLockedError(locked)


async def open_period_on(session: AsyncSession, organization_id: uuid.UUID, day: date) -> AccountingPeriod:
    """The period `day` may be posted or changed in: after the lock date, in a month not closed."""
    await check_unlocked(session, organization_id, day)
    period = await period_on(session, organization_id, day)
    if period.status != OPEN:
        raise PeriodClosedError(period_label(period))
    return period


async def get_period(session: AsyncSession, organization_id: uuid.UUID, period_id_: uuid.UUID) -> AccountingPeriod:
    period = await session.get(AccountingPeriod, period_id_)
    if period is None or period.organization_id != organization_id:
        raise AccountingPeriodNotFoundError()
    return period


async def list_periods(session: AsyncSession, organization_id: uuid.UUID, on: Optional[date] = None) -> list[AccountingPeriod]:
    """The months of the fiscal year `on` falls in (today's when not given)."""
    fiscal_year = await fiscal_year_for(organization_id, on or date.today())
    await ensure_fiscal_year(session, organization_id, fiscal_year)
    await session.commit()
    rows = await session.execute(
        select(AccountingPeriod)
        .where(
            AccountingPeriod.organization_id == organization_id,
            AccountingPeriod.starts_on <= fiscal_year.ends,
            AccountingPeriod.ends_on >= fiscal_year.starts,
        )
        .order_by(AccountingPeriod.starts_on)
    )
    return list(rows.scalars().all())


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def close_period(session: AsyncSession, organization_id: uuid.UUID, period_id_: uuid.UUID, user_id: uuid.UUID) -> AccountingPeriod:
    period = await get_period(session, organization_id, period_id_)
    if period.status == CLOSED:
        raise PeriodStateError("This month is already closed")
    period.status = CLOSED
    period.closed_at = _now()
    period.closed_by = user_id
    await session.commit()
    await session.refresh(period)
    return period


async def reopen_period(
    session: AsyncSession, organization_id: uuid.UUID, period_id_: uuid.UUID, user_id: uuid.UUID, reason: str
) -> AccountingPeriod:
    period = await get_period(session, organization_id, period_id_)
    if period.status != CLOSED:
        raise PeriodStateError("This month is open already")
    period.status = OPEN
    period.reopen_reason = reason
    period.reopened_at = _now()
    period.reopened_by = user_id
    await session.commit()
    await session.refresh(period)
    return period
