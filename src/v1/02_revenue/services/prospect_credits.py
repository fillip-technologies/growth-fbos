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
from models.prospect import ProspectCreditUse, ProspectProviderKey

PROVIDER = "apollo"
# A call counted against a provider that bills by the call (OpenCorporates); made by the system, not a person.
CALL_KIND = "call"
SYSTEM_USER_ID = uuid.UUID(int=0)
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


async def lock_admin(session: AsyncSession, org_id: uuid.UUID) -> None:
    """
    Serialises the first-time saves of country rules, do-not-contact entries, source settings and saved Apollo
    people of the organization. Call it as the FIRST statement of the transaction. Without it, several first
    saves of the same thing at once deadlock on MariaDB (each loser of the duplicate key keeps a shared lock
    on it and then asks for an exclusive one) and the losers' requests fail; with it they run one after the
    other and the later ones find the row the first made.
    """
    await _lock_month(session, org_id, "admin", provider="prospect_admin")


def _lock_doc_type(provider: str) -> str:
    """Apollo keeps the lock row it has always had; each other provider's calls are serialised on its own."""
    return LOCK_DOC_TYPE if provider == PROVIDER else f"prospect_calls_{provider}"


async def _lock_month(session: AsyncSession, org_id: uuid.UUID, month: str, provider: str = PROVIDER) -> None:
    """Takes the month's lock row (creating it the first time) until the transaction ends."""
    doc_type = _lock_doc_type(provider)
    query = (
        select(InvoiceSeries)
        .where(
            InvoiceSeries.organization_id == org_id,
            InvoiceSeries.scope_key == ORGANIZATION_SCOPE,
            InvoiceSeries.doc_type == doc_type,
            InvoiceSeries.fiscal_year == month,
        )
        .with_for_update()
    )
    # Make the row if it is missing, without a failing INSERT: two first requests that SELECT ... FOR
    # UPDATE a missing row and then INSERT it deadlock on MariaDB (gap locks), and the loser's whole
    # transaction is rolled back. A no-op "insert or ignore" makes the second wait for the first instead.
    values = dict(
        organization_id=org_id, scope_key=ORGANIZATION_SCOPE, doc_type=doc_type,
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
    (spent, held): Apollo credits settled, and credits held by reservations still open. `lock=True` reads
    the latest committed rows and locks them (a current read): under MariaDB's default REPEATABLE READ a
    plain SELECT would answer from the snapshot the transaction took at its first read, and so miss a
    reservation committed while this one waited for the month's lock.
    """
    return await provider_totals(session, org_id, PROVIDER, month=month, lock=lock)


async def provider_totals(
    session: AsyncSession, org_id: uuid.UUID, provider: str, *, month: str, since: Optional[datetime] = None,
    lock: bool = False,
) -> tuple[int, int]:
    """`month_totals` for any provider; `since` (naive UTC) narrows it to what was started from then on (a day)."""
    conditions = [
        ProspectCreditUse.organization_id == org_id,
        ProspectCreditUse.provider == provider,
        ProspectCreditUse.month == month,
    ]
    if since is not None:
        conditions.append(ProspectCreditUse.created_at >= since)
    settled_query = select(func.coalesce(func.sum(ProspectCreditUse.spent), 0)).where(
        *conditions, ProspectCreditUse.status == "settled"
    )
    held_query = select(func.coalesce(func.sum(ProspectCreditUse.reserved), 0)).where(
        *conditions, ProspectCreditUse.status == "reserved"
    )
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
    limit = await provider_limit(session, org_id, PROVIDER)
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


async def provider_limit(session: AsyncSession, org_id: uuid.UUID, provider: str) -> int:
    """
    The company's own monthly limit for the provider (Apollo credits, OpenCorporates calls): what it saved in its
    setup, else the server's starting value; 0 means none allowed. Only this company's row is read.
    """
    saved = (
        await session.execute(
            select(ProspectProviderKey.monthly_limit).where(
                ProspectProviderKey.organization_id == org_id, ProspectProviderKey.provider == provider
            )
        )
    ).scalar_one_or_none()
    if saved is not None:
        return saved
    if provider == PROVIDER:
        return settings.apollo_default_monthly_credit_limit
    return settings.opencorporates_default_monthly_call_limit


# ---------------------------------------------------------------- calls to a provider billed by the call


class CallLimitReached(Exception):
    """A provider's call limit (per month or per day) would be passed; `period` says which."""

    def __init__(self, provider: str, period: str, limit: int) -> None:
        super().__init__(f"{provider} {period} call limit {limit} reached")
        self.provider, self.period, self.limit = provider, period, limit


def day_start_utc(now: Optional[datetime] = None) -> datetime:
    """Midnight of the Asia/Kolkata day, as a naive UTC time (what `created_at` holds)."""
    local = (now or datetime.now(timezone.utc)).astimezone(IST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)


async def reserve_call(
    session: AsyncSession, org_id: uuid.UUID, provider: str, *, monthly_limit: int, daily_limit: int
) -> ProspectCreditUse:
    """
    Counts one call BEFORE it is made and COMMITS, so a limit holds when several processes run at
    once: serialised on the provider's lock row, then the month's and the day's totals are read with
    locking reads. Call it on a session that has not read anything yet (see `lock_month`). Raises
    CallLimitReached, after rolling back, when the call would pass either limit. Settle the use with
    `finish_call` (or give it back when the call certainly did not reach the provider).
    """
    month = current_month()
    await _lock_month(session, org_id, month, provider)
    spent, held = await provider_totals(session, org_id, provider, month=month, lock=True)
    if spent + held + 1 > monthly_limit:
        await session.rollback()
        raise CallLimitReached(provider, "monthly", monthly_limit)
    day_spent, day_held = await provider_totals(
        session, org_id, provider, month=month, since=day_start_utc(), lock=True
    )
    if day_spent + day_held + 1 > daily_limit:
        await session.rollback()
        raise CallLimitReached(provider, "daily", daily_limit)
    use = ProspectCreditUse(
        organization_id=org_id, provider=provider, month=month, kind=CALL_KIND, reserved=1, spent=0,
        actor_user_id=SYSTEM_USER_ID, status="reserved",
    )
    session.add(use)
    await session.commit()
    return use


async def finish_call(session: AsyncSession, use_id: uuid.UUID, *, made: bool) -> None:
    """The call was made (it counts) or certainly never reached the provider (it is given back). Commits."""
    if made:
        await settle(session, use_id, 1)
    else:
        await release(session, use_id)
    await session.commit()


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
    session: AsyncSession, org_id: uuid.UUID, kind: Optional[str] = None, *, prospect_id: Optional[uuid.UUID] = None,
    lead_id: Optional[uuid.UUID] = None, statuses: tuple[str, ...] = ("reserved",), lock: bool = False,
) -> Optional[ProspectCreditUse]:
    """The latest credit use of this kind (or any kind when `kind` is None) for the prospect or lead in one of the statuses (`lock`: a current, locking read)."""
    query = select(ProspectCreditUse).where(
        ProspectCreditUse.organization_id == org_id,
        ProspectCreditUse.status.in_(statuses),
    )
    if kind is not None:
        query = query.where(ProspectCreditUse.kind == kind)
    if prospect_id is not None:
        query = query.where(ProspectCreditUse.prospect_id == prospect_id)
    if lead_id is not None:
        query = query.where(ProspectCreditUse.lead_id == lead_id)
    query = query.order_by(ProspectCreditUse.created_at.desc()).limit(1)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalars().first()
