"""Request and response bodies for banking: money accounts and statement imports (Money plan phase 3)."""
from datetime import date, datetime
from decimal import Decimal
import re
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.common import Money, MoneyIn, MoneyOut
from schemas.finance import LedgerEntryRef
from schemas.payment import PaymentAllocationInput

MoneyAccountKind = Literal["bank", "cash", "card", "gateway"]
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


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


def _clean_ifsc(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip().upper()
    if not stripped:
        return None
    if not _IFSC_RE.match(stripped):
        raise ValueError("IFSC must be 11 characters (e.g. HDFC0001234)")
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
    _validate_ifsc = field_validator("ifsc")(_clean_ifsc)


class MoneyAccountUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    bank_name: Optional[str] = Field(None, max_length=120)
    account_number_last4: Optional[str] = Field(None, max_length=10, description="Last 4 digits only")
    ifsc: Optional[str] = Field(None, max_length=20)
    holder_name: Optional[str] = Field(None, max_length=120)
    opened_on: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)
    is_active: Optional[bool] = None

    _validate_last4 = field_validator("account_number_last4")(_clean_last4)
    _validate_ifsc = field_validator("ifsc")(_clean_ifsc)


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


# --------------------------------------------------------------------------- statement imports


ImportFieldKey = Literal[
    "date", "description", "reference", "debit", "credit", "amount", "dr_cr", "balance", "value_date"
]
DateFormatKey = Literal["DD/MM/YYYY", "DD-MM-YYYY", "DD-Mon-YYYY", "DD/MM/YY", "YYYY-MM-DD"]


class ImportFieldFormat(BaseModel):
    key: ImportFieldKey
    label: str
    required: bool
    description: str


class StatementImportFormat(BaseModel):
    fields: list[ImportFieldFormat]
    date_formats: list[DateFormatKey]
    amount_styles: list[str]
    max_batch_rows: int


class BankImportCreate(BaseModel):
    file_name: str = Field(..., min_length=1, max_length=255)
    mapping: dict[str, Optional[str]]
    date_format: DateFormatKey


class BankImportRowInput(BaseModel):
    row_no: int = Field(..., ge=1)
    values: dict[str, Optional[str]]


class BankImportRowsBatch(BaseModel):
    rows: list[BankImportRowInput] = Field(..., min_length=1, max_length=500)


class ImportProblem(BaseModel):
    severity: Literal["error", "warning", "duplicate"]
    field: str
    issue: str


class BankImportResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    money_account_id: uuid.UUID
    file_name: str
    mapping: Optional[dict]
    date_format: Optional[str]
    status: str
    rows_total: int
    rows_new: int
    rows_duplicate: int
    rows_error: int
    rows_warning: int
    first_date: Optional[date]
    last_date: Optional[date]
    closing_balance: Optional[MoneyOut]
    started_by: uuid.UUID
    created_at: datetime
    imported_at: Optional[datetime]
    warnings: list[str] = Field(default_factory=list)


class BankImportRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    row_no: int
    values: dict
    parsed: Optional[dict]
    problems: list[ImportProblem]
    duplicate_of_id: Optional[uuid.UUID]


class BankImportCheckResponse(BaseModel):
    bank_import: BankImportResponse
    rows: list[BankImportRowResponse]


class BankImportRun(BaseModel):
    skip_errors: bool = False


# --------------------------------------------------------------------------- bank transactions


BankTxnDirection = Literal["in", "out"]
BankTxnStatus = Literal["unreviewed", "categorized", "matched", "transfer", "excluded"]
BankPartyType = Literal["customer", "vendor", "employee"]


class BankTransactionSplitInput(BaseModel):
    ledger_account_id: uuid.UUID
    amount: MoneyIn = Field(..., gt=0)
    memo: Optional[str] = Field(None, max_length=500)
    party_type: Optional[BankPartyType] = None
    party_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    gstin: Optional[str] = Field(None, min_length=15, max_length=15)


