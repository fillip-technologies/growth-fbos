"""
Financial statements read straight from posted ledger lines: Profit & Loss and Balance Sheet.

Reuses `chart_of_accounts.account_totals` and `chart_of_accounts.signed_balance` (the same
aggregation behind the trial balance). Non-main-currency lines are never added into the books
currency; they are reported separately in `other_currencies`.
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.fiscal import fiscal_year_start_on, safe_date
from finance.money import ZERO, round_money
from models.ledger import LedgerAccount
from schemas.reports import (
    BalanceSheet,
    CompareMode,
    OtherCurrencyRow,
    ProfitAndLoss,
    StatementRow,
    StatementSection,
)
from services import chart_of_accounts as chart
from services import org_fiscal, settings_service
from services.business_summary import previous_period

COST_OF_SALES_SUB_TYPES = frozenset({"cost_of_sales", "cogs", "direct_expense"})


def _is_cost_of_sales(account: LedgerAccount) -> bool:
    return account.account_type == "cost_of_sales" or (account.sub_type or "").lower() in COST_OF_SALES_SUB_TYPES


def _change(current: Decimal, previous: Optional[Decimal], currency: str) -> tuple[Optional[Decimal], Optional[Decimal]]:
    if previous is None:
        return None, None
    diff = round_money(current - previous, currency)
    if previous == ZERO:
        return diff, None
    pct = ((current - previous) / abs(previous) * Decimal("100")).quantize(Decimal("0.01"))
    return diff, pct


def _compare_window(from_date: date, to_date: date, compare: CompareMode) -> tuple[Optional[date], Optional[date]]:
    if compare == "previous_period":
        return previous_period(from_date, to_date)
    if compare == "previous_year":
        return (
            safe_date(from_date.year - 1, from_date.month, from_date.day),
            safe_date(to_date.year - 1, to_date.month, to_date.day),
        )
    return None, None


def _account_amount(account: LedgerAccount, totals: dict[uuid.UUID, tuple[Decimal, Decimal]], currency: str) -> Decimal:
    debit, credit = totals.get(account.id, (ZERO, ZERO))
    return round_money(chart.signed_balance(account.account_type, debit, credit), currency)


def _build_section(
    key: str,
    label: str,
    accounts: list[LedgerAccount],
    totals: dict[uuid.UUID, tuple[Decimal, Decimal]],
    compare_totals: Optional[dict[uuid.UUID, tuple[Decimal, Decimal]]],
    currency: str,
    *,
    extra_rows: Optional[list[StatementRow]] = None,
) -> StatementSection:
    rows: list[StatementRow] = []
    total = ZERO
    compare_total = ZERO if compare_totals is not None else None
    for account in accounts:
        amt = _account_amount(account, totals, currency)
        cmp_amt = _account_amount(account, compare_totals, currency) if compare_totals is not None else None
        if amt == ZERO and (cmp_amt is None or cmp_amt == ZERO):
            continue
        diff, pct = _change(amt, cmp_amt, currency)
        rows.append(StatementRow(
            account_id=account.id,
            code=account.code,
            name=account.name,
            account_type=account.account_type,
            sub_type=account.sub_type,
            is_computed=False,
            amount=amt,
            compare_amount=cmp_amt,
            change=diff,
            change_percent=pct,
        ))
        total += amt
        if compare_total is not None and cmp_amt is not None:
            compare_total += cmp_amt
    for extra in extra_rows or []:
        rows.append(extra)
        total += extra.amount
        if compare_total is not None and extra.compare_amount is not None:
            compare_total += extra.compare_amount
    section_change, _ = _change(total, compare_total, currency)
    return StatementSection(
        key=key,
        label=label,
        rows=rows,
        total=round_money(total, currency),
        compare_total=round_money(compare_total, currency) if compare_total is not None else None,
        change=section_change,
    )


def _income_minus_expense(
    accounts: list[LedgerAccount],
    totals: dict[uuid.UUID, tuple[Decimal, Decimal]],
    currency: str,
) -> Decimal:
    income = ZERO
    expense = ZERO
    for account in accounts:
        amt = _account_amount(account, totals, currency)
        if account.account_type == "income":
            income += amt
        elif account.account_type in ("expense", "cost_of_sales"):
            expense += amt
    return round_money(income - expense, currency)


def _other_rows(raw: list[tuple[str, Decimal, Decimal]]) -> list[OtherCurrencyRow]:
    return [
        OtherCurrencyRow(
            currency=cur,
            debit=round_money(debit, cur),
            credit=round_money(credit, cur),
            net=round_money(credit - debit, cur),
        )
        for cur, debit, credit in raw
        if debit != ZERO or credit != ZERO
    ]


async def profit_and_loss(
    session: AsyncSession,
    organization_id: uuid.UUID,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    *,
    compare: CompareMode = "none",
    work_unit_id: Optional[uuid.UUID] = None,
    org_unit_id: Optional[uuid.UUID] = None,
) -> ProfitAndLoss:
    today = date.today()
    if to_date is None:
        to_date = today
    if from_date is None:
        fys = await org_fiscal.fiscal_year_start(organization_id)
        from_date = fiscal_year_start_on(to_date, fys)
    if to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")

    currency = (await settings_service.default_currency(session, organization_id)).upper()
    accounts = await chart.list_accounts(session, organization_id)

    income_accounts = [a for a in accounts if a.account_type == "income"]
    cos_accounts = [a for a in accounts if _is_cost_of_sales(a)]
    expense_accounts = [a for a in accounts if a.account_type == "expense" and not _is_cost_of_sales(a)]

    totals = await chart.account_totals(
        session, organization_id, as_of=to_date, from_date=from_date,
        currency=currency, work_unit_id=work_unit_id, org_unit_id=org_unit_id,
    )
    cmp_from, cmp_to = _compare_window(from_date, to_date, compare)
    cmp_totals: Optional[dict[uuid.UUID, tuple[Decimal, Decimal]]] = None
    if cmp_from is not None and cmp_to is not None:
        cmp_totals = await chart.account_totals(
            session, organization_id, as_of=cmp_to, from_date=cmp_from,
            currency=currency, work_unit_id=work_unit_id, org_unit_id=org_unit_id,
        )

    income_sec = _build_section("income", "Income", income_accounts, totals, cmp_totals, currency)
    has_cos = len(cos_accounts) > 0
    cos_sec = _build_section("cost_of_sales", "Cost of sales", cos_accounts, totals, cmp_totals, currency) if has_cos else None
    expenses_sec = _build_section("expenses", "Expenses", expense_accounts, totals, cmp_totals, currency)

    gross_profit = round_money(income_sec.total - (cos_sec.total if cos_sec else ZERO), currency)
    cmp_gross = (
        round_money(income_sec.compare_total - (cos_sec.compare_total if cos_sec else ZERO), currency)
        if income_sec.compare_total is not None
        else None
    )
    gross_change, _ = _change(gross_profit, cmp_gross, currency)

    net_profit = round_money(gross_profit - expenses_sec.total, currency)
    cmp_net = (
        round_money(cmp_gross - expenses_sec.compare_total, currency)
        if cmp_gross is not None and expenses_sec.compare_total is not None
        else None
    )
    net_change, _ = _change(net_profit, cmp_net, currency)

    other = await chart.other_currency_totals(
        session, organization_id, currency,
        from_date=from_date, as_of=to_date,
        account_types=("income", "expense", "cost_of_sales"),
        work_unit_id=work_unit_id, org_unit_id=org_unit_id,
    )

    return ProfitAndLoss(
        currency=currency,
        from_date=from_date,
        to_date=to_date,
        compare=compare,
        compare_from=cmp_from,
        compare_to=cmp_to,
        work_unit_id=work_unit_id,
        org_unit_id=org_unit_id,
        income=income_sec,
        cost_of_sales=cos_sec,
        has_cost_of_sales=has_cos,
        gross_profit=gross_profit,
        compare_gross_profit=cmp_gross,
        gross_profit_change=gross_change,
        expenses=expenses_sec,
        net_profit=net_profit,
        compare_net_profit=cmp_net,
        net_profit_change=net_change,
        other_currencies=_other_rows(other),
    )


async def balance_sheet(
    session: AsyncSession,
    organization_id: uuid.UUID,
    as_of: Optional[date] = None,
    *,
    compare_as_of: Optional[date] = None,
) -> BalanceSheet:
    as_of = as_of or date.today()
    currency = (await settings_service.default_currency(session, organization_id)).upper()
    fys = await org_fiscal.fiscal_year_start(organization_id)
    fy_start = fiscal_year_start_on(as_of, fys)
    accounts = await chart.list_accounts(session, organization_id)

    asset_accounts = [a for a in accounts if a.account_type == "asset"]
    liability_accounts = [a for a in accounts if a.account_type == "liability"]
    equity_accounts = [a for a in accounts if a.account_type == "equity"]

    totals = await chart.account_totals(session, organization_id, as_of=as_of, currency=currency)
    cy_totals = await chart.account_totals(session, organization_id, as_of=as_of, from_date=fy_start, currency=currency)
    prior_totals = await chart.account_totals(
        session, organization_id, as_of=fy_start - timedelta(days=1), currency=currency
    )
    current_year_profit = _income_minus_expense(accounts, cy_totals, currency)
    prior_years_earnings = _income_minus_expense(accounts, prior_totals, currency)

    cmp_totals: Optional[dict[uuid.UUID, tuple[Decimal, Decimal]]] = None
    cmp_cy_profit: Optional[Decimal] = None
    cmp_prior_earnings: Optional[Decimal] = None
    if compare_as_of is not None:
        cmp_fy_start = fiscal_year_start_on(compare_as_of, fys)
        cmp_totals = await chart.account_totals(session, organization_id, as_of=compare_as_of, currency=currency)
        cmp_cy_totals = await chart.account_totals(
            session, organization_id, as_of=compare_as_of, from_date=cmp_fy_start, currency=currency
        )
        cmp_prior_totals = await chart.account_totals(
            session, organization_id, as_of=cmp_fy_start - timedelta(days=1), currency=currency
        )
        cmp_cy_profit = _income_minus_expense(accounts, cmp_cy_totals, currency)
        cmp_prior_earnings = _income_minus_expense(accounts, cmp_prior_totals, currency)

    extra_equity: list[StatementRow] = []
    if prior_years_earnings != ZERO or (cmp_prior_earnings is not None and cmp_prior_earnings != ZERO):
        diff, pct = _change(prior_years_earnings, cmp_prior_earnings, currency)
        extra_equity.append(StatementRow(
            account_id=None,
            code=None,
            name="Retained earnings (prior years)",
            account_type="equity",
            sub_type="retained_earnings",
            is_computed=True,
            amount=prior_years_earnings,
            compare_amount=cmp_prior_earnings,
            change=diff,
            change_percent=pct,
        ))
    cy_diff, cy_pct = _change(current_year_profit, cmp_cy_profit, currency)
    extra_equity.append(StatementRow(
        account_id=None,
        code=None,
        name="Current-year profit",
        account_type="equity",
        sub_type="current_year_profit",
        is_computed=True,
        amount=current_year_profit,
        compare_amount=cmp_cy_profit,
        change=cy_diff,
        change_percent=cy_pct,
    ))

    assets_sec = _build_section("assets", "Assets", asset_accounts, totals, cmp_totals, currency)
    liabilities_sec = _build_section("liabilities", "Liabilities", liability_accounts, totals, cmp_totals, currency)
    equity_sec = _build_section(
        "equity", "Equity", equity_accounts, totals, cmp_totals, currency, extra_rows=extra_equity
    )

    total_le = round_money(liabilities_sec.total + equity_sec.total, currency)
    cmp_total_le = (
        round_money(liabilities_sec.compare_total + equity_sec.compare_total, currency)
        if liabilities_sec.compare_total is not None and equity_sec.compare_total is not None
        else None
    )
    difference = round_money(assets_sec.total - total_le, currency)

    other = await chart.other_currency_totals(
        session, organization_id, currency, as_of=as_of
    )

    return BalanceSheet(
        currency=currency,
        fiscal_year_start=fy_start,
        as_of=as_of,
        compare_as_of=compare_as_of,
        assets=assets_sec,
        liabilities=liabilities_sec,
        equity=equity_sec,
        current_year_profit=current_year_profit,
        compare_current_year_profit=cmp_cy_profit,
        prior_years_earnings=prior_years_earnings,
        total_liabilities_and_equity=total_le,
        compare_total_liabilities_and_equity=cmp_total_le,
        difference=difference,
        is_balanced=(difference == ZERO),
        other_currencies=_other_rows(other),
    )
