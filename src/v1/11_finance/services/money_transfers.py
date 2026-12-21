"""
Transfers between the company's own money accounts (bank, cash, card, gateway).

Posting (source `finance / money_transfer / <id>`, event `made`, via `sync_source`):
- Dr `to_account_id` / Cr `from_account_id`

Transfers whose matched statement line is in a finished reconciliation refuse edit and delete.
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import LineAlreadyMatchedError, MoneyTransferNotFoundError, ReconciledLineError, ValidationFailedError
from finance.money import to_decimal
from models.banking import BankTransaction, BankTransactionMatch, BankTransactionSplit, MoneyAccount, MoneyTransfer
from models.ledger import LedgerAccount
from schemas.banking import MoneyTransferCreate, MoneyTransferResponse, MoneyTransferUpdate
from schemas.common import PageMeta
from schemas.finance import LedgerEntryRef
from services import chart_of_accounts as chart
from services import ledger_postings, list_search
from services.pagination import paginate
from services.posting import Desired, LineSpec, Source, sync_source
from services.versioning import check_version

SOURCE_TYPE = "money_transfer"


def _source(organization_id: uuid.UUID, transfer_id: uuid.UUID) -> Source:
    return Source(organization_id, ledger_postings.SERVICE, SOURCE_TYPE, transfer_id)


async def get_transfer(
    session: AsyncSession, organization_id: uuid.UUID, transfer_id: uuid.UUID
) -> MoneyTransfer:
    transfer = await session.get(MoneyTransfer, transfer_id)
    if transfer is None or transfer.organization_id != organization_id:
        raise MoneyTransferNotFoundError()
    return transfer


async def matched_transactions(
    session: AsyncSession, organization_id: uuid.UUID, transfer_id: uuid.UUID
) -> list[BankTransaction]:
    return list(
        (
            await session.execute(
                select(BankTransaction)
                .join(BankTransactionMatch, BankTransactionMatch.bank_transaction_id == BankTransaction.id)
                .where(
                    BankTransactionMatch.organization_id == organization_id,
                    BankTransactionMatch.record_type == "transfer",
                    BankTransactionMatch.record_id == transfer_id,
                )
            )
        ).scalars().all()
    )


async def _ensure_no_reconciled_match(
    session: AsyncSession, organization_id: uuid.UUID, transfer_id: uuid.UUID
) -> list[BankTransaction]:
    txns = await matched_transactions(session, organization_id, transfer_id)
    if any(t.reconciliation_id is not None for t in txns):
        raise ReconciledLineError()
    return txns


async def _validate_transfer_accounts(
    session: AsyncSession, organization_id: uuid.UUID, from_account_id: uuid.UUID, to_account_id: uuid.UUID
) -> None:
    if from_account_id == to_account_id:
        raise ValidationFailedError("to_account_id", "must be different from the source account")
    await chart.money_account(session, organization_id, from_account_id, "from_account_id")
    await chart.money_account(session, organization_id, to_account_id, "to_account_id")


async def _sync_transfer(
    session: AsyncSession, transfer: MoneyTransfer, *, user_id: uuid.UUID
) -> None:
    amount = to_decimal(transfer.amount)
    memo = transfer.memo or transfer.reference or "Transfer between accounts"
    lines = [
        LineSpec(transfer.to_account_id, debit=amount, memo=memo),
        LineSpec(transfer.from_account_id, credit=amount, memo=memo),
    ]
    await sync_source(
        session,
        _source(transfer.organization_id, transfer.id),
        {"made": Desired(transfer.transfer_date, lines, memo[:500])},
        created_by=user_id,
    )


async def build_responses(
    session: AsyncSession, organization_id: uuid.UUID, transfers: list[MoneyTransfer]
) -> list[MoneyTransferResponse]:
    if not transfers:
        return []
    ledger_ids = {t.from_account_id for t in transfers} | {t.to_account_id for t in transfers}
    ledgers = {
        la.id: la
        for la in (
            await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ledger_ids)))
        ).scalars().all()
    }
    entries_by_id = await ledger_postings.standing_entries(
        session, organization_id, SOURCE_TYPE, [t.id for t in transfers]
    )
    out: list[MoneyTransferResponse] = []
    for t in transfers:
        from_la = ledgers.get(t.from_account_id)
        to_la = ledgers.get(t.to_account_id)
        out.append(
            MoneyTransferResponse(
                id=t.id,
                from_account_id=t.from_account_id,
                from_account_name=from_la.name if from_la else None,
                to_account_id=t.to_account_id,
                to_account_name=to_la.name if to_la else None,
                transfer_date=t.transfer_date,
                amount=t.amount,
                reference=t.reference,
                memo=t.memo,
                created_by=t.created_by,
                version=t.version,
                created_at=t.created_at,
                ledger_entries=[LedgerEntryRef.model_validate(e) for e in entries_by_id.get(t.id, [])],
            )
        )
    return out


async def read_transfer(
    session: AsyncSession, organization_id: uuid.UUID, transfer_id: uuid.UUID
) -> MoneyTransferResponse:
    transfer = await get_transfer(session, organization_id, transfer_id)
    return (await build_responses(session, organization_id, [transfer]))[0]


async def list_transfers(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    account_id: Optional[uuid.UUID] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    search: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> tuple[list[MoneyTransferResponse], PageMeta]:
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    query = select(MoneyTransfer).where(MoneyTransfer.organization_id == organization_id)
    if account_id is not None:
        query = query.where(
            or_(MoneyTransfer.from_account_id == account_id, MoneyTransfer.to_account_id == account_id)
        )
    if from_date is not None:
        query = query.where(MoneyTransfer.transfer_date >= from_date)
    if to_date is not None:
        query = query.where(MoneyTransfer.transfer_date <= to_date)
    term = list_search.search_term(search)
    if term:
        query = query.where(list_search.contains(term, MoneyTransfer.reference, MoneyTransfer.memo))

    rows, meta = await paginate(
        session,
        query,
        MoneyTransfer,
        limit,
        cursor,
        order_by=MoneyTransfer.transfer_date,
        descending=True,
        page=page,
    )
    return await build_responses(session, organization_id, rows), meta


async def create_transfer(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    body: MoneyTransferCreate,
    *,
    source_bank_transaction_id: Optional[uuid.UUID] = None,
    commit: bool = True,
) -> MoneyTransfer:
    await _validate_transfer_accounts(session, organization_id, body.from_account_id, body.to_account_id)
    transfer = MoneyTransfer(
        id=uuid.uuid4(),
        organization_id=organization_id,
        from_account_id=body.from_account_id,
        to_account_id=body.to_account_id,
        transfer_date=body.transfer_date,
        amount=to_decimal(body.amount),
        reference=body.reference.strip() if body.reference else None,
        memo=body.memo.strip() if body.memo else None,
        source_bank_transaction_id=source_bank_transaction_id,
        created_by=user_id,
        version=1,
    )
    session.add(transfer)
    await session.flush()
    await _sync_transfer(session, transfer, user_id=user_id)
    if commit:
        await session.commit()
        await session.refresh(transfer)
    return transfer


async def update_transfer(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    transfer_id: uuid.UUID,
    if_match: Optional[str],
    body: MoneyTransferUpdate,
) -> MoneyTransferResponse:
    transfer = await get_transfer(session, organization_id, transfer_id)
    check_version(if_match, transfer.version)
    matched_txns = await _ensure_no_reconciled_match(session, organization_id, transfer.id)

    changes = body.model_dump(exclude_unset=True)
    if matched_txns:
        locked = [
            field for field in ("from_account_id", "to_account_id", "transfer_date", "amount")
            if field in changes and changes[field] != getattr(transfer, field)
        ]
        if locked:
            raise LineAlreadyMatchedError("Unmatch its statement lines first")
    for field in ("from_account_id", "to_account_id", "transfer_date", "amount"):
        if field in changes and changes[field] is None:
            raise ValidationFailedError(field, "cannot be empty")
    for field, value in changes.items():
        if field in ("reference", "memo") and isinstance(value, str):
            value = value.strip() or None
        setattr(transfer, field, value)

    await _validate_transfer_accounts(session, organization_id, transfer.from_account_id, transfer.to_account_id)
    await _sync_transfer(session, transfer, user_id=user_id)
    transfer.version += 1
    await session.commit()
    return await read_transfer(session, organization_id, transfer.id)


async def delete_transfer(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    transfer_id: uuid.UUID,
) -> None:
    transfer = await get_transfer(session, organization_id, transfer_id)
    matched_txns = await _ensure_no_reconciled_match(session, organization_id, transfer.id)
    for txn in matched_txns:
        await session.execute(
            delete(BankTransactionMatch).where(
                BankTransactionMatch.bank_transaction_id == txn.id,
                BankTransactionMatch.record_type == "transfer",
                BankTransactionMatch.record_id == transfer.id,
            )
        )
        txn.status = "unreviewed"
        txn.version += 1
    await sync_source(session, _source(organization_id, transfer.id), {}, created_by=user_id)
    await session.delete(transfer)
    await session.commit()


async def create_and_match_from_txn(
    session: AsyncSession,
    txn: BankTransaction,
    *,
    other_account_id: uuid.UUID,
    user_id: uuid.UUID,
    reference: Optional[str] = None,
    memo: Optional[str] = None,
) -> MoneyTransfer:
    if txn.status in ("matched", "transfer"):
        raise LineAlreadyMatchedError("Unmatch this line first")
    money_acct = await session.get(MoneyAccount, txn.money_account_id)
    if money_acct is None:
        raise ValidationFailedError("other_account_id", "source money account not found")
    if txn.direction == "out":
        from_id, to_id = money_acct.ledger_account_id, other_account_id
    else:
        from_id, to_id = other_account_id, money_acct.ledger_account_id

    transfer = await create_transfer(
        session,
        txn.organization_id,
        user_id,
        MoneyTransferCreate(
            from_account_id=from_id,
            to_account_id=to_id,
            transfer_date=txn.txn_date,
            amount=to_decimal(txn.amount),
            reference=reference or txn.reference,
            memo=memo or txn.description,
        ),
        source_bank_transaction_id=txn.id,
        commit=False,
    )
    await session.execute(delete(BankTransactionSplit).where(BankTransactionSplit.bank_transaction_id == txn.id))
    await sync_source(
        session, Source(txn.organization_id, ledger_postings.SERVICE, "bank_transaction", txn.id), {}, created_by=user_id
    )
    session.add(
        BankTransactionMatch(
            id=uuid.uuid4(),
            organization_id=txn.organization_id,
            bank_transaction_id=txn.id,
            record_type="transfer",
            record_id=transfer.id,
            amount=to_decimal(txn.amount),
            created_by=user_id,
        )
    )
    txn.status = "transfer"
    txn.exclude_reason = None
    txn.version += 1
    return transfer
