"""Schemas for financial statements (profit and loss, balance sheet)."""
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Optional
import uuid

from pydantic import BaseModel, Field, PlainSerializer

from schemas.common import MoneyOut

PercentOut = Annotated[Decimal, PlainSerializer(lambda v: f"{v:.2f}", return_type=str)]
CompareMode = Literal["previous_period", "previous_year", "none"]


class OtherCurrencyRow(BaseModel):
    currency: str
    debit: MoneyOut
    credit: MoneyOut
    net: MoneyOut


class StatementRow(BaseModel):
    account_id: Optional[uuid.UUID] = None
    code: Optional[str] = None
    name: str
    account_type: str
    sub_type: Optional[str] = None
    is_computed: bool = False
    amount: MoneyOut
    compare_amount: Optional[MoneyOut] = None
    change: Optional[MoneyOut] = None
    change_percent: Optional[PercentOut] = None


class StatementSection(BaseModel):
    key: str
    label: str
    rows: list[StatementRow] = Field(default_factory=list)
    total: MoneyOut
    compare_total: Optional[MoneyOut] = None
    change: Optional[MoneyOut] = None


class ProfitAndLoss(BaseModel):
    currency: str
    from_date: date
    to_date: date
    compare: CompareMode
    compare_from: Optional[date] = None
    compare_to: Optional[date] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    income: StatementSection
    cost_of_sales: Optional[StatementSection] = None
    has_cost_of_sales: bool = False
    gross_profit: MoneyOut
    compare_gross_profit: Optional[MoneyOut] = None
    gross_profit_change: Optional[MoneyOut] = None
    expenses: StatementSection
    net_profit: MoneyOut
    compare_net_profit: Optional[MoneyOut] = None
    net_profit_change: Optional[MoneyOut] = None
    other_currencies: list[OtherCurrencyRow] = Field(default_factory=list)


class BalanceSheet(BaseModel):
    currency: str
    fiscal_year_start: date
    as_of: date
    compare_as_of: Optional[date] = None
    assets: StatementSection
    liabilities: StatementSection
    equity: StatementSection
    current_year_profit: MoneyOut
    compare_current_year_profit: Optional[MoneyOut] = None
    prior_years_earnings: MoneyOut
    total_liabilities_and_equity: MoneyOut
    compare_total_liabilities_and_equity: Optional[MoneyOut] = None
    difference: MoneyOut
    is_balanced: bool
    other_currencies: list[OtherCurrencyRow] = Field(default_factory=list)


class CashFlow(BaseModel):
    currency: str
    from_date: date
    to_date: date
    compare: CompareMode
    compare_from: Optional[date] = None
    compare_to: Optional[date] = None
    operating: StatementSection
    investing: StatementSection
    financing: StatementSection
    opening_cash: MoneyOut
    closing_cash: MoneyOut
    net_change: MoneyOut
    compare_opening_cash: Optional[MoneyOut] = None
    compare_closing_cash: Optional[MoneyOut] = None
    compare_net_change: Optional[MoneyOut] = None
