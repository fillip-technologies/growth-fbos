"""
The books lock date (Money plan phase 8, P8-a), on top of closing months: nothing dated on or before
it can post, change or reverse. `periods.open_period_on` enforces it; this module moves it.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from models.finance import FinanceSettings
from models.ledger import BooksLockChange
from schemas.ledger import BooksLockChangeResponse, BooksLockResponse, BooksLockUpdate
from services import periods, settings_service

# The books are Indian (INR): "today" is India's day, which starts 5½ hours before the server's UTC one.
IST = timezone(timedelta(hours=5, minutes=30))


def india_today(now: Optional[datetime] = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(IST).date()


async def read(session: AsyncSession, organization_id: uuid.UUID) -> BooksLockResponse:
    rows = await session.execute(
        select(BooksLockChange)
        .where(BooksLockChange.organization_id == organization_id)
        .order_by(BooksLockChange.changed_at.desc(), BooksLockChange.id)
    )
    return BooksLockResponse(
        locked_through=await periods.locked_through(session, organization_id),
        history=[BooksLockChangeResponse.model_validate(row) for row in rows.scalars().all()],
    )


def _moves_back(old: Optional[date], new: Optional[date]) -> bool:
    return old is not None and (new is None or new < old)


async def update(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: BooksLockUpdate
) -> BooksLockResponse:
    new = body.locked_through
    if new is not None and new > india_today():
        raise ValidationFailedError("locked_through", "the lock date cannot be in the future")
    row = await settings_service.load(session, organization_id)
    if row is None:
        row = FinanceSettings(organization_id=organization_id, default_currency=settings_service.DEFAULT_CURRENCY)
        session.add(row)
    old = row.books_locked_through
    if new != old:
        reason = (body.reason or "").strip() or None
        if reason is None and _moves_back(old, new):
            raise ValidationFailedError("reason", "give a reason to move the lock date back")
        row.books_locked_through = new
        session.add(BooksLockChange(
            organization_id=organization_id, old_locked_through=old, new_locked_through=new,
            reason=reason, changed_by=user_id, changed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        await session.commit()
    return await read(session, organization_id)
