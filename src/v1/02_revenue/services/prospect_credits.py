"""
Apollo credit accounting. A reveal reserves its worst case (1 credit for an email, 9 with a
mobile) in a committed transaction BEFORE the HTTP call, so the monthly limit holds when many
people click at once; afterwards it settles to the actual amount, or is released when the call
certainly did not charge. A timeout keeps the reservation (the charge is unknown).

These functions commit themselves: no transaction or row lock may stay open across the call.
The month is the Asia/Kolkata calendar month (a fixed +05:30 offset: India has no daylight saving).
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import CreditLimitReachedError
from models.invoice_series import ORGANIZATION_SCOPE, InvoiceSeries
from models.prospect import ProspectCreditUse

PROVIDER = "apollo"
EMAIL_CREDITS = 1
MOBILE_CREDITS = 9  # 1 for the person's data + 8 for the mobile
IST = timezone(timedelta(hours=5, minutes=30))
# The row each month's reservations are serialised on (an invoice_series row used as a lock, as lead numbers are).
LOCK_DOC_TYPE = "prospect_credits"


def current_month(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(IST).strftime("%Y-%m")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def lock_month(session: AsyncSession, org_id: uuid.UUID) -> None:
    """
    Takes the current month's lock. Call it as the FIRST statements of the transaction that reserves,
    followed only by locking reads: MariaDB (REPEATABLE READ, and with innodb_snapshot_isolation from
    11.6) fixes a transaction's view at its first plain SELECT, so a reservation that had read anything
    before waiting on the lock would count the totals as they were then, or fail with error 1020.
    """
    await _lock_month(session, org_id, current_month())


async def _lock_month(session: AsyncSession, org_id: uuid.UUID, month: str) -> None:
    """Takes the month's lock row (creating it the first time) until the transaction ends."""
    query = (
        select(InvoiceSeries)
        .where(
            InvoiceSeries.organization_id == org_id,
            InvoiceSeries.scope_key == ORGANIZATION_SCOPE,
            InvoiceSeries.doc_type == LOCK_DOC_TYPE,
            InvoiceSeries.fiscal_year == month,
        )
        .with_for_update()
    )
    # Make the row if it is missing, without a failing INSERT: two first requests that SELECT ... FOR
    # UPDATE a missing row and then INSERT it deadlock on MariaDB (gap locks), and the loser's whole
    # transaction is rolled back. A no-op "insert or ignore" makes the second wait for the first instead.
    values = dict(
        organization_id=org_id, scope_key=ORGANIZATION_SCOPE, doc_type=LOCK_DOC_TYPE,
        prefix="PC", fiscal_year=month, next_number=1,
    )
    dialect = session.get_bind().dialect.name
    if dialect in ("mysql", "mariadb"):
        from sqlalchemy.dialects.mysql import insert as dialect_insert

        statement = dialect_insert(InvoiceSeries).values(**values).on_duplicate_key_update(
            next_number=InvoiceSeries.next_number
        )
    else:
        from sqlalchemy.dialects.sqlite import insert as dialect_insert

        statement = dialect_insert(InvoiceSeries).values(**values).on_conflict_do_nothing()
    await session.execute(statement)
    await session.execute(query)


async def month_totals(session: AsyncSession, org_id: uuid.UUID, month: str, *, lock: bool = False) -> tuple[int, int]:
    """
    (spent, held): credits settled, and credits held by reservations still open. `lock=True` reads the
    latest committed rows and locks them (a current read): under MariaDB's default REPEATABLE READ a
    plain SELECT would answer from the snapshot the transaction took at its first read, and so miss a
    reservation committed while this one waited for the month's lock.
    """
    base = select(func.coalesce(func.sum(ProspectCreditUse.spent), 0)).where(
        ProspectCreditUse.organization_id == org_id,
        ProspectCreditUse.provider == PROVIDER,
        ProspectCreditUse.month == month,
    )
    held_query = select(func.coalesce(func.sum(ProspectCreditUse.reserved), 0)).where(
        ProspectCreditUse.organization_id == org_id,
        ProspectCreditUse.provider == PROVIDER,
        ProspectCreditUse.month == month,
        ProspectCreditUse.status == "reserved",
    )
    settled_query = base.where(ProspectCreditUse.status == "settled")
    if lock:
        settled_query, held_query = settled_query.with_for_update(), held_query.with_for_update()
    spent = (await session.execute(settled_query)).scalar_one()
    held = (await session.execute(held_query)).scalar_one()
    return int(spent), int(held)


