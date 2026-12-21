"""Request and response bodies for banking: money accounts and statement imports (Money plan phase 3)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.common import MoneyOut

MoneyAccountKind = Literal["bank", "cash", "card", "gateway"]


# --------------------------------------------------------------------------- money accounts


def _clean_last4(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) != 4 or not stripped.isdigit():
        raise ValueError("enter only the last 4 digits of the account number")
    return stripped


class MoneyAccountCreate(BaseModel):
    kind: MoneyAccountKind
    name: str = Field(..., min_length=1, max_length=120)
    code: Optional[str] = Field(None, min_length=1, max_length=20, pattern="^[A-Za-z0-9._-]+$")
    bank_name: Optional[str] = Field(None, max_length=120)
    account_number_last4: Optional[str] = Field(None, max_length=10, description="Last 4 digits only")
    ifsc: Optional[str] = Field(None, max_length=20)
    holder_name: Optional[str] = Field(None, max_length=120)
    opened_on: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)

    _validate_last4 = field_validator("account_number_last4")(_clean_last4)


class MoneyAccountUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    bank_name: Optional[str] = Field(None, max_length=120)
    account_number_last4: Optional[str] = Field(None, max_length=10, description="Last 4 digits only")
    ifsc: Optional[str] = Field(None, max_length=20)
    holder_name: Optional[str] = Field(None, max_length=120)
    statement_mapping: Optional[dict] = None
    opened_on: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)
    is_active: Optional[bool] = None

    _validate_last4 = field_validator("account_number_last4")(_clean_last4)


class MoneyAccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ledger_account_id: uuid.UUID
    code: str
    name: str
    kind: str
    is_system: bool
    is_active: bool
    bank_name: Optional[str]
    account_number_last4: Optional[str]
    ifsc: Optional[str]
    holder_name: Optional[str]
    statement_mapping: Optional[dict]
    opened_on: Optional[date]
    notes: Optional[str]
    version: int
    books_balance: MoneyOut = Decimal("0")
    last_statement_date: Optional[date] = None
    last_statement_balance: Optional[MoneyOut] = None
    unreviewed_count: int = 0
    last_reconciled_date: Optional[date] = None
    last_reconciled_balance: Optional[MoneyOut] = None


class MoneyAccountDetailsList(BaseModel):
    data: list[MoneyAccountResponse]

