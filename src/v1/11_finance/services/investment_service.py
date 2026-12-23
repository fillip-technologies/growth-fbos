"""Investments (FDs, mutual funds, equity, property...) and the income recorded against them."""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    IncomeEntryNotFoundError,
    InvestmentHasIncomeError,
    InvestmentNotFoundError,
    ValidationFailedError,
)
from models.finance import IncomeEntry, Investment
from schemas.common import PageMeta
from schemas.finance import (
    IncomeCreate,
    IncomeResponse,
    IncomeUpdate,
    InvestmentCreate,
    InvestmentResponse,
    InvestmentUpdate,
    LedgerEntryRef,
)
from services import bank_transactions, chart_of_accounts, ledger_postings, settings_service
from services.pagination import paginate

INVESTMENT_REQUIRED = ("name", "investment_type", "principal", "currency", "start_date", "status")
INCOME_REQUIRED = ("income_type", "amount", "tax_deducted", "currency", "received_on")
INVESTMENT_RECONCILED_FIELDS = (
    "principal", "start_date", "maturity_date", "current_value", "current_value_on", "paid_from_account_id", "status", "currency",
)
INCOME_RECONCILED_FIELDS = ("amount", "tax_deducted", "received_on", "received_in_account_id", "currency")


def _check_dates(investment: Investment) -> None:
    if investment.maturity_date and investment.maturity_date < investment.start_date:
        raise ValidationFailedError("maturity_date", "must be on or after the start date")


def _require(changes: dict, fields: tuple[str, ...]) -> None:
    for field in fields:
        if field in changes and changes[field] is None:
            raise ValidationFailedError(field, "cannot be empty")


def _columns(row) -> dict:
    return {column.key: getattr(row, column.key) for column in type(row).__table__.columns}


# --------------------------------------------------------------------------- investments


