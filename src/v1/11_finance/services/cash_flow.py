"""
Cash flow statement, indirect method (Money plan phase 8, step 8.10).

Cash is every bank, cash and payment-gateway asset account. Because the books balance, the change in
cash equals the profit plus what every other balance sheet account moved, so each of those goes under
operating, investing or financing by its kind. Depreciation is added back and the result of selling
assets is moved into investing. The opening-balance entry counts as cash already there, not as a flow.
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.fiscal import fiscal_year_start_on
from finance.money import ZERO, round_money
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from schemas.reports import CashFlow, CompareMode, StatementRow, StatementSection
from services import chart_of_accounts as chart
from services import org_fiscal, settings_service
from services.financial_statements import _change, _compare_window
from services.ledger_service import OPENING
from services.books_lock import india_today
from services.posting import IN_BOOKS

CASH_SUB_TYPES = ("bank", "cash", "gateway")
NET_PROFIT, DEPRECIATION, DISPOSAL = "Net profit", "Add back depreciation", "Remove gain or loss on sale of assets"
SECTIONS = (("operating", "Operating activities"), ("investing", "Investing activities"), ("financing", "Financing activities"))


def _is_cash(account: LedgerAccount) -> bool:
    return account.account_type == "asset" and account.sub_type in CASH_SUB_TYPES


async def _opening_entry(session: AsyncSession, org_id: uuid.UUID, from_date: date, to_date: date, currency: str):
    """Account → debit less credit of opening-balance entries dated inside the range."""
    rows = await session.execute(
        select(JournalLine.account_id, func.sum(JournalLine.debit - JournalLine.credit))
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(
            JournalEntry.organization_id == org_id, JournalEntry.status.in_(IN_BOOKS),
            JournalEntry.source_type == OPENING, func.upper(JournalLine.currency) == currency,
            JournalEntry.entry_date >= from_date, JournalEntry.entry_date <= to_date,
        ).group_by(JournalLine.account_id)
    )
    return {account: Decimal(str(net)) for account, net in rows}


async def _flows(session: AsyncSession, org_id: uuid.UUID, accounts, from_date: date, to_date: date, currency: str):
    """(section → {row key: (account or None, name, amount)}, cash at the start, cash at the end)."""
    moved = await chart.account_totals(session, org_id, as_of=to_date, from_date=from_date, currency=currency)
    before = await chart.account_totals(session, org_id, as_of=from_date - timedelta(days=1), currency=currency)
    opening = await _opening_entry(session, org_id, from_date, to_date, currency)
    flows = {key: {} for key, _label in SECTIONS}

    def add(section: str, key, account: Optional[LedgerAccount], name: str, amount: Decimal) -> None:
        held = flows[section].get(key)
        flows[section][key] = (account, name, (held[2] if held else ZERO) + amount)

    start_cash, profit = ZERO, ZERO
    for account in accounts:
        debit, credit = moved.get(account.id, (ZERO, ZERO))
        net = credit - debit + opening.get(account.id, ZERO)  # what the account's movement did for cash
        if _is_cash(account):
            old_debit, old_credit = before.get(account.id, (ZERO, ZERO))
            start_cash += old_debit - old_credit + opening.get(account.id, ZERO)
            continue
        if account.account_type not in ("asset", "liability", "equity"):
            profit += net
            if account.system_key == "depreciation":
                add("operating", DEPRECIATION, None, DEPRECIATION, -net)
                add("investing", "fixed_assets", None, "Fixed assets bought and sold", net)
            elif account.system_key in ("gain_on_disposal", "loss_on_disposal"):
                add("operating", DISPOSAL, None, DISPOSAL, -net)
                add("investing", "fixed_assets", None, "Fixed assets bought and sold", net)
        elif account.sub_type in ("fixed_asset", "contra_asset"):
            add("investing", "fixed_assets", None, "Fixed assets bought and sold", net)
        elif account.sub_type == "investment":
            add("investing", account.id, account, account.name, net)
        elif account.account_type == "equity" or account.sub_type == "loan":
            add("financing", account.id, account, account.name, net)
        else:
            add("operating", account.id, account, account.name, net)
    add("operating", NET_PROFIT, None, NET_PROFIT, profit)
    cash_moved = sum((row[2] for rows in flows.values() for row in rows.values()), ZERO)
    return flows, round_money(start_cash, currency), round_money(start_cash + cash_moved, currency)


def _section(key: str, label: str, now: dict, then: Optional[dict], currency: str) -> StatementSection:
    rows = []
    keys = list(now) + [k for k in (then or {}) if k not in now]
    # Profit and its adjustments first, then accounts by code.
    order = {NET_PROFIT: "0", DEPRECIATION: "1", DISPOSAL: "2"}
    keys.sort(key=lambda k: order.get(k) or "3" + (getattr((now.get(k) or then[k])[0], "code", "") or ""))
    for row_key in keys:
        account, name, amount = now.get(row_key) or (*then[row_key][:2], ZERO)
        amount = round_money(amount, currency)
        previous = round_money(then[row_key][2] if row_key in then else ZERO, currency) if then is not None else None
        if amount == ZERO and not previous and row_key != NET_PROFIT:
            continue
        diff, pct = _change(amount, previous, currency)
        rows.append(StatementRow(
            account_id=account.id if account else None, code=account.code if account else None, name=name,
            account_type=account.account_type if account else key, sub_type=account.sub_type if account else None,
            is_computed=account is None, amount=amount, compare_amount=previous, change=diff, change_percent=pct,
        ))
    total = sum((row.amount for row in rows), ZERO)
    compare_total = sum((row.compare_amount for row in rows), ZERO) if then is not None else None
    return StatementSection(
        key=key, label=label, rows=rows, total=round_money(total, currency),
        compare_total=compare_total, change=_change(total, compare_total, currency)[0],
    )


async def cash_flow(
    session: AsyncSession, org_id: uuid.UUID, from_date: Optional[date] = None, to_date: Optional[date] = None,
    *, compare: CompareMode = "none",
) -> CashFlow:
    to_date = to_date or india_today()
    if from_date is None:
        from_date = fiscal_year_start_on(to_date, await org_fiscal.fiscal_year_start(org_id))
    if to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    currency = (await settings_service.default_currency(session, org_id)).upper()
    accounts = await chart.list_accounts(session, org_id)
    flows, opening, closing = await _flows(session, org_id, accounts, from_date, to_date, currency)
    cmp_from, cmp_to = _compare_window(from_date, to_date, compare)
    then = None
    if cmp_from is not None:
        then = await _flows(session, org_id, accounts, cmp_from, cmp_to, currency)
    sections = {
        key: _section(key, label, flows[key], then[0][key] if then else None, currency) for key, label in SECTIONS
    }
    return CashFlow(
        currency=currency, from_date=from_date, to_date=to_date, compare=compare, compare_from=cmp_from,
        compare_to=cmp_to, **sections, opening_cash=opening, closing_cash=closing, net_change=closing - opening,
        compare_opening_cash=then[1] if then else None, compare_closing_cash=then[2] if then else None,
        compare_net_change=then[2] - then[1] if then else None,
    )
