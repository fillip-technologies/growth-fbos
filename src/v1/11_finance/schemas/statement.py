"""Schemas for customer statements of account (screen and PDF)."""
from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, Field

from schemas.common import MoneyOut

StatementLineType = Literal[
    "invoice",
    "debit_note",
    "credit_note",
    "payment",
    "refund",
    "write_off",
    "tds",
]


class StatementCustomerRef(BaseModel):
    id: uuid.UUID
    code: Optional[str] = None
    name: str
    legal_name: Optional[str] = None
    gstin: Optional[str] = None


class StatementLine(BaseModel):
    date: date
    type: StatementLineType
    reference: Optional[str] = None
    description: str
    document_id: Optional[uuid.UUID] = None
    debit: MoneyOut
    credit: MoneyOut
    balance: MoneyOut


class StatementAgingBucket(BaseModel):
    key: Literal["current", "1_30", "31_60", "61_90", "90_plus"]
    label: str
    count: int
    amount: MoneyOut


class CustomerStatement(BaseModel):
    customer: StatementCustomerRef
    currency: str
    available_currencies: list[str] = Field(default_factory=list)
    from_date: date
    to_date: date
    opening_balance: MoneyOut
    total_debits: MoneyOut
    total_credits: MoneyOut
    closing_balance: MoneyOut
    lines: list[StatementLine] = Field(default_factory=list)
    aging: list[StatementAgingBucket] = Field(default_factory=list)
    aging_total: MoneyOut
    # Difference between open-invoice ageing and closing balance (advance payments / unapplied credits).
    unapplied_credits: MoneyOut