async def _income_totals(session: AsyncSession, investment_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    if not investment_ids:
        return {}
    rows = await session.execute(
        select(IncomeEntry.investment_id, func.coalesce(func.sum(IncomeEntry.amount), 0))
        .where(IncomeEntry.investment_id.in_(investment_ids))
        .group_by(IncomeEntry.investment_id)
    )
    return {investment_id: Decimal(str(total)) for investment_id, total in rows.all()}


def investment_response(investment: Investment, income_to_date: Decimal, ledger_entries=()) -> InvestmentResponse:
    return InvestmentResponse.model_validate({
        **_columns(investment),
        "income_to_date": income_to_date,
        "ledger_entries": [LedgerEntryRef.model_validate(entry) for entry in ledger_entries],
    })


async def _investment_out(session: AsyncSession, investment: Investment) -> InvestmentResponse:
    totals = await _income_totals(session, [investment.id])
    entries = await ledger_postings.standing_entries(
        session, investment.organization_id, ledger_postings.INVESTMENT, [investment.id]
    )
    return investment_response(investment, totals.get(investment.id, Decimal(0)), entries.get(investment.id, []))


async def _check_money_account(session: AsyncSession, organization_id: uuid.UUID, account_id: Optional[uuid.UUID], field: str) -> None:
    if account_id is not None:
        await chart_of_accounts.money_account(session, organization_id, account_id, field)


async def get_investment(session: AsyncSession, organization_id: uuid.UUID, investment_id: uuid.UUID) -> Investment:
    investment = await session.get(Investment, investment_id)
    if investment is None or investment.organization_id != organization_id:
        raise InvestmentNotFoundError()
    return investment


async def read_investment(session: AsyncSession, organization_id: uuid.UUID, investment_id: uuid.UUID) -> InvestmentResponse:
    investment = await get_investment(session, organization_id, investment_id)
    return await _investment_out(session, investment)


async def create_investment(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: InvestmentCreate
) -> InvestmentResponse:
    values = body.model_dump()
    values["currency"] = body.currency or await settings_service.default_currency(session, organization_id)
    investment = Investment(id=uuid.uuid4(), organization_id=organization_id, created_by=user_id, status="active", **values)
    _check_dates(investment)
    await _check_money_account(session, organization_id, investment.paid_from_account_id, "paid_from_account_id")
    session.add(investment)
    await session.flush()
    await ledger_postings.sync_investment(session, investment, created_by=user_id)
    await session.commit()
    await session.refresh(investment)
    return await _investment_out(session, investment)


async def update_investment(
    session: AsyncSession, organization_id: uuid.UUID, investment_id: uuid.UUID, body: InvestmentUpdate,
    user_id: Optional[uuid.UUID] = None,
) -> InvestmentResponse:
    investment = await get_investment(session, organization_id, investment_id)
    changes = body.model_dump(exclude_unset=True)
    _require(changes, INVESTMENT_REQUIRED)
    if any(field in changes and changes[field] != getattr(investment, field) for field in INVESTMENT_RECONCILED_FIELDS):
        await bank_transactions.ensure_record_not_reconciled(session, organization_id, "investment", investment.id)
    for field, value in changes.items():
        setattr(investment, field, value)
    _check_dates(investment)
    await _check_money_account(session, organization_id, investment.paid_from_account_id, "paid_from_account_id")
    await ledger_postings.sync_investment(session, investment, created_by=user_id)
    await session.commit()
    await session.refresh(investment)
    return await _investment_out(session, investment)


async def delete_investment(session: AsyncSession, organization_id: uuid.UUID, investment_id: uuid.UUID) -> None:
    investment = await get_investment(session, organization_id, investment_id)
    await bank_transactions.ensure_record_not_reconciled(session, organization_id, "investment", investment.id)
    has_income = await session.scalar(select(IncomeEntry.id).where(IncomeEntry.investment_id == investment.id).limit(1))
    if has_income:
        raise InvestmentHasIncomeError()
    await ledger_postings.remove_investment(session, investment)
    await session.delete(investment)
    await session.commit()


async def list_investments(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    limit: int,
    cursor: Optional[str],
    page: Optional[int] = None,
    status: Optional[str] = None,
    investment_type: Optional[str] = None,
    investee_organization_id: Optional[uuid.UUID] = None,
) -> tuple[list[InvestmentResponse], PageMeta]:
    """Latest start date first."""
    query = select(Investment).where(Investment.organization_id == organization_id)
    if status:
        query = query.where(Investment.status == status)
    if investment_type:
        query = query.where(Investment.investment_type == investment_type)
    if investee_organization_id:
        query = query.where(Investment.investee_organization_id == investee_organization_id)
    rows, meta = await paginate(
        session, query, Investment, limit, cursor, order_by=Investment.start_date, descending=True, page=page
    )
    totals = await _income_totals(session, [row.id for row in rows])
    entries = await ledger_postings.standing_entries(session, organization_id, ledger_postings.INVESTMENT, [row.id for row in rows])
    return [investment_response(row, totals.get(row.id, Decimal(0)), entries.get(row.id, [])) for row in rows], meta


# --------------------------------------------------------------------------- income


def income_response(entry: IncomeEntry, ledger_entries=()) -> IncomeResponse:
    net = Decimal(entry.amount) - Decimal(entry.tax_deducted or 0)
    return IncomeResponse.model_validate({
        **_columns(entry),
        "net_received": net,
        "ledger_entries": [LedgerEntryRef.model_validate(row) for row in ledger_entries],
    })


async def _income_out(session: AsyncSession, entry: IncomeEntry) -> IncomeResponse:
    entries = await ledger_postings.standing_entries(session, entry.organization_id, ledger_postings.INCOME, [entry.id])
    return income_response(entry, entries.get(entry.id, []))


async def _check_income(session: AsyncSession, entry: IncomeEntry) -> None:
    if Decimal(entry.tax_deducted or 0) > Decimal(entry.amount):
        raise ValidationFailedError("tax_deducted", "cannot be more than the amount")
    if entry.investment_id is not None:
        investment = await session.get(Investment, entry.investment_id)
        if investment is None or investment.organization_id != entry.organization_id:
            raise ValidationFailedError("investment_id", "no such investment in this organization")
    await _check_money_account(session, entry.organization_id, entry.received_in_account_id, "received_in_account_id")


async def get_income(session: AsyncSession, organization_id: uuid.UUID, entry_id: uuid.UUID) -> IncomeEntry:
    entry = await session.get(IncomeEntry, entry_id)
    if entry is None or entry.organization_id != organization_id:
        raise IncomeEntryNotFoundError()
    return entry


async def create_income(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: IncomeCreate, *, commit: bool = True
) -> IncomeResponse:
    values = body.model_dump()
    values["currency"] = body.currency or await settings_service.default_currency(session, organization_id)
    entry = IncomeEntry(id=uuid.uuid4(), organization_id=organization_id, created_by=user_id, **values)
    await _check_income(session, entry)
    session.add(entry)
    await session.flush()
    await ledger_postings.sync_income(session, entry, created_by=user_id)
    if commit:
        await session.commit()
        await session.refresh(entry)
    return await _income_out(session, entry)


async def update_income(
    session: AsyncSession, organization_id: uuid.UUID, entry_id: uuid.UUID, body: IncomeUpdate,
    user_id: Optional[uuid.UUID] = None,
) -> IncomeResponse:
    entry = await get_income(session, organization_id, entry_id)
    changes = body.model_dump(exclude_unset=True)
    _require(changes, INCOME_REQUIRED)
    if any(field in changes and changes[field] != getattr(entry, field) for field in INCOME_RECONCILED_FIELDS):
        await bank_transactions.ensure_record_not_reconciled(session, organization_id, "income", entry.id)
    for field, value in changes.items():
        setattr(entry, field, value)
    await _check_income(session, entry)
    await ledger_postings.sync_income(session, entry, created_by=user_id)
    await session.commit()
    await session.refresh(entry)
    return await _income_out(session, entry)


async def delete_income(session: AsyncSession, organization_id: uuid.UUID, entry_id: uuid.UUID) -> None:
    entry = await get_income(session, organization_id, entry_id)
    await bank_transactions.ensure_record_not_reconciled(session, organization_id, "income", entry.id)
    await ledger_postings.remove(session, organization_id, ledger_postings.INCOME, entry.id)
    await session.delete(entry)
    await session.commit()


async def list_income(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    limit: int,
    cursor: Optional[str],
    page: Optional[int] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    income_type: Optional[str] = None,
    investment_id: Optional[uuid.UUID] = None,
) -> tuple[list[IncomeResponse], PageMeta]:
    """Latest received first."""
    query = select(IncomeEntry).where(IncomeEntry.organization_id == organization_id)
    if from_date:
        query = query.where(IncomeEntry.received_on >= from_date)
    if to_date:
        query = query.where(IncomeEntry.received_on <= to_date)
    if income_type:
        query = query.where(IncomeEntry.income_type == income_type)
    if investment_id:
        query = query.where(IncomeEntry.investment_id == investment_id)
    rows, meta = await paginate(
        session, query, IncomeEntry, limit, cursor, order_by=IncomeEntry.received_on, descending=True, page=page
    )
    entries = await ledger_postings.standing_entries(session, organization_id, ledger_postings.INCOME, [row.id for row in rows])
    return [income_response(row, entries.get(row.id, [])) for row in rows], meta
