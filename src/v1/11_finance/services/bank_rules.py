"""
Banking rules: suggest or automatically categorize unreviewed statement lines (Money plan 3.7).

Rules are ordered by ascending `priority`. No built-in rules are seeded; users create their own.
A rule pointing to a switched-off account (or hitting a closed month on auto-apply) is skipped
and reported rather than failing the import or batch apply.
"""
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import BankRuleNotFoundError, FinanceServiceError, ValidationFailedError
from finance.money import to_decimal
from models.banking import BankRule, BankTransaction, MoneyAccount
from models.ledger import LedgerAccount
from schemas.banking import (
    BankRuleApplyResponse,
    BankRuleCreate,
    BankRuleResponse,
    BankRuleSkipped,
    BankRuleUpdate,
    BankTransactionCategorize,
    BankTransactionSplitInput,
)
from services import bank_transactions
from services import chart_of_accounts as chart

_DISALLOWED_SYSTEM_KEYS = frozenset({"receivables", "payables"})


async def get_rule(session: AsyncSession, organization_id: uuid.UUID, rule_id: uuid.UUID) -> BankRule:
    rule = await session.get(BankRule, rule_id)
    if rule is None or rule.organization_id != organization_id:
        raise BankRuleNotFoundError()
    return rule


async def _validate_rule_target(
    session: AsyncSession,
    organization_id: uuid.UUID,
    ledger_account_id: uuid.UUID,
    money_account_id: Optional[uuid.UUID],
    amount_min: Optional[Decimal],
    amount_max: Optional[Decimal],
    text_contains: str,
) -> None:
    if not text_contains or not text_contains.strip():
        raise ValidationFailedError("text_contains", "text is required")
    if amount_min is not None and amount_max is not None and amount_max < amount_min:
        raise ValidationFailedError("amount_max", "must be greater than or equal to amount_min")
    if money_account_id is not None:
        acct = await session.get(MoneyAccount, money_account_id)
        if acct is None or acct.organization_id != organization_id:
            raise ValidationFailedError("money_account_id", "no such money account in this organization")
    ledger = await session.get(LedgerAccount, ledger_account_id)
    if ledger is None or ledger.organization_id != organization_id:
        raise ValidationFailedError("ledger_account_id", "no such account in this organization")
    if not ledger.is_active:
        raise ValidationFailedError("ledger_account_id", "this account is switched off")
    if ledger.sub_type in chart.MONEY_SUB_TYPES and ledger.account_type in ("asset", "liability"):
        raise ValidationFailedError("ledger_account_id", "use a transfer for another bank, cash, card or gateway account")
    if ledger.system_key in _DISALLOWED_SYSTEM_KEYS:
        raise ValidationFailedError("ledger_account_id", "rules cannot post directly to receivables or payables")


async def _build_responses(session: AsyncSession, rules: list[BankRule]) -> list[BankRuleResponse]:
    if not rules:
        return []
    ledger_ids = {r.ledger_account_id for r in rules}
    ledgers = {
        la.id: la
        for la in (
            await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ledger_ids)))
        ).scalars().all()
    }
    return [
        BankRuleResponse(
            id=r.id,
            name=r.name,
            money_account_id=r.money_account_id,
            direction=r.direction,
            text_contains=r.text_contains,
            amount_min=r.amount_min,
            amount_max=r.amount_max,
            priority=r.priority,
            ledger_account_id=r.ledger_account_id,
            ledger_account_code=ledgers[r.ledger_account_id].code if r.ledger_account_id in ledgers else None,
            ledger_account_name=ledgers[r.ledger_account_id].name if r.ledger_account_id in ledgers else None,
            party_type=r.party_type,
            party_id=r.party_id,
            memo=r.memo,
            apply_automatically=r.apply_automatically,
            is_active=r.is_active,
            times_used=r.times_used,
            created_at=r.created_at,
        )
        for r in rules
    ]


async def list_rules(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    account_id: Optional[uuid.UUID] = None,
    active_only: bool = False,
) -> list[BankRuleResponse]:
    query = select(BankRule).where(BankRule.organization_id == organization_id)
    if account_id is not None:
        query = query.where(BankRule.money_account_id == account_id)
    if active_only:
        query = query.where(BankRule.is_active.is_(True))
    rules = list((await session.execute(query.order_by(BankRule.priority, BankRule.created_at))).scalars().all())
    return await _build_responses(session, rules)


async def read_rule(session: AsyncSession, organization_id: uuid.UUID, rule_id: uuid.UUID) -> BankRuleResponse:
    return (await _build_responses(session, [await get_rule(session, organization_id, rule_id)]))[0]


async def create_rule(
    session: AsyncSession, organization_id: uuid.UUID, body: BankRuleCreate
) -> BankRuleResponse:
    await _validate_rule_target(
        session,
        organization_id,
        body.ledger_account_id,
        body.money_account_id,
        body.amount_min,
        body.amount_max,
        body.text_contains,
    )
    rule = BankRule(
        id=uuid.uuid4(),
        organization_id=organization_id,
        name=body.name.strip(),
        money_account_id=body.money_account_id,
        direction=body.direction,
        text_contains=body.text_contains.strip(),
        amount_min=body.amount_min,
        amount_max=body.amount_max,
        priority=body.priority,
        ledger_account_id=body.ledger_account_id,
        party_type=body.party_type,
        party_id=body.party_id,
        memo=body.memo.strip() if body.memo else None,
        apply_automatically=body.apply_automatically,
        is_active=body.is_active,
        times_used=0,
    )
    session.add(rule)
    await session.commit()
    return await read_rule(session, organization_id, rule.id)


