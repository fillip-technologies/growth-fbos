"""
Money dashboard: one aggregated read where each tile is computed only when the caller holds that
tile's permission; otherwise the tile is `None`.
"""
from datetime import date, timedelta
from decimal import Decimal
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.fiscal import fiscal_year_start_on
from finance.money import ZERO, round_money
from models.banking import BankTransaction
from models.bill import Bill
from models.ledger import JournalEntry, JournalLine, LedgerAccount
import permissions
from schemas.dashboard import (
    CashAccountRow,
    CashTile,
    MoneyDashboard,
    MoneyInOutMonth,
    MoneyInOutTile,
    MrrOtherCurrencyRow,
    MrrTile,
    PayablesTile,
    ProfitTile,
    ReceivablesTile,
    TopCustomerRow,
)
from services import bill_service, financial_statements, org_fiscal, recurring_reports, settings_service
from services import chart_of_accounts as chart
from services.identity_client import Actor
from services.summary_service import SummaryService, _month_keys

CASH_SUB_TYPES = ("bank", "cash", "card", "gateway")
CASH_FLOW_SUB_TYPES = ("bank", "cash")
CASH_FLOW_MONTHS = 6


def _to_dec(value, currency: str) -> Decimal:
    return round_money(Decimal(str(value or 0)), currency)


async def cash_tile(
    session: AsyncSession, org_id: uuid.UUID, as_of: date, currency: str
) -> CashTile:
    accounts = await chart.list_accounts(session, org_id, active_only=True)
    money_accts = [
        a for a in accounts
        if a.sub_type in CASH_SUB_TYPES and a.account_type in ("asset", "liability")
    ]
    totals = await chart.account_totals(session, org_id, as_of=as_of, currency=currency)
    rows: list[CashAccountRow] = []
    grand_total = ZERO
    for acct in money_accts:
        debit, credit = totals.get(acct.id, (ZERO, ZERO))
        bal = round_money(chart.signed_balance(acct.account_type, debit, credit), currency)
        # Assets contribute positively; credit-card liabilities reduce net cash.
        grand_total += round_money(debit - credit, currency)
        rows.append(CashAccountRow(
            account_id=acct.id,
            code=acct.code,
            name=acct.name,
            sub_type=acct.sub_type,
            balance=bal,
        ))
    return CashTile(currency=currency, total=round_money(grand_total, currency), accounts=rows)


async def _money_in_out_tile(
    session: AsyncSession, org_id: uuid.UUID, as_of: date, currency: str
) -> MoneyInOutTile:
    keys = _month_keys(CASH_FLOW_MONTHS, as_of)
    first_month = keys[0]
    start_date = date(int(first_month[:4]), int(first_month[5:]), 1)

    # Filter out reversed entries and their reversals, then net bank/cash lines per entry so
    # transfers between the company's own accounts contribute nothing to money in or out.
    rows = (
        await session.execute(
            select(
                JournalEntry.id,
                JournalEntry.entry_date,
                func.coalesce(func.sum(JournalLine.debit - JournalLine.credit), 0),
            )
            .join(JournalLine, JournalLine.entry_id == JournalEntry.id)
            .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
            .where(
                JournalEntry.organization_id == org_id,
                LedgerAccount.organization_id == org_id,
                LedgerAccount.sub_type.in_(CASH_FLOW_SUB_TYPES),
                LedgerAccount.account_type == "asset",
                JournalEntry.status == "posted",
                JournalEntry.reversal_of_id.is_(None),
                JournalEntry.entry_date >= start_date,
                JournalEntry.entry_date <= as_of,
                func.upper(JournalLine.currency) == currency.upper(),
            )
            .group_by(JournalEntry.id, JournalEntry.entry_date)
        )
    ).all()

    buckets: dict[str, list[Decimal]] = {k: [ZERO, ZERO] for k in keys}
    for _entry_id, entry_date, raw_net in rows:
        key = entry_date.strftime("%Y-%m")
        if key not in buckets:
            continue
        net = Decimal(str(raw_net or 0))
        if net > ZERO:
            buckets[key][0] += net
        elif net < ZERO:
            buckets[key][1] += -net

    months = []
    for k in keys:
        m_in = round_money(buckets[k][0], currency)
        m_out = round_money(buckets[k][1], currency)
        months.append(MoneyInOutMonth(
            month=k,
            money_in=m_in,
            money_out=m_out,
            net=round_money(m_in - m_out, currency),
        ))
    return MoneyInOutTile(currency=currency, months=months)


async def _to_review_count(session: AsyncSession, org_id: uuid.UUID) -> int:
    count = await session.scalar(
        select(func.count(BankTransaction.id)).where(
            BankTransaction.organization_id == org_id,
            BankTransaction.status == "unreviewed",
        )
    )
    return int(count or 0)


