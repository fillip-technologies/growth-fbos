"""
The fixed-asset register and its depreciation (Money plan phase 8, P8-f).

Straight line: (cost - salvage) over the life, or `rate` of cost a year. Written-down value: `rate`
a year of the value at the start of the fiscal year. Both are charged monthly, the first month by the
days in use, and stop at the salvage value. Months are posted in order, each dated on its last day;
the month of disposal is not charged.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from finance.errors import FinanceConflictError, FinanceNotFoundError
from finance.money import ZERO, round_money, to_decimal
from models.bill import Bill, BillLine
from models.fixed_asset import DepreciationRun, FixedAsset
from models.ledger import LedgerAccount
from services import chart_of_accounts, periods
from services.books_lock import india_today
from services.posting import BOOKS_CURRENCY, LineSpec, Source, post_entry

SOURCE = "depreciation"


def month_end(month: str) -> date:
    year, number = int(month[:4]), int(month[5:])
    return date(year, number, monthrange(year, number)[1])


def next_month(month: str) -> str:
    return (month_end(month) + timedelta(days=1)).strftime("%Y-%m")


def monthly_charge(asset: FixedAsset, month: str, accumulated: Decimal, at_year_start: Decimal) -> Decimal:
    """The month's depreciation; `at_year_start` is what had been charged when the fiscal year began."""
    cost, salvage = to_decimal(asset.cost), to_decimal(asset.salvage_value)
    if asset.method == "wdv":
        charge = (cost - at_year_start) * to_decimal(asset.rate_percent) / 1200
    elif asset.life_months:
        charge = (cost - salvage) / asset.life_months
    else:
        charge = cost * to_decimal(asset.rate_percent) / 1200
    end = month_end(month)
    if month == asset.put_to_use_on.strftime("%Y-%m"):
        charge = charge * (end.day - asset.put_to_use_on.day + 1) / end.day
    left = cost - salvage - accumulated
    charge = round_money(charge, BOOKS_CURRENCY)
    # A straight-line life ends on its last month, not with a few paise left for one more.
    if asset.life_months and left - charge < Decimal("1.00"):
        charge = left
    return max(min(charge, left), ZERO)


def check_terms(cost: Decimal, salvage: Decimal, method: str, rate: Optional[Decimal], life: Optional[int]) -> None:
    if salvage >= cost:
        raise ValidationFailedError("salvage_value", "must be less than the cost")
    if method == "wdv" and (rate is None or life is not None):
        raise ValidationFailedError("rate_percent", "written-down value takes a yearly rate, not a life")
    if method == "slm" and (rate is None) == (life is None):
        raise ValidationFailedError("life_months", "give either a life or a yearly rate")


async def asset_account(session: AsyncSession, org_id: uuid.UUID, account_id: Optional[uuid.UUID]) -> LedgerAccount:
    if account_id is None:
        return await chart_of_accounts.system_account(session, org_id, "fixed_assets")
    account = await session.get(LedgerAccount, account_id)
    if account is None or account.organization_id != org_id or account.sub_type != "fixed_asset" or not account.is_active:
        raise ValidationFailedError("account_id", "must be an active fixed-asset account")
    return account


async def get(session: AsyncSession, org_id: uuid.UUID, asset_id: uuid.UUID, *, lock: bool = False) -> FixedAsset:
    query = select(FixedAsset).where(FixedAsset.id == asset_id, FixedAsset.organization_id == org_id)
    asset = await session.scalar(query.with_for_update() if lock else query)
    if asset is None:
        raise FinanceNotFoundError("FIXED_ASSET_NOT_FOUND", "No such asset in the register.")
    return asset


async def charged(session: AsyncSession, asset_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple[Decimal, str]]:
    """Asset → (depreciation posted, the last month posted)."""
    rows = await session.execute(
        select(DepreciationRun.asset_id, func.sum(DepreciationRun.amount), func.max(DepreciationRun.month))
        .where(DepreciationRun.asset_id.in_(asset_ids)).group_by(DepreciationRun.asset_id)
    )
    return {row[0]: (to_decimal(row[1]), row[2]) for row in rows}


