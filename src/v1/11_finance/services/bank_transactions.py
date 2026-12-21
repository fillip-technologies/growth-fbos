"""
Bank transactions: list, inspect, categorize (with splits), exclude, and reset.

Posting rules (source `finance / bank_transaction / <id>`, event `categorized`, via `sync_source`):
- money in:  Dr money account / Cr each split account
- money out: Dr each split account / Cr money account

Every write checks `If-Match` against `version`, refuses lines in a finished reconciliation,
and commits the transaction row and its journal entry in the same database transaction.
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import BankTransactionNotFoundError, LineAlreadyMatchedError, ReconciledLineError, ValidationFailedError
from finance.money import ZERO, to_decimal
from models.banking import (
    BankRule,
    BankTransaction,
    BankTransactionMatch,
    BankTransactionSplit,
    MoneyAccount,
    MoneyTransfer,
)
from models.finance import Expense
from models.ledger import LedgerAccount
from schemas.banking import (
    BankRuleRef,
    BankTransactionCategorize,
    BankTransactionMatchResponse,
    BankTransactionResponse,
    BankTransactionSplitResponse,
    RecordStatementMatch,
)
from schemas.common import PageMeta
from schemas.finance import LedgerEntryRef
from services import chart_of_accounts as chart
from services import ledger_postings, list_search
from services.pagination import paginate
from services.posting import Desired, LineSpec, Source, sync_source
from services.versioning import check_version

SOURCE_TYPE = "bank_transaction"
_DISALLOWED_SYSTEM_KEYS = frozenset({"receivables", "payables"})
_SPLIT_DIMENSIONS = ("party_type", "party_id", "work_unit_id", "org_unit_id", "gstin")


def _source(organization_id: uuid.UUID, txn_id: uuid.UUID) -> Source:
    return Source(organization_id, ledger_postings.SERVICE, SOURCE_TYPE, txn_id)


async def get_transaction(
    session: AsyncSession, organization_id: uuid.UUID, txn_id: uuid.UUID
) -> BankTransaction:
    txn = await session.get(BankTransaction, txn_id)
    if txn is None or txn.organization_id != organization_id:
        raise BankTransactionNotFoundError()
    return txn


def ensure_not_reconciled(txn: BankTransaction) -> None:
    if txn.reconciliation_id is not None:
        raise ReconciledLineError()


def ensure_not_matched(txn: BankTransaction) -> None:
    if txn.status in ("matched", "transfer"):
        raise LineAlreadyMatchedError("Unmatch this line first")


async def ensure_record_not_reconciled(
    session: AsyncSession, organization_id: uuid.UUID, record_type: str, record_id: uuid.UUID
) -> None:
    """P3-j: refuse changing money fields or deleting a record matched to a reconciled line."""
    hit = await session.scalar(
        select(BankTransaction.id)
        .join(BankTransactionMatch, BankTransactionMatch.bank_transaction_id == BankTransaction.id)
        .where(
            BankTransactionMatch.organization_id == organization_id,
            BankTransactionMatch.record_type == record_type,
            BankTransactionMatch.record_id == record_id,
            BankTransaction.reconciliation_id.is_not(None),
        )
        .limit(1)
    )
    if hit is not None:
        raise ReconciledLineError()


async def matches_for_record(
    session: AsyncSession, organization_id: uuid.UUID, record_type: str, record_id: uuid.UUID
) -> list[RecordStatementMatch]:
    rows = (
        await session.execute(
            select(BankTransactionMatch, BankTransaction, LedgerAccount.name)
            .join(BankTransaction, BankTransaction.id == BankTransactionMatch.bank_transaction_id)
            .join(MoneyAccount, MoneyAccount.id == BankTransaction.money_account_id)
            .join(LedgerAccount, LedgerAccount.id == MoneyAccount.ledger_account_id)
            .where(
                BankTransactionMatch.organization_id == organization_id,
                BankTransactionMatch.record_type == record_type,
                BankTransactionMatch.record_id == record_id,
            )
            .order_by(BankTransaction.txn_date.desc())
        )
    ).all()
    return [
        RecordStatementMatch(
            bank_transaction_id=txn.id,
            money_account_id=txn.money_account_id,
            money_account_name=account_name,
            txn_date=txn.txn_date,
            direction=txn.direction,
            amount=txn.amount,
            matched_amount=match.amount,
            description=txn.description,
            reconciled=txn.reconciliation_id is not None,
            reconciliation_id=txn.reconciliation_id,
        )
        for match, txn, account_name in rows
    ]


async def build_responses(
    session: AsyncSession,
    organization_id: uuid.UUID,
    txns: list[BankTransaction],
    *,
    include_suggestions_count: bool = False,
) -> list[BankTransactionResponse]:
    if not txns:
        return []
    txn_ids = [t.id for t in txns]
    account_ids = {t.money_account_id for t in txns}
    rule_ids = {t.rule_id for t in txns if t.rule_id is not None}

    money_rows = (
        await session.execute(
            select(MoneyAccount, LedgerAccount)
            .join(LedgerAccount, LedgerAccount.id == MoneyAccount.ledger_account_id)
            .where(MoneyAccount.id.in_(account_ids))
        )
    ).all()
    acct_by_id = {ma.id: (ma, la) for ma, la in money_rows}

    splits_rows = (
        await session.execute(
            select(BankTransactionSplit)
            .where(BankTransactionSplit.bank_transaction_id.in_(txn_ids))
            .order_by(BankTransactionSplit.bank_transaction_id, BankTransactionSplit.line_no)
        )
    ).scalars().all()
    split_ledger_ids = {s.ledger_account_id for s in splits_rows}
    split_ledgers = (
        {
            la.id: la
            for la in (
                await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(split_ledger_ids)))
            ).scalars().all()
        }
        if split_ledger_ids
        else {}
    )
    splits_by_txn: dict[uuid.UUID, list[BankTransactionSplit]] = {tid: [] for tid in txn_ids}
    for s in splits_rows:
        splits_by_txn[s.bank_transaction_id].append(s)

    match_rows = (
        await session.execute(
            select(BankTransactionMatch)
            .where(BankTransactionMatch.bank_transaction_id.in_(txn_ids))
            .order_by(BankTransactionMatch.created_at)
        )
    ).scalars().all()
    matches_by_txn: dict[uuid.UUID, list[BankTransactionMatch]] = {tid: [] for tid in txn_ids}
    expense_match_ids: set[uuid.UUID] = set()
    for m in match_rows:
        matches_by_txn[m.bank_transaction_id].append(m)
        if m.record_type == "expense":
            expense_match_ids.add(m.record_id)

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

    rules_by_id: dict[uuid.UUID, BankRule] = {}
    if rule_ids:
        for rule in (
            await session.execute(select(BankRule).where(BankRule.id.in_(rule_ids)))
        ).scalars().all():
            rules_by_id[rule.id] = rule

    entries_by_txn = await ledger_postings.standing_entries(session, organization_id, SOURCE_TYPE, txn_ids)
    suggestions_counts: dict[uuid.UUID, int] = {}
    if include_suggestions_count and any(t.status == "unreviewed" for t in txns):
        from services import bank_matching

        suggestions_counts = await bank_matching.count_suggestions_map(session, organization_id, txns)

    responses: list[BankTransactionResponse] = []
    for t in txns:
        pair = acct_by_id.get(t.money_account_id)
        money_acct_name = pair[1].name if pair else None
        ledger_acct_id = pair[1].id if pair else None
        rule_obj = rules_by_id.get(t.rule_id) if t.rule_id else None
        responses.append(
            BankTransactionResponse(
                id=t.id,
                money_account_id=t.money_account_id,
                money_account_name=money_acct_name,
                ledger_account_id=ledger_acct_id,
                txn_date=t.txn_date,
                value_date=t.value_date,
                direction=t.direction,
                amount=t.amount,
                description=t.description,
                reference=t.reference,
                balance_after=t.balance_after,
                import_id=t.import_id,
                status=t.status,
                exclude_reason=t.exclude_reason,
                rule_id=t.rule_id,
                rule=(
                    BankRuleRef(id=rule_obj.id, name=rule_obj.name, ledger_account_id=rule_obj.ledger_account_id)
                    if rule_obj
                    else None
                ),
                reconciliation_id=t.reconciliation_id,
                reconciled=t.reconciliation_id is not None,
                version=t.version,
                created_at=t.created_at,
                splits=[
                    BankTransactionSplitResponse(
                        id=s.id,
                        line_no=s.line_no,
                        ledger_account_id=s.ledger_account_id,
                        ledger_account_code=split_ledgers[s.ledger_account_id].code if s.ledger_account_id in split_ledgers else None,
                        ledger_account_name=split_ledgers[s.ledger_account_id].name if s.ledger_account_id in split_ledgers else None,
                        amount=s.amount,
                        memo=s.memo,
                        party_type=s.party_type,
                        party_id=s.party_id,
                        work_unit_id=s.work_unit_id,
                        org_unit_id=s.org_unit_id,
                        gstin=s.gstin,
                    )
                    for s in splits_by_txn[t.id]
                ],
                matches=[
                    BankTransactionMatchResponse(
                        id=m.id,
                        record_type=m.record_type,
                        record_id=m.record_id,
                        amount=m.amount,
                        waiting_for_approval=(m.record_type == "expense" and m.record_id in waiting_expense_ids),
                        created_by=m.created_by,
                        created_at=m.created_at,
                    )
                    for m in matches_by_txn[t.id]
                ],
                suggestions_count=suggestions_counts.get(t.id, 0),
                ledger_entries=[LedgerEntryRef.model_validate(e) for e in entries_by_txn.get(t.id, [])],
            )
        )
    return responses


async def read_transaction(
    session: AsyncSession, organization_id: uuid.UUID, txn_id: uuid.UUID
) -> BankTransactionResponse:
    txn = await get_transaction(session, organization_id, txn_id)
    return (await build_responses(session, organization_id, [txn], include_suggestions_count=True))[0]


async def list_transactions(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    account_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    direction: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    search: Optional[str] = None,
    min_amount: Optional[Decimal] = None,
    max_amount: Optional[Decimal] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> tuple[list[BankTransactionResponse], PageMeta]:
    if from_date and to_date and to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    if min_amount is not None and max_amount is not None and max_amount < min_amount:
        raise ValidationFailedError("max_amount", "must be greater than or equal to 'min_amount'")

    query = select(BankTransaction).where(BankTransaction.organization_id == organization_id)
    if account_id is not None:
        query = query.where(BankTransaction.money_account_id == account_id)
    if status:
        query = query.where(BankTransaction.status == status)
    if direction:
        query = query.where(BankTransaction.direction == direction)
    if from_date is not None:
        query = query.where(BankTransaction.txn_date >= from_date)
    if to_date is not None:
        query = query.where(BankTransaction.txn_date <= to_date)
    if min_amount is not None:
        query = query.where(BankTransaction.amount >= min_amount)
    if max_amount is not None:
        query = query.where(BankTransaction.amount <= max_amount)
    term = list_search.search_term(search)
    if term:
        query = query.where(list_search.contains(term, BankTransaction.description, BankTransaction.reference))

    rows, meta = await paginate(
        session,
        query,
        BankTransaction,
        limit,
        cursor,
        order_by=BankTransaction.txn_date,
        descending=True,
        page=page,
    )
    return await build_responses(session, organization_id, rows), meta


async def _validate_splits(
    session: AsyncSession, organization_id: uuid.UUID, txn: BankTransaction, body: BankTransactionCategorize
) -> list[LedgerAccount]:
    total = sum((to_decimal(s.amount) for s in body.splits), ZERO)
    if total != to_decimal(txn.amount):
        raise ValidationFailedError(
            "splits",
            f"split amounts ({total:.2f}) must equal the line amount ({to_decimal(txn.amount):.2f})",
        )

    ledger_ids = {s.ledger_account_id for s in body.splits}
    found = {
        la.id: la
        for la in (
            await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ledger_ids)))
        ).scalars().all()
    }
    resolved: list[LedgerAccount] = []
    for index, split in enumerate(body.splits):
        acct = found.get(split.ledger_account_id)
        if acct is None or acct.organization_id != organization_id:
            raise ValidationFailedError(f"splits[{index}].ledger_account_id", "no such account in this organization")
        if not acct.is_active:
            raise ValidationFailedError(f"splits[{index}].ledger_account_id", "this account is switched off")
        if acct.sub_type in chart.MONEY_SUB_TYPES and acct.account_type in ("asset", "liability"):
            raise ValidationFailedError(
                f"splits[{index}].ledger_account_id",
                "use a transfer for another bank, cash, card or gateway account",
            )
        if acct.system_key in _DISALLOWED_SYSTEM_KEYS:
            raise ValidationFailedError(
                f"splits[{index}].ledger_account_id",
                "match receivables or payables to a payment or invoice record instead",
            )
        resolved.append(acct)
    return resolved


async def apply_categorization(
    session: AsyncSession,
    txn: BankTransaction,
    body: BankTransactionCategorize,
    *,
    user_id: uuid.UUID,
) -> None:
    """Validate splits, replace stored splits, and post via `sync_source` (does not commit)."""
    ensure_not_matched(txn)
    await _validate_splits(session, txn.organization_id, txn, body)
    money_acct = await session.get(MoneyAccount, txn.money_account_id)
    if money_acct is None:
        raise BankTransactionNotFoundError()

    await session.execute(delete(BankTransactionSplit).where(BankTransactionSplit.bank_transaction_id == txn.id))
    await session.flush()

    lines: list[LineSpec] = []
    txn_amount = to_decimal(txn.amount)
    if txn.direction == "in":
        lines.append(LineSpec(money_acct.ledger_account_id, debit=txn_amount, memo=txn.description))
    else:
        lines.append(LineSpec(money_acct.ledger_account_id, credit=txn_amount, memo=txn.description))

    for line_no, split in enumerate(body.splits, start=1):
        split_amount = to_decimal(split.amount)
        dims = {
            name: getattr(split, name)
            for name in _SPLIT_DIMENSIONS
            if getattr(split, name) is not None
        }
        session.add(
            BankTransactionSplit(
                id=uuid.uuid4(),
                bank_transaction_id=txn.id,
                line_no=line_no,
                ledger_account_id=split.ledger_account_id,
                amount=split_amount,
                memo=split.memo,
                party_type=split.party_type,
                party_id=split.party_id,
                work_unit_id=split.work_unit_id,
                org_unit_id=split.org_unit_id,
                gstin=split.gstin,
            )
        )
        line_memo = split.memo or txn.description
        if txn.direction == "in":
            lines.append(LineSpec(split.ledger_account_id, credit=split_amount, memo=line_memo, dimensions=dims))
        else:
            lines.append(LineSpec(split.ledger_account_id, debit=split_amount, memo=line_memo, dimensions=dims))

    await sync_source(
        session,
        _source(txn.organization_id, txn.id),
        {"categorized": Desired(txn.txn_date, lines, txn.description[:500])},
        created_by=user_id,
    )
    txn.status = "categorized"
    txn.exclude_reason = None
    txn.version += 1


async def categorize_transaction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    body: BankTransactionCategorize,
) -> BankTransactionResponse:
    txn = await get_transaction(session, organization_id, txn_id)
    check_version(if_match, txn.version)
    ensure_not_reconciled(txn)
    await apply_categorization(session, txn, body, user_id=user_id)
    await session.commit()
    return await read_transaction(session, organization_id, txn.id)


async def exclude_transaction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
    reason: str,
) -> BankTransactionResponse:
    txn = await get_transaction(session, organization_id, txn_id)
    check_version(if_match, txn.version)
    ensure_not_reconciled(txn)
    ensure_not_matched(txn)
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValidationFailedError("reason", "reason is required")

    await session.execute(delete(BankTransactionSplit).where(BankTransactionSplit.bank_transaction_id == txn.id))
    await sync_source(session, _source(organization_id, txn.id), {}, created_by=user_id)

    txn.status = "excluded"
    txn.exclude_reason = clean_reason[:500]
    txn.version += 1
    await session.commit()
    return await read_transaction(session, organization_id, txn.id)


async def release_line_matches(
    session: AsyncSession, organization_id: uuid.UUID, txn: BankTransaction, *, user_id: Optional[uuid.UUID] = None
) -> None:
    """Delete matches on a line; if it created a transfer with no other match, delete & reverse it."""
    match_rows = (
        await session.execute(
            select(BankTransactionMatch).where(BankTransactionMatch.bank_transaction_id == txn.id)
        )
    ).scalars().all()
    transfer_ids = [m.record_id for m in match_rows if m.record_type == "transfer"]
    await session.execute(delete(BankTransactionMatch).where(BankTransactionMatch.bank_transaction_id == txn.id))
    await session.flush()

    for tid in transfer_ids:
        transfer = await session.get(MoneyTransfer, tid)
        if transfer is None or transfer.organization_id != organization_id:
            continue
        if transfer.source_bank_transaction_id != txn.id:
            continue
        other_match = await session.scalar(
            select(BankTransactionMatch.id).where(
                BankTransactionMatch.organization_id == organization_id,
                BankTransactionMatch.record_type == "transfer",
                BankTransactionMatch.record_id == tid,
                BankTransactionMatch.bank_transaction_id != txn.id,
            ).limit(1)
        )
        if other_match is None:
            await sync_source(
                session, Source(organization_id, ledger_postings.SERVICE, "money_transfer", tid), {}, created_by=user_id
            )
            await session.delete(transfer)


async def reset_transaction(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    txn_id: uuid.UUID,
    if_match: Optional[str],
) -> BankTransactionResponse:
    txn = await get_transaction(session, organization_id, txn_id)
    check_version(if_match, txn.version)
    ensure_not_reconciled(txn)

    await session.execute(delete(BankTransactionSplit).where(BankTransactionSplit.bank_transaction_id == txn.id))
    await release_line_matches(session, organization_id, txn, user_id=user_id)
    await sync_source(session, _source(organization_id, txn.id), {}, created_by=user_id)

    txn.status = "unreviewed"
    txn.exclude_reason = None
    txn.rule_id = None
    txn.version += 1
    await session.commit()
    return await read_transaction(session, organization_id, txn.id)
