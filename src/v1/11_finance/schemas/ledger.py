"""Request and response bodies for the ledger: accounts, journal entries, periods, reports, opening balances."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.common import MoneyIn, MoneyOut

AccountType = Literal["asset", "liability", "equity", "income", "expense"]
PartyType = Literal["customer", "vendor", "employee"]
SubType = Literal[
    "bank", "cash", "card", "gateway", "receivable", "payable", "tax", "advance", "prepaid", "investment", "fixed_asset",
    "contra_asset", "deferred_income", "loan", "capital", "retained_earnings", "opening_balance", "income", "expense",
]


# --------------------------------------------------------------------------- accounts


class AccountCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=20, pattern="^[A-Za-z0-9._-]+$")
    name: str = Field(..., min_length=1, max_length=120)
    account_type: AccountType
    sub_type: Optional[SubType] = Field(None, description="Taken from the parent when not given")
    parent_id: Optional[uuid.UUID] = None
    description: Optional[str] = Field(None, max_length=500)
    gstin: Optional[str] = Field(None, min_length=15, max_length=15)
    tds_section: Optional[str] = Field(None, max_length=10)


class AccountUpdate(BaseModel):
    """Only the fields sent change. A system account may only be renamed, described and given a GSTIN / TDS section."""

    code: Optional[str] = Field(None, min_length=1, max_length=20, pattern="^[A-Za-z0-9._-]+$")
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    account_type: Optional[AccountType] = None
    sub_type: Optional[SubType] = None
    parent_id: Optional[uuid.UUID] = None
    description: Optional[str] = Field(None, max_length=500)
    gstin: Optional[str] = Field(None, min_length=15, max_length=15)
    tds_section: Optional[str] = Field(None, max_length=10)
    is_active: Optional[bool] = None


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: Optional[str]
    account_type: str
    sub_type: Optional[str]
    parent_id: Optional[uuid.UUID]
    system_key: Optional[str]
    is_system: bool
    is_active: bool
    gstin: Optional[str]
    tds_section: Optional[str]
    debit_total: MoneyOut = Decimal("0")
    credit_total: MoneyOut = Decimal("0")
    balance: MoneyOut = Field(Decimal("0"), description="In the account's normal direction (debit for assets and expenses)")


class AccountRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    account_type: str
    sub_type: Optional[str] = None


class AccountList(BaseModel):
    data: list[AccountResponse]


class MoneyAccountList(BaseModel):
    """The bank, cash, card and gateway accounts money can be paid from or received into."""

    data: list[AccountRef]
    default_account_id: uuid.UUID


# --------------------------------------------------------------------------- journal entries


class Dimensions(BaseModel):
    party_type: Optional[PartyType] = None
    party_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    vertical_id: Optional[uuid.UUID] = None
    offering_id: Optional[uuid.UUID] = None
    subscription_id: Optional[uuid.UUID] = None
    gstin: Optional[str] = Field(None, min_length=15, max_length=15)

    def dimensions(self) -> dict:
        return self.model_dump(include=set(Dimensions.model_fields), exclude_none=True)


class _Amounts(BaseModel):
    debit: MoneyIn = Field(Decimal("0"), ge=0)
    credit: MoneyIn = Field(Decimal("0"), ge=0)
    memo: Optional[str] = Field(None, max_length=500)

    @model_validator(mode="after")
    def _one_side(self):
        if (self.debit > 0) == (self.credit > 0):
            raise ValueError("give either a debit or a credit")
        return self


class ManualLine(_Amounts, Dimensions):
    account_id: uuid.UUID


class ManualEntryCreate(BaseModel):
    entry_date: date
    memo: str = Field(..., min_length=1, max_length=500, description="Why the entry is made")
    lines: list[ManualLine] = Field(..., min_length=2, max_length=200)


class EntryReversalCreate(BaseModel):
    memo: Optional[str] = Field(None, max_length=500)


class EntryRejection(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


class JournalLineResponse(BaseModel):
    line_no: int
    account: AccountRef
    debit: MoneyOut
    credit: MoneyOut
    memo: Optional[str]
    party_type: Optional[str] = None
    party_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    vertical_id: Optional[uuid.UUID] = None
    offering_id: Optional[uuid.UUID] = None
    subscription_id: Optional[uuid.UUID] = None
    gstin: Optional[str] = None


class JournalEntrySummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    entry_no: Optional[str]  # none while pending, and for a rejected one
    entry_date: date
    source_service: str
    source_type: str
    source_id: Optional[uuid.UUID]
    source_event: str
    memo: Optional[str]
    currency: str
    total: MoneyOut
    status: str
    reversal_of_id: Optional[uuid.UUID]
    reversed_by_id: Optional[uuid.UUID]
    created_by: Optional[uuid.UUID]
    created_at: datetime
    approved_by: Optional[uuid.UUID] = None
    rejected_by: Optional[uuid.UUID] = None
    reject_reason: Optional[str] = None
    decided_at: Optional[datetime] = None


class JournalEntryResponse(JournalEntrySummary):
    period_id: uuid.UUID
    lines: list[JournalLineResponse]


# --------------------------------------------------------------------------- internal postings


class PostingLine(_Amounts, Dimensions):
    account_code: Optional[str] = Field(None, max_length=20, description="The account's code in the organization's chart")
    system_key: Optional[str] = Field(None, max_length=40, description="A template account's key, e.g. salary_payable")

    @model_validator(mode="after")
    def _one_account(self):
        if (self.account_code is None) == (self.system_key is None):
            raise ValueError("give either account_code or system_key")
        return self


class _SourceKey(BaseModel):
    organization_id: uuid.UUID
    source_service: str = Field(..., min_length=1, max_length=30, pattern="^[a-z][a-z0-9_]*$")
    source_type: str = Field(..., min_length=1, max_length=40, pattern="^[a-z][a-z0-9_.]*$")
    source_id: uuid.UUID
    source_event: str = Field(..., min_length=1, max_length=60, pattern="^[a-z0-9][a-z0-9_.:-]*$")
    created_by: Optional[uuid.UUID] = None


class PostingCreate(_SourceKey):
    entry_date: date
    memo: Optional[str] = Field(None, max_length=500)
    lines: list[PostingLine] = Field(..., min_length=2, max_length=500)


class PostingReversalCreate(_SourceKey):
    memo: Optional[str] = Field(None, max_length=500)


# --------------------------------------------------------------------------- reports


class AccountTransaction(BaseModel):
    entry_id: uuid.UUID
    entry_no: str
    entry_date: date
    memo: Optional[str]
    line_memo: Optional[str]
    source_type: str
    source_id: Optional[uuid.UUID]
    debit: MoneyOut
    credit: MoneyOut
    balance: MoneyOut


class AccountTransactions(BaseModel):
    account: AccountRef
    from_date: Optional[date]
    to_date: Optional[date]
    opening_balance: MoneyOut
    closing_balance: MoneyOut
    data: list[AccountTransaction]


class TrialBalanceRow(BaseModel):
    account: AccountRef
    debit: MoneyOut = Field(description="Balance on the debit side")
    credit: MoneyOut = Field(description="Balance on the credit side")


class TrialBalance(BaseModel):
    as_of: date
    data: list[TrialBalanceRow]
    total_debit: MoneyOut
    total_credit: MoneyOut


# --------------------------------------------------------------------------- periods


class PeriodResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    fiscal_year: str
    starts_on: date
    ends_on: date
    status: str
    closed_at: Optional[datetime]
    closed_by: Optional[uuid.UUID]
    reopen_reason: Optional[str]
    reopened_at: Optional[datetime]
    reopened_by: Optional[uuid.UUID]


class PeriodList(BaseModel):
    data: list[PeriodResponse]


class BooksLockChangeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    old_locked_through: Optional[date]
    new_locked_through: Optional[date]
    reason: Optional[str]
    changed_by: uuid.UUID
    changed_at: datetime


class BooksLockResponse(BaseModel):
    locked_through: Optional[date]
    history: list[BooksLockChangeResponse]  # newest first


class BooksLockUpdate(BaseModel):
    locked_through: Optional[date] = Field(..., description="Locked up to and including this day; null removes the lock")
    reason: Optional[str] = Field(None, max_length=500, description="Required to move the date back or remove it")


class BooksStartResponse(BaseModel):
    start_date: Optional[date]
    history_payments: int = Field(description="Payments dated before the start date: kept for their project, not in the books")
    history_expenses: int


class BooksStartUpdate(BaseModel):
    start_date: Optional[date] = Field(
        ..., description="The day the books begin (today or earlier); null removes it, only while nothing is kept as history"
    )


class PeriodUpdate(BaseModel):
    status: Literal["open", "closed"]
    reason: Optional[str] = Field(None, min_length=3, max_length=500, description="Required to open a closed month")

    @model_validator(mode="after")
    def _reason_to_reopen(self):
        if self.status == "open" and not (self.reason and self.reason.strip()):
            raise ValueError("give a reason to open a closed month")
        return self


# --------------------------------------------------------------------------- opening balances


class OpeningLine(BaseModel):
    account_id: uuid.UUID
    debit: MoneyIn = Field(Decimal("0"), ge=0)
    credit: MoneyIn = Field(Decimal("0"), ge=0)

    @model_validator(mode="after")
    def _one_side(self):
        if self.debit > 0 and self.credit > 0:
            raise ValueError("give either a debit or a credit")
        return self


class OpeningBalancesUpdate(BaseModel):
    as_of: date = Field(description="The day the balances are for; usually the day before the books start")
    lines: list[OpeningLine] = Field(default_factory=list, max_length=1000, description="Empty clears the opening balances")


class OpeningBalanceRow(BaseModel):
    account: AccountRef
    debit: MoneyOut
    credit: MoneyOut


class OpeningBalances(BaseModel):
    as_of: Optional[date]
    entry: Optional[JournalEntrySummary]
    data: list[OpeningBalanceRow]
    balancing_amount: MoneyOut = Field(
        Decimal("0"), description="What went to 'Opening balance adjustments' to make debits equal credits (+ debit, - credit)"
    )
