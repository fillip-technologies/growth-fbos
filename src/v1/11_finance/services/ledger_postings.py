"""
What the finance service's own records post to the ledger (Money plan 9.4, P1-d, P1-e, P1-g).

Expenses post once approved (pending and rejected ones have no entry):
- `recorded` on the expense date: Dr the category's expense account, Dr GST input (to classify) /
  Cr the paid-from account when it was paid that day, otherwise Cr Expenses payable;
- `paid` on the payment date, when paid later: Dr Expenses payable / Cr the paid-from account.
Investments: `bought` on the start date, Dr Investments / Cr paid-from; once matured or closed,
`closed`: Dr paid-from (current value, else principal) / Cr Investments (principal), the difference
to Gains on investments. Income: `received`, Dr received-in (net), Dr TDS receivable / Cr the
income account for its type.

The paid-from / received-in account is the record's own, else the investment's (income), else the
organization's default, else the template "Bank accounts". Records in a currency other than the
books' (INR) are not posted yet (foreign currency comes in a later phase).

Each function makes the record's standing entries match the record as it is now: an edit reverses
the old entry and posts a new one; deleting reverses them all. Nothing here commits.
"""
from datetime import date
from decimal import Decimal, ROUND_DOWN
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from finance.money import ZERO, to_decimal
from models.finance import Expense, ExpenseCategory, IncomeEntry, Investment
from models.ledger import JournalEntry
from services import chart_of_accounts as chart
from services import periods, settings_service
from services.posting import BOOKS_CURRENCY, POSTED, Desired, LineSpec, Source, current_entries, sync_source

SERVICE = "finance"
EXPENSE, INVESTMENT, INCOME = "expense", "investment", "income_entry"
APPROVED = "approved"

INCOME_ACCOUNT_KEYS = {
    "interest": "interest_income",
    "dividend": "dividend_income",
    "rent": "rent_income",
    "returns": "investment_gains",
    "capital_gain": "investment_gains",
    "other": "other_income",
}


def source_of(organization_id: uuid.UUID, source_type: str, source_id: uuid.UUID) -> Source:
    return Source(organization_id, SERVICE, source_type, source_id)


async def money_account_id(session: AsyncSession, organization_id: uuid.UUID, *candidates: Optional[uuid.UUID]) -> uuid.UUID:
    for candidate in candidates:
        if candidate is not None:
            return candidate
    default = await settings_service.default_money_account_id(session, organization_id)
    if default is not None:
        return default
    return (await chart.system_account(session, organization_id, "bank")).id


async def _key(session: AsyncSession, organization_id: uuid.UUID, key: str) -> uuid.UUID:
    return (await chart.system_account(session, organization_id, key)).id


async def category_account_id(session: AsyncSession, category: ExpenseCategory) -> uuid.UUID:
    if category.ledger_account_id is not None:
        return category.ledger_account_id
    key = chart.category_account_key(category.code) if category.is_builtin else "expense_other"
    return await _key(session, category.organization_id, key)


# --------------------------------------------------------------------------- expenses


