"""Summaries of a resource for an organization: counts and money, as dashboards need them.

Every amount is the plain sum of the records' own amounts in `currency`, the currency most of
them use; `mixed_currencies` says when some records use another one and were added as they are.
"""
import uuid
from datetime import date
from typing import List, Optional

from pydantic import BaseModel

from schemas.common import Money


class CountBucket(BaseModel):
    key: str
    count: int


class MonthAmount(BaseModel):
    month: str  # YYYY-MM
    count: int
    amount: Money


class InvoiceStatusRow(BaseModel):
    status: str
    count: int
    total: Money
    balance: Money


class AgingBucket(BaseModel):
    key: str  # current, 1_30, 31_60, 61_90, 90_plus
    count: int
    amount: Money


class ClientBalance(BaseModel):
    client_id: uuid.UUID
    name: Optional[str] = None
    balance: Money


class InvoiceSummary(BaseModel):
    currency: str
    mixed_currencies: bool
    as_of: date
    by_status: List[InvoiceStatusRow]
    outstanding: Money
    overdue: Money
    aging: List[AgingBucket]
    invoiced_by_month: List[MonthAmount]
    top_balances: List[ClientBalance]


class PaymentSummary(BaseModel):
    currency: str
    mixed_currencies: bool
    collected_by_month: List[MonthAmount]
    by_method: List[CountBucket]
    collected: Money  # confirmed payments in the window
