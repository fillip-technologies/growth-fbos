"""
The posting engine: the one way anything is written to the ledger.

`post_entry` checks that debits equal credits (Decimal, two places), that there are at least two
lines, each a debit or a credit, on active accounts of the organization, and that the month is open;
then it numbers the entry (JV/<fiscal year>/00001, the counter row locked while the number is taken).
Posting the same source key again returns the entry already made, or refuses when the lines differ.

A manual entry may first be saved `pending` (`save_pending`): checked the same way, but without a
number and outside every balance until `approve_pending` posts it.

Posted entries are never edited. `reverse_entry` writes the mirror entry and marks the original
reversed. `sync_source` keeps a document's entries in step with what the document says now: an
entry that no longer matches is reversed and a new one posted (`recorded`, then `recorded#2`...).

Nothing here commits: the caller commits the document and its entries in one transaction.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from exceptions import (
    EntryNotReversibleError, SourceAlreadyPostedError, UnbalancedEntryError, ValidationFailedError,
)
from finance.money import ZERO, round_money, to_decimal
from models.ledger import DIMENSIONS, JournalCounter, JournalEntry, JournalLine, LedgerAccount
from services import periods

POSTED, REVERSED, PENDING, REJECTED = "posted", "reversed", "pending", "rejected"
IN_BOOKS = (POSTED, REVERSED)  # what balances and reports read
BOOKS_CURRENCY = "INR"


@dataclass(frozen=True)
class LineSpec:
    account_id: uuid.UUID
    debit: Decimal = ZERO
    credit: Decimal = ZERO
    memo: Optional[str] = None
    dimensions: dict = field(default_factory=dict)  # keys from models.ledger.DIMENSIONS

    def key(self) -> tuple:
        return (
            str(self.account_id), f"{self.debit:.2f}", f"{self.credit:.2f}",
            *(str(self.dimensions.get(name) or "") for name in DIMENSIONS),
        )


@dataclass(frozen=True)
class Desired:
    """What one event of a document should have in the ledger."""

    entry_date: date
    lines: list[LineSpec]
    memo: Optional[str] = None


@dataclass(frozen=True)
class Source:
    organization_id: uuid.UUID
    service: str
    type: str
    id: Optional[uuid.UUID]


def _clean(lines: list[LineSpec], currency: str) -> list[LineSpec]:
    """Lines rounded to the currency, zero lines dropped, each checked to be a debit or a credit."""
    cleaned = []
    for index, line in enumerate(lines):
        debit = round_money(to_decimal(line.debit), currency)
        credit = round_money(to_decimal(line.credit), currency)
        if debit < ZERO or credit < ZERO:
            raise ValidationFailedError(f"lines[{index}]", "debit and credit cannot be negative")
        if debit > ZERO and credit > ZERO:
            raise ValidationFailedError(f"lines[{index}]", "a line is either a debit or a credit, not both")
        unknown = set(line.dimensions) - set(DIMENSIONS)
        if unknown:
            raise ValidationFailedError(f"lines[{index}]", f"unknown dimension {sorted(unknown)[0]}")
        if debit == ZERO and credit == ZERO:
            continue
        cleaned.append(LineSpec(line.account_id, debit, credit, line.memo, dict(line.dimensions)))
    return cleaned


def _check_balance(lines: list[LineSpec]) -> Decimal:
    debits = sum((line.debit for line in lines), ZERO)
    credits = sum((line.credit for line in lines), ZERO)
    if debits != credits:
        raise UnbalancedEntryError(debits, credits)
    if len(lines) < 2 or debits == ZERO:
        raise ValidationFailedError("lines", "an entry needs at least one debit and one credit")
    return debits


async def _check_accounts(session: AsyncSession, organization_id: uuid.UUID, lines: list[LineSpec]) -> None:
    ids = {line.account_id for line in lines}
    rows = (await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ids)))).scalars().all()
    found = {account.id: account for account in rows if account.organization_id == organization_id}
    for index, line in enumerate(lines):
        account = found.get(line.account_id)
        if account is None:
            raise ValidationFailedError(f"lines[{index}].account_id", "no such account in this organization")
        if not account.is_active:
            raise ValidationFailedError(f"lines[{index}].account_id", f"account {account.code} {account.name} is switched off")


async def _next_number(session: AsyncSession, organization_id: uuid.UUID, fiscal_year: str) -> str:
    await session.execute(
        insert_ignore(JournalCounter), [{"organization_id": organization_id, "fiscal_year": fiscal_year, "last_number": 0}]
    )
    counter = await session.scalar(
        select(JournalCounter)
        .where(JournalCounter.organization_id == organization_id, JournalCounter.fiscal_year == fiscal_year)
        .with_for_update()
    )
    counter.last_number += 1
    return f"JV/{fiscal_year}/{counter.last_number:05d}"


async def entry_lines(session: AsyncSession, entry_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[JournalLine]]:
    if not entry_ids:
        return {}
    rows = (
        await session.execute(
            select(JournalLine).where(JournalLine.entry_id.in_(entry_ids)).order_by(JournalLine.entry_id, JournalLine.line_no)
        )
    ).scalars().all()
    grouped: dict[uuid.UUID, list[JournalLine]] = {entry_id: [] for entry_id in entry_ids}
    for line in rows:
        grouped[line.entry_id].append(line)
    return grouped


def _spec_of(line: JournalLine) -> LineSpec:
    return LineSpec(
        line.account_id, Decimal(line.debit), Decimal(line.credit), line.memo,
        {name: getattr(line, name) for name in DIMENSIONS if getattr(line, name) is not None},
    )


def _same(lines: list[JournalLine], specs: list[LineSpec]) -> bool:
    return sorted(_spec_of(line).key() for line in lines) == sorted(spec.key() for spec in specs)


async def _by_source_key(session: AsyncSession, source: Source, event: str) -> Optional[JournalEntry]:
    query = select(JournalEntry).where(
        JournalEntry.organization_id == source.organization_id,
        JournalEntry.source_service == source.service,
        JournalEntry.source_type == source.type,
        JournalEntry.source_event == event,
    )
    query = query.where(JournalEntry.source_id.is_(None) if source.id is None else JournalEntry.source_id == source.id)
    return await session.scalar(query)


async def post_entry(
    session: AsyncSession,
    source: Source,
    event: str,
    entry_date: date,
    lines: list[LineSpec],
    *,
    memo: Optional[str] = None,
    created_by: Optional[uuid.UUID] = None,
    approved_by: Optional[uuid.UUID] = None,
    currency: str = BOOKS_CURRENCY,
    reversal_of: Optional[JournalEntry] = None,
) -> JournalEntry:
    cleaned = _clean(lines, currency)
    existing = await _by_source_key(session, source, event)
    if existing is not None:
        if existing.entry_date == entry_date and _same((await entry_lines(session, [existing.id]))[existing.id], cleaned):
            return existing
        raise SourceAlreadyPostedError()

    total = _check_balance(cleaned)
    await _check_accounts(session, source.organization_id, cleaned)
    period = await periods.open_period_on(session, source.organization_id, entry_date)

    entry = JournalEntry(
        id=uuid.uuid4(),
        organization_id=source.organization_id,
        entry_no=await _next_number(session, source.organization_id, period.fiscal_year),
        entry_date=entry_date,
        period_id=period.id,
        source_service=source.service,
        source_type=source.type,
        source_id=source.id,
        source_event=event,
        memo=memo[:500] if memo else None,
        currency=currency,
        total=total,
        status=POSTED,
        reversal_of_id=reversal_of.id if reversal_of is not None else None,
        created_by=created_by,
        approved_by=approved_by,
    )
    session.add(entry)
    _add_lines(session, entry, cleaned)
    await session.flush()
    return entry


def _add_lines(session: AsyncSession, entry: JournalEntry, lines: list[LineSpec]) -> None:
    for number, line in enumerate(lines, start=1):
        session.add(JournalLine(
            id=uuid.uuid4(), entry_id=entry.id, line_no=number, account_id=line.account_id,
            debit=line.debit, credit=line.credit, currency=entry.currency, fx_rate=Decimal("1"),
            memo=line.memo[:500] if line.memo else None, **line.dimensions,
        ))


async def save_pending(
    session: AsyncSession,
    source: Source,
    event: str,
    entry_date: date,
    lines: list[LineSpec],
    *,
    memo: Optional[str] = None,
    created_by: Optional[uuid.UUID] = None,
    currency: str = BOOKS_CURRENCY,
) -> JournalEntry:
    """An entry waiting for approval. A day that could never post (closed, locked) is refused now."""
    cleaned = _clean(lines, currency)
    total = _check_balance(cleaned)
    await _check_accounts(session, source.organization_id, cleaned)
    period = await periods.open_period_on(session, source.organization_id, entry_date)
    entry = JournalEntry(
        id=uuid.uuid4(), organization_id=source.organization_id, entry_no=None, entry_date=entry_date,
        period_id=period.id, source_service=source.service, source_type=source.type, source_id=source.id,
        source_event=event, memo=memo[:500] if memo else None, currency=currency, total=total, status=PENDING,
        created_by=created_by,
    )
    session.add(entry)
    _add_lines(session, entry, cleaned)
    await session.flush()
    return entry


async def approve_pending(session: AsyncSession, entry: JournalEntry, *, approved_by: uuid.UUID) -> JournalEntry:
    """Post a pending entry: checked again (month, lock, accounts may have changed) and numbered now."""
    lines = (await entry_lines(session, [entry.id]))[entry.id]
    await _check_accounts(session, entry.organization_id, [_spec_of(line) for line in lines])
    period = await periods.open_period_on(session, entry.organization_id, entry.entry_date)
    entry.entry_no = await _next_number(session, entry.organization_id, period.fiscal_year)
    entry.period_id = period.id
    entry.status = POSTED
    entry.approved_by = approved_by
    entry.decided_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.flush()
    return entry


async def reverse_entry(
    session: AsyncSession, entry: JournalEntry, *, created_by: Optional[uuid.UUID] = None, memo: Optional[str] = None
) -> JournalEntry:
    """The mirror entry, on the original's date (so a closed month refuses it). Reversing twice returns the first reversal."""
    if entry.reversal_of_id is not None:
        raise EntryNotReversibleError("A reversal cannot itself be reversed; post a new entry instead")
    if entry.status not in IN_BOOKS:
        raise EntryNotReversibleError("Only a posted entry can be reversed")
    if entry.status == REVERSED and entry.reversed_by_id is not None:
        reversal = await session.get(JournalEntry, entry.reversed_by_id)
        if reversal is not None:
            return reversal
    original_lines = (await entry_lines(session, [entry.id]))[entry.id]
    mirror = [
        LineSpec(line.account_id, Decimal(line.credit), Decimal(line.debit), line.memo, _spec_of(line).dimensions)
        for line in original_lines
    ]
    source = Source(entry.organization_id, entry.source_service, entry.source_type, entry.source_id)
    reversal = await post_entry(
        session, source, f"reversal:{entry.entry_no}", entry.entry_date, mirror,
        memo=memo or f"Reverses {entry.entry_no}", created_by=created_by, currency=entry.currency, reversal_of=entry,
    )
    entry.status = REVERSED
    entry.reversed_by_id = reversal.id
    await session.flush()
    return reversal