def describe(asset: FixedAsset, posted: tuple[Decimal, str] | None) -> dict:
    amount, through = posted or (ZERO, None)
    accumulated = to_decimal(asset.opening_depreciation) + amount
    return {
        "accumulated_depreciation": accumulated,
        "book_value": Decimal("0.00") if asset.status == "disposed" else to_decimal(asset.cost) - accumulated,
        "depreciated_through": through or asset.opening_month,
    }


def first_due(asset: FixedAsset, last_posted: Optional[str]) -> str:
    start = asset.put_to_use_on.strftime("%Y-%m")
    done = last_posted or asset.opening_month
    return max(next_month(done), start) if done else start


async def cost_from_bill(session: AsyncSession, org_id: uuid.UUID, bill_line_id: uuid.UUID) -> tuple[BillLine, Bill, Decimal]:
    """A bill line and what it cost the books: its value, plus the GST that could not be claimed."""
    row = (await session.execute(
        select(BillLine, Bill).join(Bill, Bill.id == BillLine.bill_id)
        .where(BillLine.id == bill_line_id, Bill.organization_id == org_id).with_for_update()
    )).first()
    if row is None:
        raise ValidationFailedError("bill_line_id", "no such bill line")
    line, bill = row
    if bill.status not in ("open", "partly_paid", "paid"):
        raise ValidationFailedError("bill_line_id", "the bill is not in the books")
    if await session.scalar(select(FixedAsset.id).where(FixedAsset.bill_line_id == line.id)):
        raise FinanceConflictError("BILL_LINE_ALREADY_AN_ASSET", "This bill line is already in the asset register.")
    value = to_decimal(line.quantity) * to_decimal(line.unit_price) - to_decimal(line.discount_amount)
    if not line.itc_claimable:
        value += await _line_tax(session, bill.id, line.line_no)
    return line, bill, round_money(value, BOOKS_CURRENCY)


async def _line_tax(session: AsyncSession, bill_id: uuid.UUID, line_no: int) -> Decimal:
    from models.document_tax import DocumentTaxLine

    total = await session.scalar(select(func.sum(DocumentTaxLine.tax_amount)).where(
        DocumentTaxLine.document_type == "bill", DocumentTaxLine.document_id == bill_id,
        DocumentTaxLine.line_no == line_no, DocumentTaxLine.behaviour.in_(("added", "included")),
    ))
    return to_decimal(total or 0)


async def move_to_asset_account(
    session: AsyncSession, asset: FixedAsset, line: BillLine, bill: Bill, user_id: uuid.UUID,
) -> None:
    """A bill line booked elsewhere (an expense, say) is moved onto the asset's account."""
    booked_to = line.ledger_account_id
    if booked_to is None or booked_to == asset.account_id:
        if booked_to is None:
            raise ValidationFailedError("bill_line_id", "the line has no ledger account; correct the bill first")
        return
    memo = f"Fixed asset: {asset.name}"
    await post_entry(
        session, Source(asset.organization_id, "finance", "fixed_asset", asset.id), "capitalised", bill.bill_date,
        [LineSpec(asset.account_id, debit=to_decimal(asset.cost), memo=memo),
         LineSpec(booked_to, credit=to_decimal(asset.cost), memo=memo)],
        memo=memo, created_by=user_id,
    )


async def run_month(session: AsyncSession, org_id: uuid.UUID, month: str, user_id: uuid.UUID) -> tuple[int, Decimal]:
    """Post `month` (and any month before it still due) for every asset in use. Posted months are skipped."""
    if month_end(month) >= india_today():
        raise ValidationFailedError("month", "the month is not over yet")
    assets = list((await session.execute(
        select(FixedAsset).where(FixedAsset.organization_id == org_id, FixedAsset.status == "in_use")
        .order_by(FixedAsset.created_at, FixedAsset.id).with_for_update()
    )).scalars())
    done = await charged(session, [asset.id for asset in assets])
    posted, total = 0, ZERO
    for asset in assets:
        amount, last = done.get(asset.id, (ZERO, None))
        accumulated = to_decimal(asset.opening_depreciation) + amount
        current = first_due(asset, last)
        while current <= month:
            charge = monthly_charge(asset, current, accumulated, await _at_year_start(session, asset, current))
            if charge == ZERO:
                break
            await _post(session, asset, current, charge, user_id)
            accumulated += charge
            posted, total = posted + 1, total + charge
            current = next_month(current)
    return posted, total


