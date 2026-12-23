"""Schemas for the Money dashboard (one call, permission-scoped tiles)."""
from datetime import date
from typing import Optional
import uuid

from pydantic import BaseModel, Field

from schemas.common import MoneyOut


class CashAccountRow(BaseModel):
    account_id: uuid.UUID
    code: str
    name: str
    sub_type: Optional[str] = None
    balance: MoneyOut


class CashTile(BaseModel):
    currency: str
    total: MoneyOut
    accounts: list[CashAccountRow] = Field(default_factory=list)


class MoneyInOutMonth(BaseModel):
    month: str  # YYYY-MM
    money_in: MoneyOut
    money_out: MoneyOut
    net: MoneyOut


class MoneyInOutTile(BaseModel):
    currency: str
    months: list[MoneyInOutMonth] = Field(default_factory=list)


class TopCustomerRow(BaseModel):
    client_id: uuid.UUID
    name: str
    balance: MoneyOut


class ReceivablesTile(BaseModel):
    currency: str
    mixed_currencies: bool = False
    outstanding: MoneyOut
    overdue: MoneyOut
    top_customers: list[TopCustomerRow] = Field(default_factory=list)


class PayablesTile(BaseModel):
    currency: str
    mixed_currencies: bool = False
    outstanding: MoneyOut
    overdue: MoneyOut
    due_in_7_days: MoneyOut


class ProfitTile(BaseModel):
    currency: str
    fiscal_year_start: date
    month_start: date
    ytd_income: MoneyOut
    ytd_expenses: MoneyOut
    ytd_net_profit: MoneyOut
    month_income: MoneyOut
    month_expenses: MoneyOut
    month_net_profit: MoneyOut


class MrrOtherCurrencyRow(BaseModel):
    currency: str
    mrr: MoneyOut
    arr: MoneyOut
    active_count: int


class MrrTile(BaseModel):
    currency: str
    mrr: MoneyOut
    arr: MoneyOut
    active_count: int
    other_currencies: list[MrrOtherCurrencyRow] = Field(default_factory=list)


class MoneyDashboard(BaseModel):
    as_of: date
    currency: str
    cash: Optional[CashTile] = None
    money_in_out: Optional[MoneyInOutTile] = None
    receivables: Optional[ReceivablesTile] = None
    payables: Optional[PayablesTile] = None
    profit: Optional[ProfitTile] = None
    mrr: Optional[MrrTile] = None
    to_review: Optional[int] = None
