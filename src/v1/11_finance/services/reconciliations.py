"""
Bank reconciliations (Indian BRS, Money plan 3.9, P3-i & P3-j).

For a money account and `statement_date`:
- `books_balance`: ledger balance of the account up to `statement_date`.
- `bank_only`: statement lines up to `statement_date` still `unreviewed`, plus matched expenses
  still `pending_approval` (in the bank statement, not yet in the books).
- `books_only`: posted non-opening journal lines on this account up to `statement_date` that no
  bank line up to `statement_date` explains (e.g. uncleared cheques, deposits in transit).
- `adjusted_books_balance = books_balance - books_only_net`
- `difference = statement_balance - adjusted_books_balance`

Finishing requires zero `unreviewed` lines up to `statement_date` and `difference == 0`.
It locks every unlocked line on or before `statement_date` by setting `reconciliation_id`.
Only the latest finished reconciliation of an account may be undone (with a reason).
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ReconciliationNotFoundError, ReconciliationStateError, ValidationFailedError
from finance.money import ZERO, to_decimal
from models.banking import (
    BankTransaction,
    BankTransactionMatch,
    MoneyAccount,
    Reconciliation,
)
from models.finance import Expense, IncomeEntry, Investment, utcnow
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from models.payment import Payment
from schemas.banking import (
    ReconciliationBankOnlyItem,
    ReconciliationBooksOnlyItem,
    ReconciliationCreate,
    ReconciliationResponse,
    ReconciliationSummary,
)
from services import chart_of_accounts as chart
from services import money_accounts
from services.posting import POSTED

# Mapping from BankTransactionMatch.record_type to JournalEntry.source_type.
_MATCH_TO_SOURCE_TYPE = {
    "payment": "payment",
    "expense": "expense",
    "income": "income_entry",
    "investment": "investment",
    "transfer": "money_transfer",
}


async def get_reconciliation(
    session: AsyncSession, organization_id: uuid.UUID, reconciliation_id: uuid.UUID
) -> Reconciliation:
    recon = await session.get(Reconciliation, reconciliation_id)
    if recon is None or recon.organization_id != organization_id:
        raise ReconciliationNotFoundError()
    return recon


async def _latest_finished(
    session: AsyncSession, organization_id: uuid.UUID, money_account_id: uuid.UUID
) -> Optional[Reconciliation]:
    return await session.scalar(
        select(Reconciliation)
        .where(
            Reconciliation.organization_id == organization_id,
            Reconciliation.money_account_id == money_account_id,
            Reconciliation.status == "finished",
        )
        .order_by(Reconciliation.statement_date.desc(), Reconciliation.finished_at.desc())
        .limit(1)
    )


async def _record_entry_dates(
    session: AsyncSession, organization_id: uuid.UUID, match_rows: list[BankTransactionMatch]
) -> dict[tuple[str, uuid.UUID], Optional[date]]:
    """Lookup the posting date of records matched to leftover bank lines."""
    by_type: dict[str, set[uuid.UUID]] = defaultdict(set)
    for m in match_rows:
        by_type[m.record_type].add(m.record_id)
    dates: dict[tuple[str, uuid.UUID], Optional[date]] = {}
    if by_type["payment"]:
        for rid, received_at in (
            await session.execute(select(Payment.id, Payment.received_at).where(Payment.id.in_(by_type["payment"])))
        ).all():
            dates[("payment", rid)] = received_at.date() if received_at else None
    if by_type["expense"]:
        for rid, paid_on, exp_date in (
            await session.execute(
                select(Expense.id, Expense.paid_on, Expense.expense_date).where(Expense.id.in_(by_type["expense"]))
            )
        ).all():
            dates[("expense", rid)] = paid_on or exp_date
    if by_type["income"]:
        for rid, rec_on in (
            await session.execute(select(IncomeEntry.id, IncomeEntry.received_on).where(IncomeEntry.id.in_(by_type["income"])))
        ).all():
            dates[("income", rid)] = rec_on
    if by_type["investment"]:
        inv_ids = by_type["investment"]
        closed_dates: dict[uuid.UUID, date] = {}
        for src_id, src_event, entry_date in (
            await session.execute(
                select(JournalEntry.source_id, JournalEntry.source_event, JournalEntry.entry_date).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.source_type == "investment",
                    JournalEntry.source_id.in_(inv_ids),
                    JournalEntry.status == POSTED,
                    JournalEntry.reversal_of_id.is_(None),
                )
            )
        ).all():
            if src_id is not None and src_event.split("#")[0] == "closed":
                closed_dates[src_id] = entry_date
        for rid, start_date, maturity_date, current_value_on in (
            await session.execute(
                select(
                    Investment.id,
                    Investment.start_date,
                    Investment.maturity_date,
                    Investment.current_value_on,
                ).where(Investment.id.in_(inv_ids))
            )
        ).all():
            dates[("investment", rid, "out")] = start_date
            dates[("investment", rid, "in")] = closed_dates.get(rid) or maturity_date or current_value_on or start_date
    if by_type["journal_entry"]:
        for rid, entry_date in (
            await session.execute(select(JournalEntry.id, JournalEntry.entry_date).where(JournalEntry.id.in_(by_type["journal_entry"])))
        ).all():
            dates[("journal_entry", rid)] = entry_date
    return dates


def _bank_only_after_net(account_type: str, items: list[ReconciliationBankOnlyItem]) -> Decimal:
    net = ZERO
    for item in items:
        if item.reason != "in_books_after_statement_date":
            continue
        amt = to_decimal(item.amount)
        debit = amt if item.direction == "in" else ZERO
        credit = amt if item.direction == "out" else ZERO
        net += chart.signed_balance(account_type, debit, credit)
    return net


async def _compute_snapshot(
    session: AsyncSession,
    organization_id: uuid.UUID,
    money_account: MoneyAccount,
    ledger: LedgerAccount,
    statement_date: date,
    statement_balance: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal, list[ReconciliationBankOnlyItem], list[ReconciliationBooksOnlyItem], int]:
    """Compute (books_balance, books_only_net, adjusted_books, difference, bank_only, books_only, unreviewed_count)."""
    totals = await chart.account_totals(session, organization_id, as_of=statement_date)
    debit_tot, credit_tot = totals.get(ledger.id, (ZERO, ZERO))
    books_balance = chart.signed_balance(ledger.account_type, debit_tot, credit_tot)

    # Statement lines up to statement_date on this account.
    txns = list(
        (
            await session.execute(
                select(BankTransaction)
                .where(
                    BankTransaction.organization_id == organization_id,
                    BankTransaction.money_account_id == money_account.id,
                    BankTransaction.txn_date <= statement_date,
                )
                .order_by(BankTransaction.txn_date, BankTransaction.statement_seq, BankTransaction.created_at)
            )
        ).scalars().all()
    )
    txn_by_id = {t.id: t for t in txns}
    txn_ids = list(txn_by_id.keys())

    categorized_txn_ids = {t.id for t in txns if t.status == "categorized"}

    match_rows: list[BankTransactionMatch] = []
    if txn_ids:
        match_rows = list(
            (
                await session.execute(
                    select(BankTransactionMatch).where(
                        BankTransactionMatch.organization_id == organization_id,
                        BankTransactionMatch.bank_transaction_id.in_(txn_ids),
                    )
                )
            ).scalars().all()
        )

    # Check matched expenses that are still waiting for approval.
    expense_match_ids = {m.record_id for m in match_rows if m.record_type == "expense"}
    waiting_expense_ids: set[uuid.UUID] = set()
    if expense_match_ids:
        waiting_expense_ids = set(
            (
                await session.execute(
                    select(Expense.id).where(
                        Expense.id.in_(expense_match_ids),
                        Expense.approval_status == "pending_approval",
                    )
                )
            ).scalars().all()
        )

    bank_only: list[ReconciliationBankOnlyItem] = []
    unreviewed_count = 0
    for t in txns:
        if t.status == "unreviewed":
            unreviewed_count += 1
            bank_only.append(
                ReconciliationBankOnlyItem(
                    bank_transaction_id=t.id,
                    txn_date=t.txn_date,
                    direction=t.direction,
                    amount=to_decimal(t.amount),
                    description=t.description,
                    reference=t.reference,
                    status=t.status,
                    reason="unreviewed",
                )
            )
    for m in match_rows:
        if m.record_type == "expense" and m.record_id in waiting_expense_ids:
            t = txn_by_id[m.bank_transaction_id]
            bank_only.append(
                ReconciliationBankOnlyItem(
                    bank_transaction_id=t.id,
                    txn_date=t.txn_date,
                    direction=t.direction,
                    amount=to_decimal(m.amount),
                    description=t.description,
                    reference=t.reference,
                    status=t.status,
                    reason="waiting_for_approval",
                )
            )

    # Remaining explained amount per (source_type, source_id, direction) and per direct journal_entry_id.
    explained_by_source: dict[tuple[str, uuid.UUID, str], Decimal] = defaultdict(lambda: ZERO)
    explained_by_entry: dict[tuple[uuid.UUID, str], Decimal] = defaultdict(lambda: ZERO)
    for m in match_rows:
        t = txn_by_id[m.bank_transaction_id]
        amt = to_decimal(m.amount)
        if m.record_type == "journal_entry":
            explained_by_entry[(m.record_id, t.direction)] += amt
        elif m.record_type in _MATCH_TO_SOURCE_TYPE:
            src_type = _MATCH_TO_SOURCE_TYPE[m.record_type]
            explained_by_source[(src_type, m.record_id, t.direction)] += amt

    # Posted, non-reversal journal lines on this ledger account up to statement_date.
    je_rows = (
        await session.execute(
            select(JournalLine, JournalEntry)
            .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.entry_date <= statement_date,
                JournalEntry.status == POSTED,
                JournalEntry.reversal_of_id.is_(None),
                JournalLine.account_id == ledger.id,
            )
            .order_by(JournalEntry.entry_date, JournalEntry.entry_no, JournalLine.line_no)
        )
    ).all()

    books_only: list[ReconciliationBooksOnlyItem] = []
    books_only_net = ZERO

    for line, entry in je_rows:
        # Opening balances are part of books_balance and not treated as unreconciled items.
        if entry.source_type == "opening_balance":
            continue
        # Categorized bank lines explain their own entry.
        if entry.source_type == "bank_transaction" and entry.source_id in categorized_txn_ids:
            continue

        line_debit = to_decimal(line.debit)
        line_credit = to_decimal(line.credit)
        line_amt = line_debit if line_debit > ZERO else line_credit
        line_dir = "in" if line_debit > ZERO else "out"

        remaining = line_amt
        # Consume direct journal_entry matches first.
        entry_key = (entry.id, line_dir)
        avail_entry = explained_by_entry.get(entry_key, ZERO)
        if avail_entry > ZERO:
            used = min(remaining, avail_entry)
            explained_by_entry[entry_key] -= used
            remaining -= used

        # Consume record matches (payment, expense, income, investment, transfer).
        if remaining > ZERO and entry.source_id is not None:
            src_key = (entry.source_type, entry.source_id, line_dir)
            avail_src = explained_by_source.get(src_key, ZERO)
            if avail_src > ZERO:
                used = min(remaining, avail_src)
                explained_by_source[src_key] -= used
                remaining -= used

        if remaining > ZERO:
            unexp_debit = remaining if line_dir == "in" else ZERO
            unexp_credit = remaining if line_dir == "out" else ZERO
            signed_effect = chart.signed_balance(ledger.account_type, unexp_debit, unexp_credit)
            books_only_net += signed_effect
            books_only.append(
                ReconciliationBooksOnlyItem(
                    entry_id=entry.id,
                    entry_no=entry.entry_no,
                    entry_date=entry.entry_date,
                    source_type=entry.source_type,
                    source_id=entry.source_id,
                    memo=line.memo or entry.memo,
                    debit=unexp_debit,
                    credit=unexp_credit,
                    amount=signed_effect,
                )
            )

    # R5.1: matched bank lines <= statement_date whose book entry is posted after statement_date.
    leftover_matches: list[tuple[BankTransactionMatch, BankTransaction, Decimal]] = []
    for m in match_rows:
        if m.record_type == "expense" and m.record_id in waiting_expense_ids:
            continue
        t = txn_by_id[m.bank_transaction_id]
        amt = to_decimal(m.amount)
        if m.record_type == "journal_entry":
            key = (m.record_id, t.direction)
            avail = explained_by_entry.get(key, ZERO)
            if avail > ZERO:
                used = min(amt, avail)
                explained_by_entry[key] -= used
                leftover_matches.append((m, t, used))
        elif m.record_type in _MATCH_TO_SOURCE_TYPE:
            src_type = _MATCH_TO_SOURCE_TYPE[m.record_type]
            key = (src_type, m.record_id, t.direction)
            avail = explained_by_source.get(key, ZERO)
            if avail > ZERO:
                used = min(amt, avail)
                explained_by_source[key] -= used
                leftover_matches.append((m, t, used))

    if leftover_matches:
        from models.banking import MoneyTransfer

        record_dates = await _record_entry_dates(session, organization_id, [m for m, _, _ in leftover_matches])
        transfer_ids = {m.record_id for m, _, _ in leftover_matches if m.record_type == "transfer"}
        if transfer_ids:
            for tid, tr_date in (
                await session.execute(select(MoneyTransfer.id, MoneyTransfer.transfer_date).where(MoneyTransfer.id.in_(transfer_ids)))
            ).all():
                record_dates[("transfer", tid)] = tr_date
        for m, t, amt in leftover_matches:
            rec_date = (
                record_dates.get(("investment", m.record_id, t.direction))
                if m.record_type == "investment"
                else record_dates.get((m.record_type, m.record_id))
            )
            bank_only.append(
                ReconciliationBankOnlyItem(
                    bank_transaction_id=t.id,
                    txn_date=t.txn_date,
                    direction=t.direction,
                    amount=amt,
                    description=t.description,
                    reference=t.reference,
                    status=t.status,
                    reason="in_books_after_statement_date",
                    record_type=m.record_type,
                    record_id=m.record_id,
                    record_date=rec_date,
                )
            )

    bank_after_net = _bank_only_after_net(ledger.account_type, bank_only)
    adjusted_books = books_balance - books_only_net + bank_after_net
    difference = to_decimal(statement_balance) - adjusted_books
    return books_balance, books_only_net, adjusted_books, difference, bank_only, books_only, unreviewed_count


def _summary_from_row(recon: Reconciliation, account_name: Optional[str]) -> ReconciliationSummary:
    return ReconciliationSummary(
        id=recon.id,
        money_account_id=recon.money_account_id,
        money_account_name=account_name,
        statement_date=recon.statement_date,
        statement_balance=recon.statement_balance,
        books_balance=recon.books_balance,
        uncleared_total=recon.uncleared_total,
        status=recon.status,
        finished_by=recon.finished_by,
        finished_at=recon.finished_at,
        undone_by=recon.undone_by,
        undone_at=recon.undone_at,
        undo_reason=recon.undo_reason,
        created_at=recon.created_at,
    )


async def list_reconciliations(
    session: AsyncSession, organization_id: uuid.UUID, money_account_id: uuid.UUID
) -> list[ReconciliationSummary]:
    account, ledger = await money_accounts.get_money_account_pair(session, organization_id, money_account_id)
    rows = (
        await session.execute(
            select(Reconciliation)
            .where(
                Reconciliation.organization_id == organization_id,
                Reconciliation.money_account_id == account.id,
            )
            .order_by(Reconciliation.statement_date.desc(), Reconciliation.created_at.desc())
        )
    ).scalars().all()
    return [_summary_from_row(r, ledger.name) for r in rows]


async def read_reconciliation(
    session: AsyncSession, organization_id: uuid.UUID, reconciliation_id: uuid.UUID
) -> ReconciliationResponse:
    recon = await get_reconciliation(session, organization_id, reconciliation_id)
    account, ledger = await money_accounts.get_money_account_pair(session, organization_id, recon.money_account_id)

    if recon.status == "in_progress":
        books_bal, books_only_net, adjusted_books, diff, bank_only, books_only, unreviewed_count = (
            await _compute_snapshot(
                session, organization_id, account, ledger, recon.statement_date, to_decimal(recon.statement_balance)
            )
        )
        can_finish = unreviewed_count == 0 and diff == ZERO
        return ReconciliationResponse(
            **_summary_from_row(recon, ledger.name).model_dump(exclude={"books_balance", "uncleared_total"}),
            books_balance=books_bal,
            uncleared_total=books_only_net,
            bank_only=bank_only,
            books_only=books_only,
            adjusted_books_balance=adjusted_books,
            difference=diff,
            can_finish=can_finish,
            is_latest_finished=False,
        )

    saved_bank_only = [
        ReconciliationBankOnlyItem.model_validate(item) for item in (recon.bank_only or [])
    ]
    saved_books_only = [
        ReconciliationBooksOnlyItem.model_validate(item) for item in (recon.books_only or [])
    ]
    books_bal = to_decimal(recon.books_balance)
    uncleared = to_decimal(recon.uncleared_total)
    bank_after_net = _bank_only_after_net(ledger.account_type, saved_bank_only)
    adjusted = books_bal - uncleared + bank_after_net
    diff = to_decimal(recon.statement_balance) - adjusted
    is_latest = False
    if recon.status == "finished":
        latest = await _latest_finished(session, organization_id, account.id)
        is_latest = latest is not None and latest.id == recon.id
    return ReconciliationResponse(
        **_summary_from_row(recon, ledger.name).model_dump(),
        bank_only=saved_bank_only,
        books_only=saved_books_only,
        adjusted_books_balance=adjusted,
        difference=diff,
        can_finish=False,
        is_latest_finished=is_latest,
    )


async def start_reconciliation(
    session: AsyncSession,
    organization_id: uuid.UUID,
    money_account_id: uuid.UUID,
    body: ReconciliationCreate,
) -> ReconciliationResponse:
    account, _ = await money_accounts.get_money_account_pair(session, organization_id, money_account_id)

    open_recon = await session.scalar(
        select(Reconciliation.id).where(
            Reconciliation.organization_id == organization_id,
            Reconciliation.money_account_id == account.id,
            Reconciliation.status == "in_progress",
        ).limit(1)
    )
    if open_recon is not None:
        raise ReconciliationStateError("This account already has a reconciliation in progress")

    latest = await _latest_finished(session, organization_id, account.id)
    if latest is not None and body.statement_date <= latest.statement_date:
        raise ValidationFailedError(
            "statement_date",
            f"must be after the last finished reconciliation date ({latest.statement_date.isoformat()})",
        )

    recon = Reconciliation(
        id=uuid.uuid4(),
        organization_id=organization_id,
        money_account_id=account.id,
        statement_date=body.statement_date,
        statement_balance=to_decimal(body.statement_balance),
        books_balance=ZERO,
        uncleared_total=ZERO,
        status="in_progress",
    )
    session.add(recon)
    await session.commit()
    return await read_reconciliation(session, organization_id, recon.id)


async def finish_reconciliation(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    reconciliation_id: uuid.UUID,
) -> ReconciliationResponse:
    recon = await get_reconciliation(session, organization_id, reconciliation_id)
    if recon.status != "in_progress":
        raise ReconciliationStateError("Only a reconciliation in progress can be finished")

    account, ledger = await money_accounts.get_money_account_pair(session, organization_id, recon.money_account_id)
    books_bal, books_only_net, adjusted_books, diff, bank_only, books_only, unreviewed_count = (
        await _compute_snapshot(
            session, organization_id, account, ledger, recon.statement_date, to_decimal(recon.statement_balance)
        )
    )
    if unreviewed_count > 0:
        raise ReconciliationStateError(
            f"{unreviewed_count} statement line(s) up to {recon.statement_date.isoformat()} are still unreviewed"
        )
    if diff != ZERO:
        raise ReconciliationStateError(
            f"Difference must be 0.00 to finish reconciliation (currently {diff:.2f})"
        )

    await session.execute(
        update(BankTransaction)
        .where(
            BankTransaction.organization_id == organization_id,
            BankTransaction.money_account_id == account.id,
            BankTransaction.txn_date <= recon.statement_date,
            BankTransaction.reconciliation_id.is_(None),
        )
        .values(reconciliation_id=recon.id)
    )

    recon.books_balance = books_bal
    recon.uncleared_total = books_only_net
    recon.bank_only = [item.model_dump(mode="json") for item in bank_only]
    recon.books_only = [item.model_dump(mode="json") for item in books_only]
    recon.status = "finished"
    recon.finished_by = user_id
    recon.finished_at = utcnow()
    await session.commit()
    return await read_reconciliation(session, organization_id, recon.id)


async def undo_reconciliation(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    reconciliation_id: uuid.UUID,
    reason: str,
) -> ReconciliationResponse:
    recon = await get_reconciliation(session, organization_id, reconciliation_id)
    if recon.status != "finished":
        raise ReconciliationStateError("Only a finished reconciliation can be undone")
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValidationFailedError("reason", "reason is required to undo a reconciliation")

    latest = await _latest_finished(session, organization_id, recon.money_account_id)
    if latest is None or latest.id != recon.id:
        raise ReconciliationStateError("Only the latest finished reconciliation for this account can be undone")

    await session.execute(
        update(BankTransaction)
        .where(
            BankTransaction.organization_id == organization_id,
            BankTransaction.reconciliation_id == recon.id,
        )
        .values(reconciliation_id=None)
    )

    recon.status = "undone"
    recon.undone_by = user_id
    recon.undone_at = utcnow()
    recon.undo_reason = clean_reason[:500]
    await session.commit()
    return await read_reconciliation(session, organization_id, recon.id)