class BankTransactionCategorize(BaseModel):
    splits: list[BankTransactionSplitInput] = Field(..., min_length=1, max_length=100)


class BankTransactionExclude(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


class BankTransactionSplitResponse(BaseModel):
    id: uuid.UUID
    line_no: int
    ledger_account_id: uuid.UUID
    ledger_account_code: Optional[str] = None
    ledger_account_name: Optional[str] = None
    amount: MoneyOut
    memo: Optional[str] = None
    party_type: Optional[str] = None
    party_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    gstin: Optional[str] = None


class BankTransactionMatchResponse(BaseModel):
    id: uuid.UUID
    record_type: str
    record_id: uuid.UUID
    amount: MoneyOut
    waiting_for_approval: bool = False
    created_by: uuid.UUID
    created_at: datetime


class BankRuleRef(BaseModel):
    id: uuid.UUID
    name: str
    ledger_account_id: uuid.UUID


class BankTransactionResponse(BaseModel):
    id: uuid.UUID
    money_account_id: uuid.UUID
    money_account_name: Optional[str] = None
    ledger_account_id: Optional[uuid.UUID] = None
    txn_date: date
    value_date: Optional[date] = None
    direction: str
    amount: MoneyOut
    description: str
    reference: Optional[str] = None
    balance_after: Optional[MoneyOut] = None
    import_id: Optional[uuid.UUID] = None
    status: str
    exclude_reason: Optional[str] = None
    rule_id: Optional[uuid.UUID] = None
    rule: Optional[BankRuleRef] = None
    reconciliation_id: Optional[uuid.UUID] = None
    reconciled: bool = False
    version: int
    created_at: datetime
    splits: list[BankTransactionSplitResponse] = Field(default_factory=list)
    matches: list[BankTransactionMatchResponse] = Field(default_factory=list)
    suggestions_count: int = 0
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)


# --------------------------------------------------------------------------- matching & records from a line


BankMatchRecordType = Literal[
    "payment",
    "expense",
    "income",
    "investment",
    "transfer",
    "journal_entry",
    "vendor_payment",
    "statutory_payment",
]


class BankMatchCandidate(BaseModel):
    record_type: BankMatchRecordType
    record_id: uuid.UUID
    label: str
    record_date: date
    amount: MoneyOut
    remaining_amount: MoneyOut
    reference: Optional[str] = None
    current_account_id: Optional[uuid.UUID] = None
    matches_other_account: bool = False
    waiting_for_approval: bool = False
    score: int
    reason: str


class BankMatchSuggestionsResponse(BaseModel):
    data: list[BankMatchCandidate]


class BankTransactionMatchInput(BaseModel):
    record_type: BankMatchRecordType
    record_id: uuid.UUID
    amount: MoneyIn = Field(..., gt=0)


class BankTransactionMatchesUpdate(BaseModel):
    matches: list[BankTransactionMatchInput] = Field(..., min_length=1, max_length=100)


class BankTransactionPaymentCreate(BaseModel):
    client_id: uuid.UUID
    method: Literal["bank_transfer", "upi", "cheque", "card", "gateway", "cash"] = "bank_transfer"
    tds_amount: Optional[Money] = None
    allocations: Optional[list[PaymentAllocationInput]] = None


class BankTransactionExpenseCreate(BaseModel):
    category_id: uuid.UUID
    description: Optional[str] = Field(None, min_length=1, max_length=500)
    vendor_name: Optional[str] = Field(None, max_length=200)
    expense_date: Optional[date] = None
    amount: MoneyIn = Field(..., gt=0)
    tax_amount: MoneyIn = Field(Decimal("0"), ge=0)
    work_unit_id: Optional[uuid.UUID] = None
    org_unit_id: Optional[uuid.UUID] = None
    notes: Optional[str] = Field(None, max_length=5000)