async def _receivables_tile(
    session: AsyncSession, org_id: uuid.UUID, as_of: date
) -> ReceivablesTile:
    summary = await SummaryService.invoices(session, org_id, months=1, today=as_of)
    cur = summary.currency.upper()
    return ReceivablesTile(
        currency=cur,
        mixed_currencies=summary.mixed_currencies,
        outstanding=_to_dec(summary.outstanding.amount, cur),
        overdue=_to_dec(summary.overdue.amount, cur),
        top_customers=[
            TopCustomerRow(
                client_id=row.client_id,
                name=row.name,
                balance=_to_dec(row.balance.amount, cur),
            )
            for row in summary.top_balances[:5]
        ],
    )


async def payables_tile(
    session: AsyncSession, org_id: uuid.UUID, as_of: date, currency: str
) -> PayablesTile:
    buckets = await bill_service.bill_aging(session, org_id, as_of=as_of, currency=currency)
    outstanding = sum((Decimal(str(b.amount)) for b in buckets), ZERO)
    overdue = sum((Decimal(str(b.amount)) for b in buckets if b.label != "Not due"), ZERO)
    due_soon_raw = await session.scalar(
        select(func.coalesce(func.sum(Bill.balance_due), 0)).where(
            Bill.organization_id == org_id,
            Bill.status.in_(bill_service.OPEN_STATUSES),
            Bill.balance_due > 0,
            Bill.due_date >= as_of,
            Bill.due_date <= as_of + timedelta(days=7),
            func.upper(Bill.currency) == currency.upper(),
        )
    )
    other_cur_count = await session.scalar(
        select(func.count(Bill.id)).where(
            Bill.organization_id == org_id,
            Bill.status.in_(bill_service.OPEN_STATUSES),
            Bill.balance_due > 0,
            func.upper(Bill.currency) != currency.upper(),
        )
    )
    return PayablesTile(
        currency=currency,
        mixed_currencies=bool(other_cur_count),
        outstanding=round_money(outstanding, currency),
        overdue=round_money(overdue, currency),
        due_in_7_days=_to_dec(due_soon_raw, currency),
    )


async def _profit_tile(
    session: AsyncSession, org_id: uuid.UUID, as_of: date, currency: str
) -> ProfitTile:
    fys = await org_fiscal.fiscal_year_start(org_id)
    fy_start = fiscal_year_start_on(as_of, fys)
    month_start = as_of.replace(day=1)
    ytd = await financial_statements.profit_and_loss(session, org_id, fy_start, as_of)
    month = await financial_statements.profit_and_loss(session, org_id, month_start, as_of)
    return ProfitTile(
        currency=currency,
        fiscal_year_start=fy_start,
        month_start=month_start,
        ytd_income=ytd.income.total,
        ytd_expenses=round_money(
            ytd.expenses.total + (ytd.cost_of_sales.total if ytd.cost_of_sales else ZERO), currency
        ),
        ytd_net_profit=ytd.net_profit,
        month_income=month.income.total,
        month_expenses=round_money(
            month.expenses.total + (month.cost_of_sales.total if month.cost_of_sales else ZERO), currency
        ),
        month_net_profit=month.net_profit,
    )


async def _mrr_tile(session: AsyncSession, org_id: uuid.UUID, as_of: date) -> MrrTile:
    report = await recurring_reports.mrr_report(session, org_id, as_of.replace(day=1), as_of)
    cur = report["currency"].upper()
    return MrrTile(
        currency=cur,
        mrr=_to_dec(report["mrr"], cur),
        arr=_to_dec(report["arr"], cur),
        active_count=int(report["active_count"]),
        other_currencies=[
            MrrOtherCurrencyRow(
                currency=row["currency"],
                mrr=_to_dec(row["mrr"], row["currency"]),
                arr=_to_dec(row["arr"], row["currency"]),
                active_count=int(row["active_count"]),
            )
            for row in report.get("other_currencies", [])
        ],
    )


async def build_dashboard(
    session: AsyncSession,
    actor: Actor,
    as_of: date | None = None,
) -> MoneyDashboard:
    as_of = as_of or date.today()
    org_id = actor.organization_id
    currency = (await settings_service.default_currency(session, org_id)).upper()

    cash = None
    money_in_out = None
    to_review = None
    if actor.has(permissions.BANK_READ):
        cash = await cash_tile(session, org_id, as_of, currency)
        money_in_out = await _money_in_out_tile(session, org_id, as_of, currency)
        to_review = await _to_review_count(session, org_id)

    receivables = await _receivables_tile(session, org_id, as_of) if actor.has(permissions.INVOICE_READ) else None
    payables = await payables_tile(session, org_id, as_of, currency) if actor.has(permissions.BILL_READ) else None
    profit = await _profit_tile(session, org_id, as_of, currency) if actor.has(permissions.LEDGER_READ) else None
    mrr = await _mrr_tile(session, org_id, as_of) if actor.has(permissions.SUBSCRIPTION_READ) else None

    return MoneyDashboard(
        as_of=as_of,
        currency=currency,
        cash=cash,
        money_in_out=money_in_out,
        receivables=receivables,
        payables=payables,
        profit=profit,
        mrr=mrr,
        to_review=to_review,
    )
