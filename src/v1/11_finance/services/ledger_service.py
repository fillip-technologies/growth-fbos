"""
The ledger's screens and API: accounts with balances, journal entries (made by records, by an
accountant by hand, or by another service), the general ledger of one account, the trial balance
and the opening balances.

Reports read posted lines only: a reversed entry and its reversal both stay in the books and net to
zero, so every report adds up without filtering them out.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    EntryNotPendingError, EntryNotReversibleError, JournalEntryNotFoundError, PermissionDeniedError, SelfApprovalError,
    ValidationFailedError,
)
from finance.money import ZERO
from models.ledger import DIMENSIONS, JournalEntry, JournalLine, LedgerAccount
import permissions
from schemas.common import PageMeta
from schemas.ledger import (
    AccountRef, AccountResponse, AccountTransaction, AccountTransactions, JournalEntryResponse, JournalEntrySummary,
    JournalLineResponse, ManualEntryCreate, OpeningBalanceRow, OpeningBalances, OpeningBalancesUpdate, PostingCreate,
    PostingReversalCreate, TrialBalance, TrialBalanceRow,
)
from services import chart_of_accounts as chart
from services import ledger_postings, settings_service
from services.pagination import paginate
from services.posting import (
    IN_BOOKS, PENDING, REJECTED, Desired, LineSpec, Source, approve_pending, current_entries, entry_lines, post_entry,
    reverse_entry, save_pending, sync_source,
)

MANUAL = "manual_journal"
OPENING = "opening_balance"
# Entries people may reverse by hand; the rest follow their record (edit or delete the expense instead).
HAND_REVERSIBLE = {MANUAL}
MAX_ACCOUNT_ROWS = 5000


# --------------------------------------------------------------------------- accounts


def account_response(account: LedgerAccount, totals: dict) -> AccountResponse:
    debit, credit = totals.get(account.id, (ZERO, ZERO))
    return AccountResponse.model_validate({
        **{column.key: getattr(account, column.key) for column in LedgerAccount.__table__.columns},
        "debit_total": debit,
        "credit_total": credit,
        "balance": chart.signed_balance(account.account_type, debit, credit),
    })


async def list_accounts(session: AsyncSession, organization_id: uuid.UUID, *, active_only: bool, as_of: Optional[date]) -> list[AccountResponse]:
    accounts = await chart.list_accounts(session, organization_id, active_only=active_only)
    totals = await chart.account_totals(session, organization_id, as_of)
    return [account_response(account, totals) for account in accounts]


async def read_account(session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID) -> AccountResponse:
    account = await chart.get_account(session, organization_id, account_id)
    return account_response(account, await chart.account_totals(session, organization_id))


async def money_accounts(session: AsyncSession, organization_id: uuid.UUID) -> tuple[list[LedgerAccount], uuid.UUID]:
    accounts = await chart.list_accounts(session, organization_id, active_only=True)
    usable = [a for a in accounts if a.sub_type in chart.MONEY_SUB_TYPES and a.account_type in ("asset", "liability")]
    default = await ledger_postings.money_account_id(session, organization_id)
    return usable, default


# --------------------------------------------------------------------------- journal entries


async def _accounts_by_id(session: AsyncSession, ids) -> dict[uuid.UUID, LedgerAccount]:
    ids = set(ids)
    if not ids:
        return {}
    rows = (await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ids)))).scalars().all()
    return {account.id: account for account in rows}


async def entry_response(session: AsyncSession, entry: JournalEntry) -> JournalEntryResponse:
    lines = (await entry_lines(session, [entry.id]))[entry.id]
    accounts = await _accounts_by_id(session, (line.account_id for line in lines))
    return JournalEntryResponse.model_validate({
        **{column.key: getattr(entry, column.key) for column in JournalEntry.__table__.columns},
        "lines": [
            JournalLineResponse(
                line_no=line.line_no,
                account=AccountRef.model_validate(accounts[line.account_id]),
                debit=line.debit,
                credit=line.credit,
                memo=line.memo,
                **{name: getattr(line, name) for name in DIMENSIONS},
            )
            for line in lines
        ],
    })


async def get_entry(session: AsyncSession, organization_id: uuid.UUID, entry_id: uuid.UUID) -> JournalEntry:
    entry = await session.get(JournalEntry, entry_id)
    if entry is None or entry.organization_id != organization_id:
        raise JournalEntryNotFoundError()
    return entry


async def list_entries(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    limit: int,
    cursor: Optional[str],
    page: Optional[int],
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    source_type: Optional[str] = None,
    source_id: Optional[uuid.UUID] = None,
    account_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
) -> tuple[list[JournalEntrySummary], PageMeta]:
    """Latest entry date first. Without a status: the entries in the books (not pending or rejected)."""
    query = select(JournalEntry).where(JournalEntry.organization_id == organization_id)
    if from_date:
        query = query.where(JournalEntry.entry_date >= from_date)
    if to_date:
        query = query.where(JournalEntry.entry_date <= to_date)
    if source_type:
        query = query.where(JournalEntry.source_type == source_type)
    if source_id:
        query = query.where(JournalEntry.source_id == source_id)
    query = query.where(JournalEntry.status == status if status else JournalEntry.status.in_(IN_BOOKS))
    if account_id:
        query = query.where(JournalEntry.id.in_(select(JournalLine.entry_id).where(JournalLine.account_id == account_id)))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        query = query.where(or_(JournalEntry.memo.ilike(pattern), JournalEntry.entry_no.ilike(pattern)))
    rows, meta = await paginate(
        session, query, JournalEntry, limit, cursor, order_by=JournalEntry.entry_date, descending=True, page=page
    )
    return [JournalEntrySummary.model_validate(row) for row in rows], meta


async def create_manual_entry(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: ManualEntryCreate, *, can_approve: bool
) -> JournalEntryResponse:
    """Posts at once, or waits as `pending` when the company requires approval and the maker cannot give it."""
    write = post_entry
    if not can_approve and await settings_service.journal_approval_required(session, organization_id):
        write = save_pending
    entry_id = uuid.uuid4()
    lines = [LineSpec(line.account_id, line.debit, line.credit, line.memo, line.dimensions()) for line in body.lines]
    entry = await write(
        session, Source(organization_id, ledger_postings.SERVICE, MANUAL, entry_id), "posted", body.entry_date, lines,
        memo=body.memo, created_by=user_id,
    )
    await session.commit()
    return await entry_response(session, entry)


async def reverse_by_hand(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, entry_id: uuid.UUID, memo: Optional[str],
    *, can_approve: bool,
) -> JournalEntryResponse:
    from services import bank_transactions

    # A reversal posts at once, so where journals need approval only an approver may make one.
    if not can_approve and await settings_service.journal_approval_required(session, organization_id):
        raise PermissionDeniedError(permissions.JOURNAL_APPROVE)

    entry = await get_entry(session, organization_id, entry_id)
    if entry.source_service != ledger_postings.SERVICE or entry.source_type not in HAND_REVERSIBLE:
        raise EntryNotReversibleError(
            "This entry follows the record that made it; change or delete that record instead"
        )
    await bank_transactions.ensure_record_not_reconciled(session, organization_id, "journal_entry", entry.id)
    reversal = await reverse_entry(session, entry, created_by=user_id, memo=memo)
    await session.commit()
    return await entry_response(session, reversal)


async def _pending_entry(session: AsyncSession, organization_id: uuid.UUID, entry_id: uuid.UUID) -> JournalEntry:
    """Locked, so two approvers cannot both decide it."""
    entry = await session.scalar(
        select(JournalEntry)
        .where(JournalEntry.id == entry_id, JournalEntry.organization_id == organization_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if entry is None:
        raise JournalEntryNotFoundError()
    if entry.status != PENDING:
        raise EntryNotPendingError(entry.status)
    return entry


async def approve_entry(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, entry_id: uuid.UUID
) -> JournalEntryResponse:
    entry = await _pending_entry(session, organization_id, entry_id)
    if entry.created_by == user_id:
        raise SelfApprovalError("journal entry")
    await approve_pending(session, entry, approved_by=user_id)
    await session.commit()
    return await entry_response(session, entry)


async def reject_entry(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, entry_id: uuid.UUID, reason: str
) -> JournalEntryResponse:
    entry = await _pending_entry(session, organization_id, entry_id)
    entry.status = REJECTED
    entry.rejected_by = user_id
    entry.reject_reason = reason
    entry.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.commit()
    return await entry_response(session, entry)


# --------------------------------------------------------------------------- postings from other services


async def _resolve_account(session: AsyncSession, organization_id: uuid.UUID, index: int, code: Optional[str], key: Optional[str]) -> uuid.UUID:
    column, value = (LedgerAccount.code, code) if code is not None else (LedgerAccount.system_key, key)
    account_id = await session.scalar(
        select(LedgerAccount.id).where(LedgerAccount.organization_id == organization_id, column == value)
    )
    if account_id is None:
        raise ValidationFailedError(f"lines[{index}]", f"no account '{value}' in this organization's chart")
    return account_id


def _internal_source(body) -> Source:
    if body.source_service == ledger_postings.SERVICE:
        raise ValidationFailedError("source_service", "'finance' is reserved for the ledger's own records")
    return Source(body.organization_id, body.source_service, body.source_type, body.source_id)


async def find_by_source(session: AsyncSession, source: Source, event: str) -> Optional[JournalEntry]:
    return await session.scalar(
        select(JournalEntry).where(
            JournalEntry.organization_id == source.organization_id,
            JournalEntry.source_service == source.service,
            JournalEntry.source_type == source.type,
            JournalEntry.source_id == source.id,
            JournalEntry.source_event == event,
        )
    )


async def post_from_service(session: AsyncSession, body: PostingCreate) -> tuple[JournalEntryResponse, bool]:
    """The entry and whether it was made now (False: the same event was posted before with the same lines)."""
    source = _internal_source(body)
    await chart.ensure_chart(session, body.organization_id)
    existed = await find_by_source(session, source, body.source_event) is not None
    lines = [
        LineSpec(
            await _resolve_account(session, body.organization_id, index, line.account_code, line.system_key),
            line.debit, line.credit, line.memo, line.dimensions(),
        )
        for index, line in enumerate(body.lines)
    ]
    entry = await post_entry(session, source, body.source_event, body.entry_date, lines, memo=body.memo, created_by=body.created_by)
    await session.commit()
    return await entry_response(session, entry), not existed


async def reverse_from_service(session: AsyncSession, body: PostingReversalCreate) -> JournalEntryResponse:
    source = _internal_source(body)
    entry = await find_by_source(session, source, body.source_event)
    if entry is None:
        raise JournalEntryNotFoundError()
    reversal = await reverse_entry(session, entry, created_by=body.created_by, memo=body.memo)
    await session.commit()
    return await entry_response(session, reversal)


# --------------------------------------------------------------------------- reports


async def account_transactions(
    session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID, from_date: Optional[date], to_date: Optional[date]
) -> AccountTransactions:
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    account = await chart.get_account(session, organization_id, account_id)
    opening = ZERO
    if from_date is not None:
        before = await session.execute(
            select(func.coalesce(func.sum(JournalLine.debit), 0), func.coalesce(func.sum(JournalLine.credit), 0))
            .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
            .where(JournalLine.account_id == account.id, JournalEntry.status.in_(IN_BOOKS), JournalEntry.entry_date < from_date)
        )
        debit, credit = before.one()
        opening = chart.signed_balance(account.account_type, Decimal(str(debit)), Decimal(str(credit)))
    query = (
        select(JournalLine, JournalEntry)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalLine.account_id == account.id, JournalEntry.status.in_(IN_BOOKS))
        .order_by(JournalEntry.entry_date, JournalEntry.entry_no, JournalLine.line_no)
        .limit(MAX_ACCOUNT_ROWS + 1)
    )
    if from_date:
        query = query.where(JournalEntry.entry_date >= from_date)
    if to_date:
        query = query.where(JournalEntry.entry_date <= to_date)
    rows = (await session.execute(query)).all()
    if len(rows) > MAX_ACCOUNT_ROWS:
        raise ValidationFailedError("from", f"more than {MAX_ACCOUNT_ROWS} lines; choose a shorter date range")
    balance = opening
    data = []
    for line, entry in rows:
        balance += chart.signed_balance(account.account_type, Decimal(line.debit), Decimal(line.credit))
        data.append(AccountTransaction(
            entry_id=entry.id, entry_no=entry.entry_no, entry_date=entry.entry_date, memo=entry.memo, line_memo=line.memo,
            source_type=entry.source_type, source_id=entry.source_id, debit=line.debit, credit=line.credit, balance=balance,
        ))
    return AccountTransactions(
        account=AccountRef.model_validate(account), from_date=from_date, to_date=to_date,
        opening_balance=opening, closing_balance=balance, data=data,
    )


async def trial_balance(session: AsyncSession, organization_id: uuid.UUID, as_of: Optional[date]) -> TrialBalance:
    as_of = as_of or date.today()
    accounts = await chart.list_accounts(session, organization_id)
    totals = await chart.account_totals(session, organization_id, as_of)
    rows = []
    total_debit = total_credit = ZERO
    for account in accounts:
        debit, credit = totals.get(account.id, (ZERO, ZERO))
        net = debit - credit
        if net == ZERO:
            continue
        side_debit, side_credit = (net, ZERO) if net > ZERO else (ZERO, -net)
        total_debit += side_debit
        total_credit += side_credit
        rows.append(TrialBalanceRow(account=AccountRef.model_validate(account), debit=side_debit, credit=side_credit))
    return TrialBalance(as_of=as_of, data=rows, total_debit=total_debit, total_credit=total_credit)


# --------------------------------------------------------------------------- opening balances


def _opening_source(organization_id: uuid.UUID) -> Source:
    return Source(organization_id, ledger_postings.SERVICE, OPENING, organization_id)


async def read_opening_balances(session: AsyncSession, organization_id: uuid.UUID) -> OpeningBalances:
    standing = await current_entries(session, _opening_source(organization_id))
    if not standing:
        return OpeningBalances(as_of=None, entry=None, data=[])
    entry = standing[-1]
    lines = (await entry_lines(session, [entry.id]))[entry.id]
    equity = await chart.system_account(session, organization_id, "opening_balance_equity")
    accounts = await _accounts_by_id(session, (line.account_id for line in lines))
    balancing = sum((Decimal(l.debit) - Decimal(l.credit) for l in lines if l.account_id == equity.id), ZERO)
    data = [
        OpeningBalanceRow(account=AccountRef.model_validate(accounts[line.account_id]), debit=line.debit, credit=line.credit)
        for line in lines
        if line.account_id != equity.id
    ]
    return OpeningBalances(as_of=entry.entry_date, entry=JournalEntrySummary.model_validate(entry), data=data, balancing_amount=balancing)


async def set_opening_balances(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: OpeningBalancesUpdate
) -> OpeningBalances:
    """One entry per company: replacing the balances reverses the old entry and posts the new one."""
    equity = await chart.system_account(session, organization_id, "opening_balance_equity")
    seen: set[uuid.UUID] = set()
    lines = []
    for index, line in enumerate(body.lines):
        if line.account_id == equity.id:
            raise ValidationFailedError(f"lines[{index}].account_id", "this account takes the difference by itself")
        if line.account_id in seen:
            raise ValidationFailedError(f"lines[{index}].account_id", "each account once")
        seen.add(line.account_id)
        await chart.get_account(session, organization_id, line.account_id)
        if line.debit > ZERO or line.credit > ZERO:
            lines.append(LineSpec(line.account_id, line.debit, line.credit))
    difference = sum((l.debit - l.credit for l in lines), ZERO)
    if difference > ZERO:
        lines.append(LineSpec(equity.id, credit=difference))
    elif difference < ZERO:
        lines.append(LineSpec(equity.id, debit=-difference))
    desired = {"opening": Desired(body.as_of, lines, "Opening balances")} if lines else {}
    await sync_source(session, _opening_source(organization_id), desired, created_by=user_id)
    await session.commit()
    return await read_opening_balances(session, organization_id)

