"""The organization's finance settings; without a row every setting is at its default."""
import uuid
from decimal import Decimal
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from models.finance import FinanceSettings
from schemas.finance import SettingsResponse, SettingsUpdate
from services import chart_of_accounts

DEFAULT_CURRENCY = "INR"


async def load(session: AsyncSession, organization_id: uuid.UUID) -> Optional[FinanceSettings]:
    return await session.get(FinanceSettings, organization_id)


async def read(session: AsyncSession, organization_id: uuid.UUID) -> SettingsResponse:
    row = await load(session, organization_id)
    if row is None:
        return SettingsResponse(expense_approval_threshold=None, bill_approval_threshold=None, default_currency=DEFAULT_CURRENCY)
    return SettingsResponse(
        expense_approval_threshold=row.expense_approval_threshold,
        bill_approval_threshold=row.bill_approval_threshold,
        default_currency=row.default_currency,
        default_money_account_id=row.default_money_account_id,
        payroll_money_account_id=row.payroll_money_account_id,
        journal_approval_required=row.journal_approval_required,
        auto_depreciation=row.auto_depreciation,
        recognise_advance_billing_monthly=row.recognise_advance_billing_monthly,
    )


async def approval_threshold(session: AsyncSession, organization_id: uuid.UUID) -> Optional[Decimal]:
    row = await load(session, organization_id)
    return row.expense_approval_threshold if row else None


async def bill_approval_threshold(session: AsyncSession, organization_id: uuid.UUID) -> Optional[Decimal]:
    row = await load(session, organization_id)
    return row.bill_approval_threshold if row else None


async def journal_approval_required(session: AsyncSession, organization_id: uuid.UUID) -> bool:
    row = await load(session, organization_id)
    return bool(row and row.journal_approval_required)


async def default_money_account_id(session: AsyncSession, organization_id: uuid.UUID) -> Optional[uuid.UUID]:
    row = await load(session, organization_id)
    return row.default_money_account_id if row else None


async def payroll_money_account_id(session: AsyncSession, organization_id: uuid.UUID) -> Optional[uuid.UUID]:
    row = await load(session, organization_id)
    if row is None:
        return None
    return row.payroll_money_account_id or row.default_money_account_id


async def default_currency(session: AsyncSession, organization_id: uuid.UUID) -> str:
    row = await load(session, organization_id)
    return row.default_currency if row else DEFAULT_CURRENCY


async def update(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID, body: SettingsUpdate
) -> SettingsResponse:
    row = await load(session, organization_id)
    if row is None:
        row = FinanceSettings(organization_id=organization_id, default_currency=DEFAULT_CURRENCY)
        session.add(row)
    changes = body.model_dump(exclude_unset=True)
    if "expense_approval_threshold" in changes:
        row.expense_approval_threshold = changes["expense_approval_threshold"]
    if "bill_approval_threshold" in changes:
        row.bill_approval_threshold = changes["bill_approval_threshold"]
    if changes.get("default_currency"):
        row.default_currency = changes["default_currency"]
    if changes.get("journal_approval_required") is not None:
        row.journal_approval_required = changes["journal_approval_required"]
    if changes.get("auto_depreciation") is not None:
        row.auto_depreciation = changes["auto_depreciation"]
    if changes.get("recognise_advance_billing_monthly") is not None:
        row.recognise_advance_billing_monthly = changes["recognise_advance_billing_monthly"]
    if "default_money_account_id" in changes:
        account_id = changes["default_money_account_id"]
        if account_id is not None:
            await chart_of_accounts.money_account(session, organization_id, account_id, "default_money_account_id")
        row.default_money_account_id = account_id
    if "payroll_money_account_id" in changes:
        account_id = changes["payroll_money_account_id"]
        if account_id is not None:
            await chart_of_accounts.money_account(session, organization_id, account_id, "payroll_money_account_id")
        row.payroll_money_account_id = account_id
    row.updated_by = user_id
    await session.commit()
    return await read(session, organization_id)
