"""Expense file import: the shapes shared with the payment import (job, batches, run, format) are reused as they are."""
from datetime import date
from typing import Literal, Optional
import uuid

from pydantic import BaseModel

from schemas.payment_import import (  # noqa: F401
    ColumnFormat,
    PaymentImportCreate as ExpenseImportCreate,
    PaymentImportFormat as ExpenseImportFormat,
    PaymentImportResponse as ExpenseImportResponse,
    PaymentImportRowInput as ExpenseImportRowInput,
    PaymentImportRowsBatch as ExpenseImportRowsBatch,
    PaymentImportRun as ExpenseImportRun,
    RowProblem,
)


class ExpenseImportRowResponse(BaseModel):
    row_no: int
    reference: Optional[str] = None
    project_code: Optional[str] = None
    project_id: Optional[uuid.UUID] = None
    project_name: Optional[str] = None
    # When the project is only in the projects import of the same file so far: the line of its row there (project_id is empty).
    project_in_file_row: Optional[int] = None
    expense_date: Optional[date] = None
    # Decimal strings with two places ("150000.00"); the amount is before GST.
    amount: Optional[str] = None
    gst: Optional[str] = None
    category_code: Optional[str] = None
    category_name: Optional[str] = None
    before_books_start: bool = False
    action: Literal["create", "skip", "error"]
    errors: list[RowProblem]
    warnings: list[RowProblem]
    outcome: Optional[Literal["created", "skipped"]] = None
    skip_reason: Optional[str] = None
    # The expense made by this row, or (for a skipped row) the expense that already has its reference.
    expense_id: Optional[uuid.UUID] = None


class ExpenseImportCheckResponse(BaseModel):
    expense_import: ExpenseImportResponse
    rows: list[ExpenseImportRowResponse]


class ExpenseImportRowsPage(BaseModel):
    data: list[ExpenseImportRowResponse]
    next_after_row: Optional[int] = None