async def _at_year_start(session: AsyncSession, asset: FixedAsset, month: str) -> Decimal:
    year = await periods.fiscal_year_for(asset.organization_id, month_end(month))
    before = await session.scalar(select(func.sum(DepreciationRun.amount)).where(
        DepreciationRun.asset_id == asset.id, DepreciationRun.month < year.starts.strftime("%Y-%m"),
    ))
    return to_decimal(asset.opening_depreciation) + to_decimal(before or 0)


async def _post(session: AsyncSession, asset: FixedAsset, month: str, charge: Decimal, user_id: uuid.UUID) -> None:
    run = DepreciationRun(id=uuid.uuid4(), organization_id=asset.organization_id, asset_id=asset.id, month=month, amount=charge)
    session.add(run)
    await session.flush()
    expense = await chart_of_accounts.system_account(session, asset.organization_id, "depreciation")
    reserve = await chart_of_accounts.system_account(session, asset.organization_id, "accumulated_depreciation")
    memo = f"Depreciation {month}: {asset.name}"
    dimensions = {"org_unit_id": asset.org_unit_id} if asset.org_unit_id else {}
    await post_entry(
        session, Source(asset.organization_id, "finance", SOURCE, run.id), "posted", month_end(month),
        [LineSpec(expense.id, debit=charge, memo=memo, dimensions=dimensions),
         LineSpec(reserve.id, credit=charge, memo=memo)],
        memo=memo, created_by=user_id,
    )


async def dispose(
    session: AsyncSession, asset: FixedAsset, disposed_on: date, proceeds: Decimal,
    money_account_id: Optional[uuid.UUID], user_id: uuid.UUID,
) -> None:
    """Take the asset off the books: its cost and depreciation out, the money in, the difference as gain or loss."""
    org = asset.organization_id
    if asset.status != "in_use":
        raise FinanceConflictError("ASSET_ALREADY_DISPOSED", "This asset is already disposed of.")
    if disposed_on > india_today() or disposed_on < asset.put_to_use_on:
        raise ValidationFailedError("disposed_on", "must be between the day it was put to use and today")
    amount, last = (await charged(session, [asset.id])).get(asset.id, (ZERO, None))
    accumulated = to_decimal(asset.opening_depreciation) + amount
    month = disposed_on.strftime("%Y-%m")
    done = last or asset.opening_month
    if done and done >= month:
        raise ValidationFailedError("disposed_on", f"is in or before {done}, which is already depreciated")
    fully = accumulated >= to_decimal(asset.cost) - to_decimal(asset.salvage_value)
    if not fully and first_due(asset, last) < month:
        raise FinanceConflictError("DEPRECIATION_DUE", "Run depreciation up to the month before the disposal first.")
    lines = [LineSpec(asset.account_id, credit=to_decimal(asset.cost))]
    if accumulated:
        reserve = await chart_of_accounts.system_account(session, org, "accumulated_depreciation")
        lines.append(LineSpec(reserve.id, debit=accumulated))
    if proceeds:
        if money_account_id is None:
            raise ValidationFailedError("money_account_id", "say where the money went")
        money = await chart_of_accounts.money_account(session, org, money_account_id, "money_account_id")
        lines.append(LineSpec(money.id, debit=proceeds))
    result = proceeds + accumulated - to_decimal(asset.cost)
    if result:
        key = "gain_on_disposal" if result > ZERO else "loss_on_disposal"
        account = await chart_of_accounts.system_account(session, org, key)
        lines.append(LineSpec(account.id, credit=result) if result > ZERO else LineSpec(account.id, debit=-result))
    await post_entry(
        session, Source(org, "finance", "asset_disposal", asset.id), "posted", disposed_on, lines,
        memo=f"Disposal of {asset.name}", created_by=user_id,
    )
    asset.status, asset.disposed_on, asset.disposal_proceeds = "disposed", disposed_on, proceeds
