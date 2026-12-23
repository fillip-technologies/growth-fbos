import uuid
from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


class BudgetScope(BaseModel):
    unit_id: Optional[uuid.UUID] = None
    vertical_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None

    @model_validator(mode="after")
    def _sync_project(self) -> "BudgetScope":
        if self.project_id is not None and self.work_unit_id is not None and self.project_id != self.work_unit_id:
            raise ValueError("project_id and work_unit_id must match when both are provided")
        resolved = self.project_id if self.project_id is not None else self.work_unit_id
        self.project_id = resolved
        self.work_unit_id = resolved
        return self


class FiscalYearRef(BaseModel):
    id: uuid.UUID
    code: str


class BudgetCreate(BaseModel):
    fiscal_year_id: uuid.UUID
    code: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=255)
    currency: str = Field(min_length=3, max_length=3, pattern="^[A-Z]{3}$")
    scope: BudgetScope = Field(default_factory=BudgetScope)


class BudgetUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    currency: Optional[str] = Field(None, min_length=3, max_length=3, pattern="^[A-Z]{3}$")
    scope: Optional[BudgetScope] = None


# A line's actual is what these ledger accounts moved for the budget's scope in its fiscal year.
LedgerAccountIds = Optional[list[uuid.UUID]]
_ACCOUNTS = "Ledger accounts whose movements are the line's actual (expense for a cost line, income for a revenue line)"


class BudgetLineCreate(BaseModel):
    category: str = Field(min_length=1, max_length=100)
    description: Optional[str] = None
    planned_amount: float = Field(ge=0)
    ledger_account_ids: LedgerAccountIds = Field(None, max_length=50, description=_ACCOUNTS)


class BudgetLineUpdate(BaseModel):
    """`ledger_account_ids` alone may change in any state: it says where the actual comes from, not the plan."""

    category: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = None
    planned_amount: Optional[float] = Field(None, ge=0)
    ledger_account_ids: LedgerAccountIds = Field(None, max_length=50, description=_ACCOUNTS + "; [] clears them")


class BudgetLineResponse(BaseModel):
    id: uuid.UUID
    category: str
    description: Optional[str] = None
    planned_amount: float
    approved_amount: float
    allocated_amount: float
    actual_amount: float
    ledger_account_ids: list[uuid.UUID] = Field(default_factory=list)
    # "books": the accounts above, from Money; "recorded": actuals recorded before budgets read the books.
    actual_source: Literal["books", "recorded"] = "recorded"


class BudgetTotals(BaseModel):
    planned: float
    approved: float
    actual: float


class BudgetResponse(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    fiscal_year: FiscalYearRef
    scope: BudgetScope
    currency: str
    revision_no: int
    status: str  # draft | pending_approval | approved | rejected
    approval_request_id: Optional[uuid.UUID] = None
    lines: list[BudgetLineResponse]
    totals: BudgetTotals
    # Some lines read the books and Money could not be reached: their actual shows 0 for now.
    books_unavailable: bool = False


class BudgetTarget(BaseModel):
    type: Literal["initiative"]
    id: uuid.UUID


class BudgetAllocationCreate(BaseModel):
    target: BudgetTarget
    amount: float = Field(gt=0)


class BudgetAllocationResponse(BaseModel):
    id: uuid.UUID
    budget_line_id: uuid.UUID
    target: BudgetTarget
    amount: float


class BudgetActualResponse(BaseModel):
    id: uuid.UUID
    budget_line_id: uuid.UUID
    amount: float
    occurred_on: date
    source_type: str
    source_event_id: Optional[uuid.UUID] = None


class VarianceLine(BaseModel):
    budget_line_id: uuid.UUID
    category: str
    planned: float
    approved: float
    actual: float
    # Promised but not yet spent: confirmed bookings from `as_of` on initiatives this line funds, at cost rates.
    committed: float
    available: float  # approved - actual - committed
    variance_abs: float  # actual - approved (positive: over budget)
    variance_pct: Optional[float] = None
    last_year_actual: Optional[float] = None  # same accounts (else category), same scope, previous fiscal year


class VarianceResponse(BaseModel):
    budget_id: uuid.UUID
    currency: str
    as_of: date
    # Bookings whose resource has no cost rate can't be priced; they are left out of `committed`.
    unpriced_bookings: int
    lines: list[VarianceLine]
    totals: VarianceLine
    books_unavailable: bool = False


# --- Summary: every budget of a fiscal year, for the console's insights ---------------


class BudgetSummaryRow(BaseModel):
    budget_id: uuid.UUID
    code: str
    name: str
    status: str
    scope_unit_id: Optional[uuid.UUID] = None
    scope_vertical_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    currency: str
    planned: float
    approved: float
    actual: float


class BudgetCategoryRow(BaseModel):
    category: str
    planned: float
    approved: float
    actual: float


class BudgetMonth(BaseModel):
    month: str  # YYYY-MM
    actual: float


class BudgetSummaryResponse(BaseModel):
    fiscal_year_id: uuid.UUID
    fiscal_year_code: str
    start_date: date
    end_date: date
    currency: str  # the one most budgets use; `mixed_currencies` when some use another
    mixed_currencies: bool
    planned: float
    approved: float
    actual: float
    budgets: list[BudgetSummaryRow]  # most spent first
    by_category: list[BudgetCategoryRow]  # most spent first
    actual_by_month: list[BudgetMonth]  # every month of the year, in order
    books_unavailable: bool = False
