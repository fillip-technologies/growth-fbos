"""
Catalog of structured report sources for the self-service report builder.

Each source defines exact column keys/labels/types and supported filter parameters matching the
owning domain's read view. Sensitive columns (such as personal leave reasons) are intentionally
omitted.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, Optional

from exceptions import ValidationFailedError

ColumnType = Literal["string", "number", "date", "datetime", "boolean"]
FilterType = Literal["date", "select", "string"]


@dataclass(frozen=True)
class ColumnSpec:
    key: str
    label: str
    type: ColumnType


@dataclass(frozen=True)
class FilterSpec:
    key: str
    label: str
    type: FilterType
    options: Optional[tuple[str, ...]] = None


@dataclass(frozen=True)
class ReportSourceSpec:
    key: str
    label: str
    columns: tuple[ColumnSpec, ...]
    filters: tuple[FilterSpec, ...]
    date_pair: Optional[tuple[str, str]] = None

    @property
    def column_map(self) -> dict[str, ColumnSpec]:
        return {col.key: col for col in self.columns}

    @property
    def filter_map(self) -> dict[str, FilterSpec]:
        return {flt.key: flt for flt in self.filters}


REPORT_SOURCES: dict[str, ReportSourceSpec] = {
    "sales": ReportSourceSpec(
        key="sales",
        label="Sales",
        columns=(
            ColumnSpec("invoice_no", "Invoice no", "string"),
            ColumnSpec("doc_type", "Type", "string"),
            ColumnSpec("customer_name", "Customer", "string"),
            ColumnSpec("project_name", "Project", "string"),
            ColumnSpec("issue_date", "Issue date", "date"),
            ColumnSpec("due_date", "Due date", "date"),
            ColumnSpec("currency", "Currency", "string"),
            ColumnSpec("taxable_total", "Taxable", "number"),
            ColumnSpec("igst_total", "IGST", "number"),
            ColumnSpec("cgst_total", "CGST", "number"),
            ColumnSpec("sgst_total", "SGST", "number"),
            ColumnSpec("grand_total", "Total", "number"),
            ColumnSpec("amount_settled", "Paid", "number"),
            ColumnSpec("balance_due", "Balance due", "number"),
            ColumnSpec("status", "Status", "string"),
            ColumnSpec("days_overdue", "Days overdue", "number"),
        ),
        filters=(
            FilterSpec("issue_from", "Issue date from", "date"),
            FilterSpec("issue_to", "Issue date to", "date"),
            FilterSpec(
                "status",
                "Status",
                "select",
                ("draft", "pending_approval", "issued", "partially_paid", "paid", "overdue", "cancelled", "written_off"),
            ),
            FilterSpec("customer", "Customer", "string"),
        ),
        date_pair=("issue_from", "issue_to"),
    ),
    "tasks": ReportSourceSpec(
        key="tasks",
        label="Tasks",
        columns=(
            ColumnSpec("code", "Code", "string"),
            ColumnSpec("title", "Title", "string"),
            ColumnSpec("project_name", "Project", "string"),
            ColumnSpec("team_name", "Team", "string"),
            ColumnSpec("assignee_name", "Assignee", "string"),
            ColumnSpec("reviewer_name", "Reviewer", "string"),
            ColumnSpec("task_type_name", "Task type", "string"),
            ColumnSpec("priority", "Priority", "string"),
            ColumnSpec("status", "Status", "string"),
            ColumnSpec("start_at", "Start", "datetime"),
            ColumnSpec("due_at", "Due", "datetime"),
            ColumnSpec("completed_at", "Completed", "datetime"),
            ColumnSpec("on_time", "On time", "boolean"),
            ColumnSpec("estimate_hours", "Estimate (h)", "number"),
            ColumnSpec("logged_hours", "Logged (h)", "number"),
            ColumnSpec("progress_pct", "Progress %", "number"),
        ),
        filters=(
            FilterSpec("date_field", "Date field", "select", ("due", "created", "completed")),
            FilterSpec("from_date", "Date from", "date"),
            FilterSpec("to_date", "Date to", "date"),
            FilterSpec("team", "Team", "string"),
            FilterSpec("status", "Status", "select", ("open", "in_progress", "in_review", "blocked", "done", "cancelled")),
            FilterSpec("assignee", "Assignee", "string"),
        ),
        date_pair=("from_date", "to_date"),
    ),
    "leave": ReportSourceSpec(
        key="leave",
        label="Leave",
        columns=(
            ColumnSpec("employee_code", "Employee code", "string"),
            ColumnSpec("employee_name", "Employee name", "string"),
            ColumnSpec("department_name", "Department", "string"),
            ColumnSpec("leave_type_name", "Leave type", "string"),
            ColumnSpec("start_date", "From", "date"),
            ColumnSpec("end_date", "To", "date"),
            ColumnSpec("days_count", "Days", "number"),
            ColumnSpec("day_part", "Part of day", "string"),
            ColumnSpec("minutes", "Short leave (minutes)", "number"),
            ColumnSpec("status", "Status", "string"),
            ColumnSpec("approved_by_name", "Approved by", "string"),
            ColumnSpec("requested_on", "Requested on", "datetime"),
        ),
        filters=(
            FilterSpec("from_date", "From date", "date"),
            FilterSpec("to_date", "To date", "date"),
            FilterSpec("status", "Status", "select", ("pending", "approved", "rejected", "cancelled")),
            FilterSpec("department", "Department", "string"),
            FilterSpec("leave_type", "Leave type", "string"),
        ),
        date_pair=("from_date", "to_date"),
    ),
    "expenses": ReportSourceSpec(
        key="expenses",
        label="Expenses",
        columns=(
            ColumnSpec("expense_date", "Date", "date"),
            ColumnSpec("category_name", "Category", "string"),
            ColumnSpec("description", "Description", "string"),
            ColumnSpec("vendor_name", "Vendor", "string"),
            ColumnSpec("amount", "Amount", "number"),
            ColumnSpec("tax_amount", "Tax", "number"),
            ColumnSpec("currency", "Currency", "string"),
            ColumnSpec("project_name", "Project", "string"),
            ColumnSpec("department_name", "Department", "string"),
            ColumnSpec("approval_status", "Approval status", "string"),
            ColumnSpec("payment_status", "Payment status", "string"),
            ColumnSpec("paid_on", "Paid on", "date"),
            ColumnSpec("submitted_by_name", "Submitted by", "string"),
        ),
        filters=(
            FilterSpec("from_date", "Expense date from", "date"),
            FilterSpec("to_date", "Expense date to", "date"),
            FilterSpec("category", "Category", "string"),
            FilterSpec("department", "Department", "string"),
            FilterSpec("project", "Project", "string"),
            FilterSpec("status", "Status", "select", ("pending_approval", "approved", "rejected")),
        ),
        date_pair=("from_date", "to_date"),
    ),
}

SOURCE_ORDER: tuple[str, ...] = ("sales", "tasks", "leave", "expenses")


def list_report_sources() -> list[ReportSourceSpec]:
    return [REPORT_SOURCES[k] for k in SOURCE_ORDER]


def get_source(source_key: str) -> ReportSourceSpec:
    spec = REPORT_SOURCES.get(source_key)
    if not spec:
        raise ValidationFailedError(
            [{"field": "source", "code": "invalid_source", "message": f"Unknown report source '{source_key}'."}]
        )
    return spec


def validate_columns(source: ReportSourceSpec, columns: list[str]) -> list[str]:
    if not columns:
        raise ValidationFailedError(
            [{"field": "columns", "code": "min_length", "message": "Select at least one column."}]
        )
    allowed = source.column_map
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    cleaned: list[str] = []
    for col in columns:
        if col not in allowed:
            errors.append(
                {
                    "field": "columns",
                    "code": "invalid_column",
                    "message": f"Unknown column '{col}' for source '{source.key}'.",
                }
            )
            continue
        if col in seen:
            errors.append(
                {
                    "field": "columns",
                    "code": "duplicate_column",
                    "message": f"Column '{col}' is selected more than once.",
                }
            )
            continue
        seen.add(col)
        cleaned.append(col)
    if errors:
        raise ValidationFailedError(errors)
    return cleaned


def validate_filters(source: ReportSourceSpec, raw_filters: Optional[dict[str, Any]]) -> dict[str, Any]:
    if raw_filters is None:
        return {}
    if not isinstance(raw_filters, dict):
        raise ValidationFailedError(
            [{"field": "filters", "code": "invalid_type", "message": "Filters must be a JSON object."}]
        )
    allowed = source.filter_map
    errors: list[dict[str, Any]] = []
    cleaned: dict[str, Any] = {}

    for key, raw_val in raw_filters.items():
        if raw_val is None:
            continue
        if isinstance(raw_val, str):
            val_str = raw_val.strip()
            if not val_str:
                continue
        else:
            val_str = None

        spec = allowed.get(key)
        if not spec:
            errors.append(
                {
                    "field": f"filters.{key}",
                    "code": "invalid_filter",
                    "message": f"Unknown filter '{key}' for source '{source.key}'.",
                }
            )
            continue

        if spec.type == "date":
            if not isinstance(raw_val, str):
                errors.append(
                    {"field": f"filters.{key}", "code": "invalid_date", "message": f"Filter '{key}' must be a YYYY-MM-DD date."}
                )
                continue
            try:
                parsed = date.fromisoformat(val_str or "")
            except ValueError:
                errors.append(
                    {"field": f"filters.{key}", "code": "invalid_date", "message": f"Filter '{key}' must be a valid YYYY-MM-DD date."}
                )
                continue
            cleaned[key] = parsed.isoformat()
        elif spec.type == "select":
            if not isinstance(raw_val, str):
                errors.append(
                    {"field": f"filters.{key}", "code": "invalid_type", "message": f"Filter '{key}' must be a string."}
                )
                continue
            if spec.options and val_str not in spec.options:
                errors.append(
                    {
                        "field": f"filters.{key}",
                        "code": "invalid_enum",
                        "message": f"Filter '{key}' must be one of: {', '.join(spec.options)}.",
                    }
                )
                continue
            cleaned[key] = val_str
        else:  # string
            if not isinstance(raw_val, str):
                errors.append(
                    {"field": f"filters.{key}", "code": "invalid_type", "message": f"Filter '{key}' must be a string."}
                )
                continue
            cleaned[key] = val_str

    if not errors and source.date_pair:
        start_key, end_key = source.date_pair
        if start_key in cleaned and end_key in cleaned:
            if date.fromisoformat(cleaned[end_key]) < date.fromisoformat(cleaned[start_key]):
                errors.append(
                    {
                        "field": f"filters.{end_key}",
                        "code": "invalid_range",
                        "message": f"'{end_key}' must be on or after '{start_key}'.",
                    }
                )

    if errors:
        raise ValidationFailedError(errors)
    return cleaned