async def reserve(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    kind: str,
    credits: int,
    actor_user_id: uuid.UUID,
    prospect_id: Optional[uuid.UUID] = None,
    lead_id: Optional[uuid.UUID] = None,
) -> ProspectCreditUse:
    """
    Holds `credits` for the month and COMMITS. Refuses with 409 CREDIT_LIMIT_REACHED when the
    month's settled and held credits plus these would pass the limit. Rolls back what the caller
    did in the transaction when it refuses, so callers do their own checks first and flush nothing.
    """
    month = current_month()
    await _lock_month(session, org_id, month)
    spent, held = await month_totals(session, org_id, month, lock=True)
    limit = settings.apollo_monthly_credit_limit
    if spent + held + credits > limit:
        await session.rollback()
        raise CreditLimitReachedError(limit, spent + held, credits)
    use = ProspectCreditUse(
        organization_id=org_id, provider=PROVIDER, month=month, kind=kind, reserved=credits, spent=0,
        prospect_id=prospect_id, lead_id=lead_id, actor_user_id=actor_user_id, status="reserved",
    )
    session.add(use)
    await session.commit()
    return use


async def settle(session: AsyncSession, use_id: uuid.UUID, spent: int, *, request_id: Optional[str] = None) -> bool:
    """
    Turns an open reservation into what was actually spent. True when this call did it, False
    when it was already settled or released (two polls at once settle once). Does not commit.
    """
    values = {"status": "settled", "spent": spent, "updated_at": _now()}
    if request_id:
        values["provider_request_id"] = request_id
    done = await session.execute(
        update(ProspectCreditUse)
        .where(ProspectCreditUse.id == use_id, ProspectCreditUse.status == "reserved")
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return done.rowcount == 1


async def release(session: AsyncSession, use_id: uuid.UUID) -> bool:
    """Gives the held credits back; only for a call that certainly did not charge. Does not commit."""
    done = await session.execute(
        update(ProspectCreditUse)
        .where(ProspectCreditUse.id == use_id, ProspectCreditUse.status == "reserved")
        .values(status="released", spent=0, updated_at=_now())
        .execution_options(synchronize_session=False)
    )
    return done.rowcount == 1


async def note_request_id(session: AsyncSession, use_id: uuid.UUID, request_id: str) -> None:
    await session.execute(
        update(ProspectCreditUse)
        .where(ProspectCreditUse.id == use_id)
        .values(provider_request_id=request_id, updated_at=_now())
        .execution_options(synchronize_session=False)
    )


async def open_use(
    session: AsyncSession, org_id: uuid.UUID, kind: str, *, prospect_id: Optional[uuid.UUID] = None,
    lead_id: Optional[uuid.UUID] = None, statuses: tuple[str, ...] = ("reserved",), lock: bool = False,
) -> Optional[ProspectCreditUse]:
    """The latest credit use of this kind for the prospect or lead in one of the statuses (`lock`: a current, locking read)."""
    query = select(ProspectCreditUse).where(
        ProspectCreditUse.organization_id == org_id,
        ProspectCreditUse.kind == kind,
        ProspectCreditUse.status.in_(statuses),
    )
    if prospect_id is not None:
        query = query.where(ProspectCreditUse.prospect_id == prospect_id)
    if lead_id is not None:
        query = query.where(ProspectCreditUse.lead_id == lead_id)
    query = query.order_by(ProspectCreditUse.created_at.desc()).limit(1)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalars().first()