async def sync_expense(
    session: AsyncSession, expense: Expense, category: ExpenseCategory, *, created_by: Optional[uuid.UUID] = None
) -> None:
    org = expense.organization_id
    desired: dict[str, Desired] = {}
    # A history expense (dated before the books start date) posts nothing, and an old entry goes.
    if expense.approval_status == APPROVED and expense.currency == BOOKS_CURRENCY and not expense.history_only:
        amount, tax = to_decimal(expense.amount), to_decimal(expense.tax_amount)
        total = amount + tax
        dims = {name: value for name, value in (("work_unit_id", expense.work_unit_id), ("org_unit_id", expense.org_unit_id)) if value}
        paid_from = await money_account_id(session, org, expense.paid_from_account_id)
        paid_same_day = expense.payment_status == "paid" and (expense.paid_on or expense.expense_date) == expense.expense_date
        credit_account = paid_from if paid_same_day else await _key(session, org, "expenses_payable")
        credit_dims = dict(dims)
        if expense.vendor_id is not None and not paid_same_day:
            credit_dims["party_type"] = "vendor"
            credit_dims["party_id"] = expense.vendor_id
        memo = f"Expense: {expense.description}"[:500]
        cat_acct = await category_account_id(session, category)
        lines: list[LineSpec] = []
        if tax > ZERO and expense.gst_split == "none":
            # Non-claimable GST folded into the expense line.
            lines.append(LineSpec(cat_acct, debit=amount + tax, memo=expense.description, dimensions=dims))
        else:
            lines.append(LineSpec(cat_acct, debit=amount, memo=expense.description, dimensions=dims))
            if tax > ZERO:
                if expense.gst_split == "intra":
                    cgst = (tax / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                    sgst = tax - cgst
                    lines.append(LineSpec(await _key(session, org, "gst_input_cgst"), debit=cgst, dimensions=dims))
                    lines.append(LineSpec(await _key(session, org, "gst_input_sgst"), debit=sgst, dimensions=dims))
                elif expense.gst_split == "inter":
                    lines.append(LineSpec(await _key(session, org, "gst_input_igst"), debit=tax, dimensions=dims))
                else:
                    # Older rows without a split keep gst_input_unclassified (P4-k).
                    lines.append(LineSpec(await _key(session, org, "gst_input_unclassified"), debit=tax, dimensions=dims))
        lines.append(LineSpec(credit_account, credit=total, dimensions=credit_dims))
        desired["recorded"] = Desired(expense.expense_date, lines, memo)
        if expense.payment_status == "paid" and not paid_same_day:
            payable = await _key(session, org, "expenses_payable")
            desired["paid"] = Desired(
                expense.paid_on,
                [LineSpec(payable, debit=total, dimensions=credit_dims), LineSpec(paid_from, credit=total, dimensions=dims)],
                f"Paid: {expense.description}"[:500],
            )
    await sync_source(session, source_of(org, EXPENSE, expense.id), desired, created_by=created_by)


# --------------------------------------------------------------------------- investments


async def _closing_date(session: AsyncSession, investment: Investment) -> date:
    """Maturity date, else the date of the current value, else the closing entry's date already made, else today."""
    if investment.maturity_date is not None:
        return investment.maturity_date
    if investment.current_value_on is not None:
        return investment.current_value_on
    source = source_of(investment.organization_id, INVESTMENT, investment.id)
    for entry in await current_entries(session, source):
        if entry.source_event.split("#")[0] == "closed":
            return entry.entry_date
    return date.today()


async def sync_investment(session: AsyncSession, investment: Investment, *, created_by: Optional[uuid.UUID] = None) -> None:
    org = investment.organization_id
    desired: dict[str, Desired] = {}
    if investment.currency == BOOKS_CURRENCY:
        principal = to_decimal(investment.principal)
        paid_from = await money_account_id(session, org, investment.paid_from_account_id)
        held = await _key(session, org, "investments")
        desired["bought"] = Desired(
            investment.start_date,
            [LineSpec(held, debit=principal), LineSpec(paid_from, credit=principal)],
            f"Investment: {investment.name}"[:500],
        )
        if investment.status in ("matured", "closed"):
            realised = to_decimal(investment.current_value) if investment.current_value is not None else principal
            gain = realised - principal
            lines = [LineSpec(paid_from, debit=realised), LineSpec(held, credit=principal)]
            gains = await _key(session, org, "investment_gains")
            if gain > ZERO:
                lines.append(LineSpec(gains, credit=gain))
            elif gain < ZERO:
                lines.append(LineSpec(gains, debit=-gain))
            desired["closed"] = Desired(await _closing_date(session, investment), lines, f"Investment {investment.status}: {investment.name}"[:500])
    await sync_source(session, source_of(org, INVESTMENT, investment.id), desired, created_by=created_by)


async def remove_investment(session: AsyncSession, investment: Investment, *, created_by: Optional[uuid.UUID] = None) -> None:
    await sync_source(session, source_of(investment.organization_id, INVESTMENT, investment.id), {}, created_by=created_by)


# --------------------------------------------------------------------------- income


async def sync_income(session: AsyncSession, entry: IncomeEntry, *, created_by: Optional[uuid.UUID] = None) -> None:
    org = entry.organization_id
    desired: dict[str, Desired] = {}
    if entry.currency == BOOKS_CURRENCY:
        gross, tds = to_decimal(entry.amount), to_decimal(entry.tax_deducted)
        investment = await session.get(Investment, entry.investment_id) if entry.investment_id else None
        received_in = await money_account_id(
            session, org, entry.received_in_account_id, investment.paid_from_account_id if investment else None
        )
        income_account = await _key(session, org, INCOME_ACCOUNT_KEYS.get(entry.income_type, "other_income"))
        lines = [LineSpec(received_in, debit=gross - tds)]
        if tds > ZERO:
            lines.append(LineSpec(await _key(session, org, "tds_receivable"), debit=tds))
        lines.append(LineSpec(income_account, credit=gross, memo=entry.description))
        label = entry.description or entry.income_type.replace("_", " ")
        desired["received"] = Desired(entry.received_on, lines, f"Income: {label}"[:500])
    await sync_source(session, source_of(org, INCOME, entry.id), desired, created_by=created_by)


async def check_changeable(
    session: AsyncSession, organization_id: uuid.UUID, source_type: str, source_id: Optional[uuid.UUID], *dates: Optional[date]
) -> None:
    """
    Refuse (PERIOD_CLOSED, BOOKS_LOCKED) before anything else happens when the change would touch a closed or locked day:
    one of the record's standing entries, or a new date. Lets callers check before calling other services.
    """
    days = {day for day in dates if day is not None}
    if source_id is not None:
        days |= {entry.entry_date for entry in await current_entries(session, source_of(organization_id, source_type, source_id))}
    for day in sorted(days):
        await periods.open_period_on(session, organization_id, day)


async def remove(session: AsyncSession, organization_id: uuid.UUID, source_type: str, source_id: uuid.UUID,
                 *, created_by: Optional[uuid.UUID] = None) -> None:
    await sync_source(session, source_of(organization_id, source_type, source_id), {}, created_by=created_by)


# --------------------------------------------------------------------------- links shown on records


async def standing_entries(
    session: AsyncSession, organization_id: uuid.UUID, source_type: str, source_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[JournalEntry]]:
    """Each record's entries that stand (for the "posted to accounts" link)."""
    if not source_ids:
        return {}
    rows = (
        await session.execute(
            select(JournalEntry)
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.source_service == SERVICE,
                JournalEntry.source_type == source_type,
                JournalEntry.source_id.in_(source_ids),
                JournalEntry.status == POSTED,
                JournalEntry.reversal_of_id.is_(None),
            )
            .order_by(JournalEntry.entry_date, JournalEntry.entry_no)
        )
    ).scalars().all()
    grouped: dict[uuid.UUID, list[JournalEntry]] = {source_id: [] for source_id in source_ids}
    for entry in rows:
        grouped[entry.source_id].append(entry)
    return grouped

