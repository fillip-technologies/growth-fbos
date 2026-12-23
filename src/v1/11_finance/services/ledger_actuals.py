"""
What the books say was earned and spent, by project and by unit (Money plan phase 8, P8-g): the
one source for budget-versus-actual and project profit in other services.
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from services.posting import BOOKS_CURRENCY, IN_BOOKS


async def actuals(
    session: AsyncSession, org_id: uuid.UUID, from_date: date, to_date: date, *,
    account_type: Optional[str] = None, work_unit_id: Optional[uuid.UUID] = None, org_unit_id: Optional[uuid.UUID] = None,
    vertical_id: Optional[uuid.UUID] = None, include_untagged: bool = False,
) -> list[dict]:
    """
    One row per project, unit, account and month. Only entries that carry a project or a unit, unless
    `include_untagged` (a company-wide budget asks for everything) or a vertical is asked for.
    """
    query = (
        select(
            JournalLine.work_unit_id, JournalLine.org_unit_id, LedgerAccount.id, LedgerAccount.code,
            LedgerAccount.name, LedgerAccount.account_type, JournalEntry.entry_date,
            func.sum(JournalLine.debit - JournalLine.credit),
        )
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .where(
            JournalEntry.organization_id == org_id, JournalEntry.status.in_(IN_BOOKS),
            JournalEntry.currency == BOOKS_CURRENCY, JournalEntry.entry_date >= from_date,
            JournalEntry.entry_date <= to_date,
            LedgerAccount.account_type.in_((account_type,) if account_type else ("income", "expense")),
        )
        .group_by(
            JournalLine.work_unit_id, JournalLine.org_unit_id, LedgerAccount.id, LedgerAccount.code,
            LedgerAccount.name, LedgerAccount.account_type, JournalEntry.entry_date,
        )
    )
    if not include_untagged and vertical_id is None:
        query = query.where((JournalLine.work_unit_id.is_not(None)) | (JournalLine.org_unit_id.is_not(None)))
    if vertical_id is not None:
        query = query.where(JournalLine.vertical_id == vertical_id)
    if work_unit_id is not None:
        query = query.where(JournalLine.work_unit_id == work_unit_id)
    if org_unit_id is not None:
        query = query.where(JournalLine.org_unit_id == org_unit_id)
    totals: dict[tuple, Decimal] = {}
    for unit_of_work, unit, account_id, code, name, kind, day, net in await session.execute(query):
        key = (unit_of_work, unit, account_id, code, name, kind, day.strftime("%Y-%m"))
        net = Decimal(str(net))
        totals[key] = totals.get(key, ZERO) + (-net if kind == "income" else net)
    return [
        {
            "work_unit_id": key[0], "org_unit_id": key[1], "account_id": key[2], "account_code": key[3],
            "account_name": key[4], "account_type": key[5], "month": key[6], "amount": f"{amount:.2f}",
            "currency": BOOKS_CURRENCY,
        }
        for key, amount in sorted(totals.items(), key=lambda item: (item[0][6], item[0][3]))
        if amount != ZERO
    ]
