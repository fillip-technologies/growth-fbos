"""
Money accounts: details and balances for the company's bank, cash, card and payment gateway accounts.

Each money account extends a `ledger_accounts` row (`sub_type` in `bank | cash | card | gateway`).
Phase-1 ledger accounts created before banking existed automatically get their `money_accounts`
row on first read via `insert_ignore` with a deterministic uuid5 id.
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from exceptions import (
    LedgerAccountCodeTakenError,
    MoneyAccountInUseError,
    MoneyAccountNotFoundError,
    SystemAccountChangeError,
    ValidationFailedError,
)
from finance.money import ZERO
from models.banking import BankImport, BankTransaction, MoneyAccount, Reconciliation
from models.finance import FinanceSettings
from models.ledger import LedgerAccount
from schemas.banking import MoneyAccountCreate, MoneyAccountResponse, MoneyAccountUpdate
from services import chart_of_accounts as chart
from services.versioning import check_version

_MONEY_ACCOUNT_NAMESPACE = uuid.UUID("3d8e5f21-6c4a-4b92-8e17-11f1a2b3c0b2")

KIND_PARENT_KEY = {
    "bank": "bank",
    "cash": "cash",
    "card": "credit_cards",
    "gateway": "gateway",
}

KIND_ACCOUNT_TYPE = {
    "bank": "asset",
    "cash": "asset",
    "card": "liability",
    "gateway": "asset",
}


def _default_money_account_id(organization_id: uuid.UUID, ledger_account_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(_MONEY_ACCOUNT_NAMESPACE, f"{organization_id}:{ledger_account_id}")


async def ensure_money_accounts(session: AsyncSession, organization_id: uuid.UUID) -> None:
    """Seed missing template accounts and make sure every money ledger account has a MoneyAccount row."""
    await chart.ensure_chart(session, organization_id)
    ledgers = (
        await session.execute(
            select(LedgerAccount).where(
                LedgerAccount.organization_id == organization_id,
                LedgerAccount.sub_type.in_(chart.MONEY_SUB_TYPES),
                LedgerAccount.account_type.in_(("asset", "liability")),
            )
        )
    ).scalars().all()
    if not ledgers:
        return
    rows = [
        {
            "id": _default_money_account_id(organization_id, ledger.id),
            "organization_id": organization_id,
            "ledger_account_id": ledger.id,
            "kind": ledger.sub_type,
            "version": 1,
        }
        for ledger in ledgers
    ]
    await session.execute(insert_ignore(MoneyAccount), rows)


async def _next_free_code(session: AsyncSession, organization_id: uuid.UUID, parent_code: str) -> str:
    existing = set(
        (
            await session.execute(
                select(LedgerAccount.code).where(LedgerAccount.organization_id == organization_id)
            )
        ).scalars().all()
    )
    if parent_code.isdigit():
        base = int(parent_code)
        for offset in range(1, 10):
            candidate = str(base + offset)
            if candidate not in existing:
                return candidate
    suffix = 1
    while True:
        candidate = f"{parent_code}.{suffix:02d}"
        if candidate not in existing:
            return candidate
        suffix += 1


async def _last_statement_info(
    session: AsyncSession, organization_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[Optional[date], Optional[Decimal]]]:
    """Latest statement date and balance per account (one LIMIT 1 query per account)."""
    if not account_ids:
        return {}
    result: dict[uuid.UUID, tuple[Optional[date], Optional[Decimal]]] = {}
    for acct_id in account_ids:
        row = (
            await session.execute(
                select(BankTransaction.txn_date, BankTransaction.balance_after)
                .outerjoin(BankImport, BankImport.id == BankTransaction.import_id)
                .where(
                    BankTransaction.organization_id == organization_id,
                    BankTransaction.money_account_id == acct_id,
                )
                .order_by(
                    BankTransaction.txn_date.desc(),
                    func.coalesce(BankImport.imported_at, BankTransaction.created_at).desc(),
                    func.coalesce(BankTransaction.statement_seq, 0).desc(),
                    BankTransaction.created_at.desc(),
                )
                .limit(1)
            )
        ).first()
        if row is not None:
            txn_date, balance_after = row
            result[acct_id] = (txn_date, Decimal(str(balance_after)) if balance_after is not None else None)

        if acct_id not in result or result[acct_id][1] is None:
            imp_row = (
                await session.execute(
                    select(BankImport.last_date, BankImport.closing_balance)
                    .where(
                        BankImport.organization_id == organization_id,
                        BankImport.money_account_id == acct_id,
                        BankImport.status == "imported",
                    )
                    .order_by(BankImport.last_date.desc(), BankImport.imported_at.desc())
                    .limit(1)
                )
            ).first()
            if imp_row is not None:
                last_date, closing_balance = imp_row
                prev_date, prev_bal = result.get(acct_id, (None, None))
                if prev_date is None and last_date is not None:
                    result[acct_id] = (
                        last_date,
                        Decimal(str(closing_balance)) if closing_balance is not None else None,
                    )
                elif prev_bal is None and closing_balance is not None:
                    result[acct_id] = (prev_date or last_date, Decimal(str(closing_balance)))
    return result


async def _unreviewed_counts(
    session: AsyncSession, organization_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    if not account_ids:
        return {}
    rows = (
        await session.execute(
            select(BankTransaction.money_account_id, func.count(BankTransaction.id))
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.money_account_id.in_(account_ids),
                BankTransaction.status == "unreviewed",
            )
            .group_by(BankTransaction.money_account_id)
        )
    ).all()
    return {acct_id: int(count) for acct_id, count in rows}


async def _last_reconciled_info(
    session: AsyncSession, organization_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[Optional[date], Optional[Decimal]]]:
    if not account_ids:
        return {}
    rows = (
        await session.execute(
            select(
                Reconciliation.money_account_id,
                Reconciliation.statement_date,
                Reconciliation.statement_balance,
            )
            .where(
                Reconciliation.organization_id == organization_id,
                Reconciliation.money_account_id.in_(account_ids),
                Reconciliation.status == "finished",
            )
            .order_by(Reconciliation.statement_date.desc(), Reconciliation.finished_at.desc())
        )
    ).all()
    result: dict[uuid.UUID, tuple[Optional[date], Optional[Decimal]]] = {}
    for acct_id, statement_date, statement_balance in rows:
        if acct_id not in result:
            result[acct_id] = (statement_date, Decimal(str(statement_balance)))
    return result


def _to_response(
    account: MoneyAccount,
    ledger: LedgerAccount,
    totals: dict[uuid.UUID, tuple[Decimal, Decimal]],
    stmt_info: dict[uuid.UUID, tuple[Optional[date], Optional[Decimal]]],
    unreviewed: dict[uuid.UUID, int],
    recon_info: dict[uuid.UUID, tuple[Optional[date], Optional[Decimal]]],
) -> MoneyAccountResponse:
    debit, credit = totals.get(ledger.id, (ZERO, ZERO))
    books_balance = chart.signed_balance(ledger.account_type, debit, credit)
    last_stmt_date, last_stmt_bal = stmt_info.get(account.id, (None, None))
    last_recon_date, last_recon_bal = recon_info.get(account.id, (None, None))
    return MoneyAccountResponse(
        id=account.id,
        ledger_account_id=ledger.id,
        code=ledger.code,
        name=ledger.name,
        kind=account.kind,
        is_system=ledger.is_system,
        is_active=ledger.is_active,
        bank_name=account.bank_name,
        account_number_last4=account.account_number_last4,
        ifsc=account.ifsc,
        holder_name=account.holder_name,
        statement_mapping=account.statement_mapping,
        opened_on=account.opened_on,
        notes=account.notes,
        version=account.version,
        books_balance=books_balance,
        last_statement_date=last_stmt_date,
        last_statement_balance=last_stmt_bal,
        unreviewed_count=unreviewed.get(account.id, 0),
        last_reconciled_date=last_recon_date,
        last_reconciled_balance=last_recon_bal,
    )


async def get_money_account_pair(
    session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID
) -> tuple[MoneyAccount, LedgerAccount]:
    account = await session.get(MoneyAccount, account_id)
    if account is None or account.organization_id != organization_id:
        raise MoneyAccountNotFoundError()
    ledger = await session.get(LedgerAccount, account.ledger_account_id)
    if ledger is None or ledger.organization_id != organization_id:
        raise MoneyAccountNotFoundError()
    return account, ledger


async def list_accounts(session: AsyncSession, organization_id: uuid.UUID) -> list[MoneyAccountResponse]:
    await ensure_money_accounts(session, organization_id)
    await session.commit()
    rows = (
        await session.execute(
            select(MoneyAccount, LedgerAccount)
            .join(LedgerAccount, LedgerAccount.id == MoneyAccount.ledger_account_id)
            .where(MoneyAccount.organization_id == organization_id)
            .order_by(LedgerAccount.code)
        )
    ).all()
    if not rows:
        return []
    account_ids = [acct.id for acct, _ in rows]
    totals = await chart.account_totals(session, organization_id)
    stmt_info = await _last_statement_info(session, organization_id, account_ids)
    unreviewed = await _unreviewed_counts(session, organization_id, account_ids)
    recon_info = await _last_reconciled_info(session, organization_id, account_ids)
    return [_to_response(acct, ledger, totals, stmt_info, unreviewed, recon_info) for acct, ledger in rows]


async def read_account(session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID) -> MoneyAccountResponse:
    account, ledger = await get_money_account_pair(session, organization_id, account_id)
    totals = await chart.account_totals(session, organization_id)
    stmt_info = await _last_statement_info(session, organization_id, [account.id])
    unreviewed = await _unreviewed_counts(session, organization_id, [account.id])
    recon_info = await _last_reconciled_info(session, organization_id, [account.id])
    return _to_response(account, ledger, totals, stmt_info, unreviewed, recon_info)


async def create_account(
    session: AsyncSession, organization_id: uuid.UUID, body: MoneyAccountCreate
) -> MoneyAccountResponse:
    await ensure_money_accounts(session, organization_id)
    parent = await chart.system_account(session, organization_id, KIND_PARENT_KEY[body.kind])
    code = body.code.strip() if body.code else await _next_free_code(session, organization_id, parent.code)
    taken = await session.scalar(
        select(LedgerAccount.id).where(LedgerAccount.organization_id == organization_id, LedgerAccount.code == code)
    )
    if taken is not None:
        raise LedgerAccountCodeTakenError(code)

    ledger = LedgerAccount(
        id=uuid.uuid4(),
        organization_id=organization_id,
        code=code,
        name=body.name.strip(),
        description=body.notes,
        account_type=KIND_ACCOUNT_TYPE[body.kind],
        sub_type=body.kind,
        parent_id=parent.id,
        is_system=False,
        is_active=True,
    )
    account = MoneyAccount(
        id=uuid.uuid4(),
        organization_id=organization_id,
        ledger_account_id=ledger.id,
        kind=body.kind,
        bank_name=body.bank_name.strip() if body.bank_name else None,
        account_number_last4=body.account_number_last4,
        ifsc=body.ifsc.strip().upper() if body.ifsc else None,
        holder_name=body.holder_name.strip() if body.holder_name else None,
        opened_on=body.opened_on,
        notes=body.notes,
        version=1,
    )
    session.add(ledger)
    await session.flush()
    session.add(account)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise LedgerAccountCodeTakenError(code) from exc
    await session.refresh(account)
    return await read_account(session, organization_id, account.id)


async def update_account(
    session: AsyncSession,
    organization_id: uuid.UUID,
    account_id: uuid.UUID,
    if_match: Optional[str],
    body: MoneyAccountUpdate,
) -> MoneyAccountResponse:
    account, ledger = await get_money_account_pair(session, organization_id, account_id)
    check_version(if_match, account.version)
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is None:
        raise ValidationFailedError("name", "cannot be empty")
    if "is_active" in changes and changes["is_active"] is None:
        raise ValidationFailedError("is_active", "cannot be empty")

    if changes.get("is_active") is False and ledger.is_active:
        if ledger.is_system:
            raise SystemAccountChangeError("is_active")
        default_id = await session.scalar(
            select(FinanceSettings.default_money_account_id).where(FinanceSettings.organization_id == organization_id)
        )
        if default_id is not None and ledger.id == default_id:
            raise MoneyAccountInUseError("This is the default account for payments; choose another default first")
        totals = await chart.account_totals(session, organization_id)
        debit, credit = totals.get(ledger.id, (ZERO, ZERO))
        if chart.signed_balance(ledger.account_type, debit, credit) != ZERO:
            raise MoneyAccountInUseError("This account still has a balance and cannot be switched off")
        unreviewed = await session.scalar(
            select(func.count(BankTransaction.id)).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.money_account_id == account.id,
                BankTransaction.status == "unreviewed",
            )
        )
        if unreviewed and unreviewed > 0:
            raise MoneyAccountInUseError("This account has unreviewed statement lines and cannot be switched off")

    if "name" in changes:
        ledger.name = changes["name"].strip()
    if "is_active" in changes:
        ledger.is_active = changes["is_active"]
    for field in ("bank_name", "account_number_last4", "holder_name", "opened_on", "notes"):
        if field in changes:
            val = changes[field]
            if isinstance(val, str) and field in ("bank_name", "holder_name"):
                val = val.strip() or None
            setattr(account, field, val)
    if "ifsc" in changes:
        account.ifsc = changes["ifsc"]

    account.version += 1
    await session.commit()
    return await read_account(session, organization_id, account.id)