class BankTransactionIncomeCreate(BaseModel):
    investment_id: Optional[uuid.UUID] = None
    income_type: Literal["interest", "returns", "capital_gain", "dividend", "rent", "other"]
    amount: MoneyIn = Field(..., gt=0)
    tax_deducted: MoneyIn = Field(Decimal("0"), ge=0)
    description: Optional[str] = Field(None, max_length=500)


class BankTransactionTransferCreate(BaseModel):
    other_account_id: uuid.UUID
    reference: Optional[str] = Field(None, max_length=120)
    memo: Optional[str] = Field(None, max_length=500)


class BankTransactionVendorPaymentCreate(BaseModel):
    vendor_id: uuid.UUID
    mode: Literal["bank_transfer", "upi", "neft", "rtgs", "imps", "cheque", "cash", "card", "other"] = "bank_transfer"
    reference: Optional[str] = Field(None, max_length=120)
    notes: Optional[str] = None
    allocations: list[dict] = Field(default_factory=list)


class BankTransactionStatutoryPaymentCreate(BaseModel):
    kind: Literal["tds", "pf", "esi", "pt", "gst"]
    tds_section: Optional[str] = Field(None, max_length=30)
    period_month: str = Field(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    challan_no: Optional[str] = Field(None, max_length=60)
    bsr_code: Optional[str] = Field(None, max_length=20)
    amount: MoneyIn = Field(..., gt=0)
    interest: MoneyIn = Field(Decimal("0.00"), ge=0)
    late_fee: MoneyIn = Field(Decimal("0.00"), ge=0)
    notes: Optional[str] = None


# --------------------------------------------------------------------------- transfers


class MoneyTransferCreate(BaseModel):
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    transfer_date: date
    amount: MoneyIn = Field(..., gt=0)
    reference: Optional[str] = Field(None, max_length=120)
    memo: Optional[str] = Field(None, max_length=500)


class MoneyTransferUpdate(BaseModel):
    from_account_id: Optional[uuid.UUID] = None
    to_account_id: Optional[uuid.UUID] = None
    transfer_date: Optional[date] = None
    amount: Optional[MoneyIn] = Field(None, gt=0)
    reference: Optional[str] = Field(None, max_length=120)
    memo: Optional[str] = Field(None, max_length=500)


class MoneyTransferResponse(BaseModel):
    id: uuid.UUID
    from_account_id: uuid.UUID
    from_account_name: Optional[str] = None
    to_account_id: uuid.UUID
    to_account_name: Optional[str] = None
    transfer_date: date
    amount: MoneyOut
    reference: Optional[str] = None
    memo: Optional[str] = None
    created_by: uuid.UUID
    version: int
    created_at: datetime
    ledger_entries: list[LedgerEntryRef] = Field(default_factory=list)


# --------------------------------------------------------------------------- rules


class BankRuleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    money_account_id: Optional[uuid.UUID] = None
    direction: Optional[BankTxnDirection] = None
    text_contains: str = Field(..., min_length=1, max_length=120)
    amount_min: Optional[MoneyIn] = Field(None, ge=0)
    amount_max: Optional[MoneyIn] = Field(None, ge=0)
    priority: int = Field(100, ge=0, le=10000)
    ledger_account_id: uuid.UUID
    party_type: Optional[BankPartyType] = None
    party_id: Optional[uuid.UUID] = None
    memo: Optional[str] = Field(None, max_length=500)
    apply_automatically: bool = False
    is_active: bool = True


class BankRuleUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    money_account_id: Optional[uuid.UUID] = None
    direction: Optional[BankTxnDirection] = None
    text_contains: Optional[str] = Field(None, min_length=1, max_length=120)
    amount_min: Optional[MoneyIn] = Field(None, ge=0)
    amount_max: Optional[MoneyIn] = Field(None, ge=0)
    priority: Optional[int] = Field(None, ge=0, le=10000)
    ledger_account_id: Optional[uuid.UUID] = None
    party_type: Optional[BankPartyType] = None
    party_id: Optional[uuid.UUID] = None
    memo: Optional[str] = Field(None, max_length=500)
    apply_automatically: Optional[bool] = None
    is_active: Optional[bool] = None


class BankRuleResponse(BaseModel):
    id: uuid.UUID
    name: str
    money_account_id: Optional[uuid.UUID] = None
    direction: Optional[str] = None
    text_contains: str
    amount_min: Optional[MoneyOut] = None
    amount_max: Optional[MoneyOut] = None
    priority: int
    ledger_account_id: uuid.UUID
    ledger_account_code: Optional[str] = None
    ledger_account_name: Optional[str] = None
    party_type: Optional[str] = None
    party_id: Optional[uuid.UUID] = None
    memo: Optional[str] = None
    apply_automatically: bool
    is_active: bool
    times_used: int
    created_at: datetime


class BankRuleList(BaseModel):
    data: list[BankRuleResponse]


class BankRuleApplyRequest(BaseModel):
    account_id: Optional[uuid.UUID] = None


class BankRuleSkipped(BaseModel):
    rule_id: uuid.UUID
    rule_name: str
    transaction_id: Optional[uuid.UUID] = None
    reason: str


class BankRuleApplyResponse(BaseModel):
    matched: int = 0
    suggested: int = 0
    categorized: int = 0
    skipped: list[BankRuleSkipped] = Field(default_factory=list)


# --------------------------------------------------------------------------- matches lookup


class RecordStatementMatch(BaseModel):
    bank_transaction_id: uuid.UUID
    money_account_id: uuid.UUID
    money_account_name: Optional[str] = None
    txn_date: date
    direction: str
    amount: MoneyOut
    matched_amount: MoneyOut
    description: str
    reconciled: bool = False
    reconciliation_id: Optional[uuid.UUID] = None


class RecordMatchesResponse(BaseModel):
    data: list[RecordStatementMatch]


# --------------------------------------------------------------------------- reconciliations


class ReconciliationCreate(BaseModel):
    statement_date: date
    statement_balance: MoneyIn


class ReconciliationUndo(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


class ReconciliationBankOnlyItem(BaseModel):
    bank_transaction_id: uuid.UUID
    txn_date: date
    direction: str
    amount: MoneyOut
    description: str
    reference: Optional[str] = None
    status: str
    reason: str
    record_type: Optional[str] = None
    record_id: Optional[uuid.UUID] = None
    record_date: Optional[date] = None


class ReconciliationBooksOnlyItem(BaseModel):
    entry_id: uuid.UUID
    entry_no: str
    entry_date: date
    source_type: str
    source_id: Optional[uuid.UUID] = None
    memo: Optional[str] = None
    debit: MoneyOut
    credit: MoneyOut
    amount: MoneyOut = Field(description="Signed effect on the account balance in its normal direction")


class ReconciliationSummary(BaseModel):
    id: uuid.UUID
    money_account_id: uuid.UUID
    money_account_name: Optional[str] = None
    statement_date: date
    statement_balance: MoneyOut
    books_balance: MoneyOut
    uncleared_total: MoneyOut
    status: str
    finished_by: Optional[uuid.UUID] = None
    finished_at: Optional[datetime] = None
    undone_by: Optional[uuid.UUID] = None
    undone_at: Optional[datetime] = None
    undo_reason: Optional[str] = None
    created_at: datetime


class ReconciliationResponse(ReconciliationSummary):
    bank_only: list[ReconciliationBankOnlyItem] = Field(default_factory=list)
    books_only: list[ReconciliationBooksOnlyItem] = Field(default_factory=list)
    adjusted_books_balance: MoneyOut = Decimal("0")
    difference: MoneyOut = Decimal("0")
    can_finish: bool = False
    is_latest_finished: bool = False


class ReconciliationList(BaseModel):
    data: list[ReconciliationSummary]