async def update_rule(
    session: AsyncSession, organization_id: uuid.UUID, rule_id: uuid.UUID, body: BankRuleUpdate
) -> BankRuleResponse:
    rule = await get_rule(session, organization_id, rule_id)
    changes = body.model_dump(exclude_unset=True)
    for field in ("name", "text_contains", "priority", "ledger_account_id", "apply_automatically", "is_active"):
        if field in changes and changes[field] is None:
            raise ValidationFailedError(field, "cannot be empty")
    for field, value in changes.items():
        if field in ("name", "text_contains", "memo") and isinstance(value, str):
            value = value.strip() or (None if field == "memo" else value)
        setattr(rule, field, value)
    await _validate_rule_target(
        session,
        organization_id,
        rule.ledger_account_id,
        rule.money_account_id,
        rule.amount_min,
        rule.amount_max,
        rule.text_contains,
    )
    await session.commit()
    return await read_rule(session, organization_id, rule.id)


async def delete_rule(session: AsyncSession, organization_id: uuid.UUID, rule_id: uuid.UUID) -> None:
    rule = await get_rule(session, organization_id, rule_id)
    await session.execute(
        update(BankTransaction)
        .where(BankTransaction.organization_id == organization_id, BankTransaction.rule_id == rule.id)
        .values(rule_id=None)
    )
    await session.delete(rule)
    await session.commit()


def _rule_matches_txn(rule: BankRule, txn: BankTransaction) -> bool:
    if rule.money_account_id is not None and rule.money_account_id != txn.money_account_id:
        return False
    if rule.direction is not None and rule.direction != txn.direction:
        return False
    needle = rule.text_contains.strip().lower()
    desc_match = needle in (txn.description or "").lower()
    ref_match = needle in (txn.reference or "").lower()
    if not (desc_match or ref_match):
        return False
    amt = to_decimal(txn.amount)
    if rule.amount_min is not None and amt < to_decimal(rule.amount_min):
        return False
    if rule.amount_max is not None and amt > to_decimal(rule.amount_max):
        return False
    return True


async def apply_rules(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    account_id: Optional[uuid.UUID] = None,
    txn_ids: Optional[list[uuid.UUID]] = None,
    user_id: Optional[uuid.UUID] = None,
    commit: bool = True,
) -> BankRuleApplyResponse:
    rules = list(
        (
            await session.execute(
                select(BankRule)
                .where(BankRule.organization_id == organization_id, BankRule.is_active.is_(True))
                .order_by(BankRule.priority, BankRule.created_at)
            )
        ).scalars().all()
    )
    if not rules:
        return BankRuleApplyResponse()

    ledger_ids = {r.ledger_account_id for r in rules}
    ledgers = {
        la.id: la
        for la in (
            await session.execute(select(LedgerAccount).where(LedgerAccount.id.in_(ledger_ids)))
        ).scalars().all()
    }

    txn_query = select(BankTransaction).where(
        BankTransaction.organization_id == organization_id,
        BankTransaction.status == "unreviewed",
        BankTransaction.reconciliation_id.is_(None),
    )
    if account_id is not None:
        txn_query = txn_query.where(BankTransaction.money_account_id == account_id)
    if txn_ids is not None:
        if not txn_ids:
            return BankRuleApplyResponse()
        txn_query = txn_query.where(BankTransaction.id.in_(txn_ids))
    txns = list((await session.execute(txn_query.order_by(BankTransaction.txn_date, BankTransaction.created_at))).scalars().all())

    result = BankRuleApplyResponse()
    reported_inactive: set[uuid.UUID] = set()

    for rule in rules:
        la = ledgers.get(rule.ledger_account_id)
        if la is None or not la.is_active:
            if rule.id not in reported_inactive:
                reported_inactive.add(rule.id)
                result.skipped.append(
                    BankRuleSkipped(
                        rule_id=rule.id,
                        rule_name=rule.name,
                        reason="target account is switched off",
                    )
                )

    for txn in txns:
        for rule in rules:
            if not _rule_matches_txn(rule, txn):
                continue
            la = ledgers.get(rule.ledger_account_id)
            if la is None or not la.is_active:
                continue
            txn.rule_id = rule.id
            result.matched += 1
            if rule.apply_automatically and user_id is not None:
                cat_body = BankTransactionCategorize(
                    splits=[
                        BankTransactionSplitInput(
                            ledger_account_id=rule.ledger_account_id,
                            amount=to_decimal(txn.amount),
                            memo=rule.memo,
                            party_type=rule.party_type,
                            party_id=rule.party_id,
                        )
                    ]
                )
                try:
                    # Savepoint rolls back partial split inserts if posting fails (e.g. closed month).
                    async with session.begin_nested():
                        await bank_transactions.apply_categorization(session, txn, cat_body, user_id=user_id)
                        await session.flush()
                except FinanceServiceError as exc:
                    reason = (
                        exc.detail.get("message", exc.detail.get("code", "auto-categorization failed"))
                        if isinstance(exc.detail, dict)
                        else str(exc.detail)
                    )
                    result.skipped.append(
                        BankRuleSkipped(
                            rule_id=rule.id,
                            rule_name=rule.name,
                            transaction_id=txn.id,
                            reason=reason,
                        )
                    )
                    result.suggested += 1
                else:
                    rule.times_used += 1
                    result.categorized += 1
            else:
                result.suggested += 1
            break

    if commit:
        await session.commit()
    return result