async def current_entries(session: AsyncSession, source: Source) -> list[JournalEntry]:
    """The source's entries that stand: posted, not reversed, not reversals."""
    query = select(JournalEntry).where(
        JournalEntry.organization_id == source.organization_id,
        JournalEntry.source_service == source.service,
        JournalEntry.source_type == source.type,
        JournalEntry.status == POSTED,
        JournalEntry.reversal_of_id.is_(None),
    )
    query = query.where(JournalEntry.source_id.is_(None) if source.id is None else JournalEntry.source_id == source.id)
    return list((await session.execute(query.order_by(JournalEntry.created_at))).scalars().all())


async def _event_name(session: AsyncSession, source: Source, base: str) -> str:
    """`base` the first time, then base#2, base#3... (each posting of an event needs its own key)."""
    query = select(JournalEntry.source_event).where(
        JournalEntry.organization_id == source.organization_id,
        JournalEntry.source_service == source.service,
        JournalEntry.source_type == source.type,
        JournalEntry.source_id == source.id,
    )
    used = set((await session.execute(query)).scalars().all())
    if base not in used:
        return base
    number = 2
    while f"{base}#{number}" in used:
        number += 1
    return f"{base}#{number}"


async def sync_source(
    session: AsyncSession, source: Source, desired: dict[str, Desired], *, created_by: Optional[uuid.UUID] = None
) -> list[JournalEntry]:
    """Make the source's standing entries match `desired` (event → lines); returns the entries that stand after."""
    standing = {entry.source_event.split("#")[0]: entry for entry in await current_entries(session, source)}
    lines_by_entry = await entry_lines(session, [entry.id for entry in standing.values()])
    result = []
    for base in list(standing) + [event for event in desired if event not in standing]:
        current, wanted = standing.get(base), desired.get(base)
        if wanted is not None:
            wanted = Desired(wanted.entry_date, _clean(wanted.lines, BOOKS_CURRENCY), wanted.memo)
        if current is not None and wanted is not None and current.entry_date == wanted.entry_date and _same(lines_by_entry[current.id], wanted.lines):
            result.append(current)
            continue
        if current is not None:
            await reverse_entry(session, current, created_by=created_by)
        if wanted is not None and wanted.lines:
            event = await _event_name(session, source, base)
            result.append(await post_entry(
                session, source, event, wanted.entry_date, wanted.lines, memo=wanted.memo, created_by=created_by,
            ))
    return result
