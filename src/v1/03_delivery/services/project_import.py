"""
Projects and milestones CSV imports: check every row first, then import together in one transaction (I5).

Rules:
- Decision Q5: No workflow/project template is installed and zero tasks are created.
- Delivery asks Revenue (`/internal/clients/by-code`) for customer_code and Identity
  (`/internal/org-units/by-code`, `/internal/people/by-email`) for team units and project managers.
- Sends no emails, notifications, or SLA alerts during import.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import re
from typing import Optional
import uuid

from fastapi import status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import DeliveryServiceError
from models.delivery import Milestone
from models.project_import import ProjectImport, ProjectImportRow
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
from models.work_unit_tracking import StatusHistory
from schemas.common import UserRef
from schemas.project_import import (
    ColumnFormat,
    ProjectImportCreate,
    ProjectImportFormat,
    ProjectImportKind,
    ProjectImportResponse,
    ProjectImportRowInput,
    ProjectImportRowResponse,
    ProjectImportRowsPage,
    RowProblem,
)
from services.codes import next_work_unit_code, reserve_work_unit_codes
from services.identity_client import Actor, IdentityClient, OrgUnit
from services.people_cost_client import PeopleCostClient
from services.revenue_client import (
    ContractRef,
    CustomerCodeAnswer,
    CustomerImportAnswer,
    CustomerRef,
    RevenueClient,
    RevenueUnavailableError,
)
from services.work_units import LINKABLE_CONTRACT_STATUSES

MAX_FILE_ROWS = 10_000
MAX_BATCH_ROWS = 500
LOOKUP_BATCH_SIZE = 200
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.]*$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INDIAN_DATE = re.compile(r"^\d{2}/\d{2}/\d{4}$")

DATE_FORMATS = ["YYYY-MM-DD", "DD/MM/YYYY"]
PROJECT_STATUSES = ("draft", "planned", "active", "on_hold", "completed", "closed", "cancelled")
PRIORITIES = ("low", "medium", "high", "critical")
MILESTONE_STATUSES = ("pending", "in_progress", "submitted", "accepted", "rejected", "completed")
BOOL_YES = {"yes", "y", "true", "1"}
BOOL_NO = {"no", "n", "false", "0", ""}
_DETAIL_LENGTH = 1_000


class ProjectImportNotFoundError(DeliveryServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "PROJECT_IMPORT_NOT_FOUND", f"Project import '{import_id}' not found")


class ProjectImportClosedError(DeliveryServiceError):
    def __init__(self, import_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROJECT_IMPORT_CLOSED",
            f"This import is already {import_status}. Start a new import to bring the file in again.",
            meta={"status": import_status},
        )


class ProjectImportTooManyRowsError(DeliveryServiceError):
    def __init__(self, total_rows: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROJECT_IMPORT_TOO_MANY_ROWS",
            f"This import was started for {total_rows} rows, and more were sent.",
            meta={"total_rows": total_rows},
        )


class ProjectImportNotCheckedError(DeliveryServiceError):
    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROJECT_IMPORT_NOT_CHECKED",
            f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
            meta={"checked": checked, "total": total},
        )


class ProjectImportHasErrorsError(DeliveryServiceError):
    def __init__(self, error_rows: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROJECT_IMPORT_HAS_ERRORS",
            f"{error_rows} row(s) have errors. Fix them or pass skip_errors=true.",
            meta={"error_rows": error_rows},
        )


class ProjectImportFailedError(DeliveryServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "PROJECT_IMPORT_FAILED",
            "The import failed and nothing was imported. Try again; if it fails again, tell your administrator.",
            meta={"import_id": str(import_id)},
        )


class CustomerImportNotCheckedError(DeliveryServiceError):
    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CUSTOMER_IMPORT_NOT_CHECKED",
            f"The customers of this file are not all checked yet ({checked} of {total} rows). "
            "Check all the customers first, then the projects.",
            meta={"checked": checked, "total": total},
        )


class CustomerImportNotRunError(DeliveryServiceError):
    """409: the projects run only once the customers of the same file are imported; the job stays open."""

    def __init__(self, customer_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CUSTOMER_IMPORT_NOT_RUN",
            "The customers of this file are not imported yet"
            + (" (that import failed)." if customer_status == "failed" else ". Import the customers first, then the projects."),
            meta={"must_run_first": "customers", "customer_import_status": customer_status},
        )


class ProjectImportNotRunError(DeliveryServiceError):
    """409: the team runs only once the projects of the same file are imported; the job stays open."""

    def __init__(self, project_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROJECT_IMPORT_NOT_RUN",
            "The projects of this file are not imported yet"
            + (" (that import failed)." if project_status == "failed" else ". Import the projects first, then the team."),
            meta={"must_run_first": "projects", "project_import_status": project_status},
        )


class Stop(Exception):
    """A change since the file was checked that makes the whole import unsafe (never carries pay)."""


STOPPED = "The import stopped and nothing was imported. "


PROJECT_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="external_ref", label="External reference", required="no", example="OLD-PRJ-101",
                 description="Project id in the earlier system. Re-importing matches it instead of duplicating."),
    ColumnFormat(key="code", label="Project code", required="no", example="PRJ-2026-01",
                 description="Short unique project code; generated as WU-YYYY-NNNN when blank."),
    ColumnFormat(key="name", label="Project name", required="yes", example="Website Revamp",
                 description="Project title."),
    ColumnFormat(key="objective", label="Objective", required="no", example="Rebuild corporate portal",
                 description="Brief summary of goals."),
    ColumnFormat(key="type_code", label="Type code", required="no", allowed=["project", "retainer", "internal"],
                 example="project", description="Work unit type code; defaults to project."),
    ColumnFormat(key="customer_code", label="Customer code", required="no", example="ACME-001",
                 description="Customer code (or external_ref); required for client projects."),
    ColumnFormat(key="contract_no", label="Contract number", required="no", example="CT-2026-0001",
                 description="The customer's contract this project delivers (waiting for signature or active, "
                             "and no other project's). Links its billing, sale and monthly progress."),
    ColumnFormat(key="owning_unit_code", label="Team / unit code", required="no", example="DEL-WEB",
                 description="Code of the department or team that owns this project."),
    ColumnFormat(key="manager_email", label="Project manager email", required="no", example="ananya@company.in",
                 description="Work email of an active user."),
    ColumnFormat(key="planned_start", label="Planned start", required="no", example="2026-01-15",
                 description="Start date (YYYY-MM-DD or DD/MM/YYYY)."),
    ColumnFormat(key="planned_end", label="Planned end", required="no", example="2026-06-30",
                 description="Target completion date, on or after planned_start."),
    ColumnFormat(key="actual_start", label="Actual start", required="no", example="2026-01-20",
                 description="Actual start date if already underway."),
    ColumnFormat(key="actual_end", label="Actual end", required="no", example="2026-05-10",
                 description="Actual finish date (not in future)."),
    ColumnFormat(key="status", label="Status", required="no", allowed=list(PROJECT_STATUSES), example="active",
                 description="Project status; defaults to active."),
    ColumnFormat(key="priority", label="Priority", required="no", allowed=list(PRIORITIES), example="medium",
                 description="low, medium, high, or critical; defaults to medium."),
    ColumnFormat(key="billable", label="Billable", required="no", allowed=["yes", "no"], example="yes",
                 description="Whether the work is billable to the customer."),
    ColumnFormat(key="currency", label="Currency", required="no", example="INR",
                 description="3-letter currency code; defaults to INR."),
    ColumnFormat(key="progress_pct", label="Progress %", required="no", example="35",
                 description="Completion percentage (0 to 100)."),
    ColumnFormat(key="agreed_price", label="Agreed price (before GST)", required="no", example="1,50,000",
                 description="What the customer agreed to pay, before GST, in the project's currency. Needs the "
                             "permission to see project profit. A blank cell never clears a saved price."),
    ColumnFormat(key="agreed_gst_pct", label="GST % on the price", required="no", example="18",
                 description="GST on the agreed price, 0 to 100. Blank means no GST (a warning when there is a price)."),
]
PROJECT_KNOWN_COLUMNS = {c.key for c in PROJECT_COLUMNS}

MILESTONE_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="external_ref", label="External reference", required="no", example="OLD-MS-1",
                 description="Optional milestone id from the old system."),
    ColumnFormat(key="project_code", label="Project code", required="yes", example="PRJ-2026-01",
                 description="Code or external_ref of the already-imported project."),
    ColumnFormat(key="code", label="Milestone code", required="yes", example="MS-1",
                 description="Unique code within the project."),
    ColumnFormat(key="name", label="Milestone name", required="yes", example="UAT Sign-off",
                 description="Milestone title."),
    ColumnFormat(key="seq", label="Sequence", required="no", example="1",
                 description="Display order within the project."),
    ColumnFormat(key="planned_start", label="Planned start", required="no", example="2026-03-01",
                 description="Planned start date (YYYY-MM-DD or DD/MM/YYYY)."),
    ColumnFormat(key="planned_date", label="Planned due date", required="yes", example="2026-03-31",
                 description="Planned due date, on or after planned_start."),
    ColumnFormat(key="forecast_date", label="Forecast date", required="no", example="2026-04-05",
                 description="Current expected completion date."),
    ColumnFormat(key="actual_date", label="Actual date", required="no", example="2026-03-29",
                 description="Actual completion date (not in future)."),
    ColumnFormat(key="weight", label="Weight %", required="no", example="25",
                 description="Weight from 0 to 100; defaults to 0."),
    ColumnFormat(key="is_billing_milestone", label="Billing milestone", required="no", allowed=["yes", "no"], example="yes",
                 description="Whether completing this milestone triggers billing."),
    ColumnFormat(key="requires_client_acceptance", label="Requires acceptance", required="no", allowed=["yes", "no"], example="yes",
                 description="Whether formal customer sign-off is required."),
    ColumnFormat(key="status", label="Status", required="no", allowed=list(MILESTONE_STATUSES), example="pending",
                 description="Milestone status; defaults to pending."),
]

PROJECT_FORMAT = ProjectImportFormat(
    kind="projects",
    columns=PROJECT_COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with the column names in the first row.",
        "One project per row (at most 10,000 rows per file). No workflow template is installed and no tasks are created.",
        "Dates must be YYYY-MM-DD or DD/MM/YYYY.",
        "Other columns are saved under attributes.imported.",
        "Import customers before client projects; use GET /project-imports/format?kind=milestones for milestones.",
        "contract_no links the project to the customer's contract once; a project already linked keeps its contract.",
        "agreed_price is before GST and agreed_gst_pct is the GST on it; numbers may be written 1,50,000 or 150000.50 "
        "(at most two decimals). Only someone who may see project profit can import them.",
    ],
    template_csv="\n".join([
        "external_ref,code,name,type_code,customer_code,contract_no,owning_unit_code,manager_email,planned_start,planned_end,status,priority,billable,currency,progress_pct",
        "PRJ-101,PRJ-ACME,Acme Portal,project,ACME-001,,DEL-WEB,ananya@company.in,2026-01-15,2026-06-30,active,high,yes,INR,25",
    ]) + "\n",
)

MILESTONE_FORMAT = ProjectImportFormat(
    kind="milestones",
    columns=MILESTONE_COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with the column names in the first row.",
        "One milestone per row (at most 10,000 rows per file); import the projects first.",
        "Dates must be YYYY-MM-DD or DD/MM/YYYY.",
        "No tasks are created.",
    ],
    template_csv="\n".join([
        "external_ref,project_code,code,name,seq,planned_date,weight,is_billing_milestone,requires_client_acceptance,status",
        "MS-101,PRJ-ACME,MS-1,Design Sign-off,1,2026-02-28,40,yes,yes,pending",
    ]) + "\n",
)


def format_for(kind: ProjectImportKind) -> ProjectImportFormat:
    if kind == "team":
        from services.team_cost_import import TEAM_FORMAT  # it builds on this module

        return TEAM_FORMAT
    return MILESTONE_FORMAT if kind == "milestones" else PROJECT_FORMAT


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def column_key(header: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[\s\-]+", "_", header.strip().lower())).strip("_")


def parse_date(text: str) -> date:
    if _ISO_DATE.match(text):
        return date.fromisoformat(text)
    if _INDIAN_DATE.match(text):
        day, month, year = (int(p) for p in text.split("/"))
        return date(year, month, day)
    raise ValueError(text)


@dataclass
class CheckedRow:
    data: dict = field(default_factory=dict)
    errors: list[RowProblem] = field(default_factory=list)
    warnings: list[RowProblem] = field(default_factory=list)

    def error(self, column: Optional[str], message: str) -> None:
        self.errors.append(RowProblem(column=column, message=message))

    def warn(self, column: Optional[str], message: str) -> None:
        self.warnings.append(RowProblem(column=column, message=message))


def _cells(values: dict[str, Optional[str]]) -> dict[str, str]:
    cells: dict[str, str] = {}
    for header, value in values.items():
        text = (value or "").strip()
        if text:
            cells[column_key(header)] = text
    return cells


def _text(row: CheckedRow, cells: dict[str, str], key: str, length: int) -> Optional[str]:
    value = cells.get(key)
    if value is not None and len(value) > length:
        row.warn(key, f"Longer than {length} characters; the rest is cut off.")
        value = value[:length]
    return value


def _date(row: CheckedRow, cells: dict[str, str], key: str) -> Optional[date]:
    raw = cells.get(key)
    if raw is None:
        return None
    try:
        return parse_date(raw)
    except ValueError:
        row.error(key, f"'{raw}' is not a date: write it as YYYY-MM-DD or DD/MM/YYYY.")
        return None


def _bool(row: CheckedRow, cells: dict[str, str], key: str, default: Optional[bool]) -> Optional[bool]:
    raw = cells.get(key)
    if raw is None:
        return default
    low = raw.lower()
    if low in BOOL_YES:
        return True
    if low in BOOL_NO:
        return False
    row.error(key, f"'{raw}' is not yes or no.")
    return default


def _float_pct(row: CheckedRow, cells: dict[str, str], key: str, default: Optional[float]) -> Optional[float]:
    raw = cells.get(key)
    if raw is None:
        return default
    try:
        val = float(raw)
    except ValueError:
        row.error(key, f"'{raw}' is not a number.")
        return default
    if not 0.0 <= val <= 100.0:
        row.error(key, f"{key} must be between 0 and 100.")
        return default
    return val


_MONEY_TEXT = re.compile(r"^\d+(\.\d{1,2})?$")
PRICE_PERMISSION_MESSAGE = "Only someone who may see project profit can import an agreed price or GST %."


def _decimal(
    row: CheckedRow, cells: dict[str, str], key: str, *, upper: Optional[Decimal] = None, digits: int = 15
) -> Optional[str]:
    """A non-negative number with at most two decimals ("1,50,000" is fine), as text, or None when blank or wrong."""
    raw = cells.get(key)
    if raw is None:
        return None
    text = raw.replace(",", "")
    if not _MONEY_TEXT.match(text) or len(text.replace(".", "")) > digits:
        row.error(key, f"'{raw}' is not an amount: use digits with at most two decimals, like 1,50,000 or 1500.50.")
        return None
    value = Decimal(text)
    if upper is not None and value > upper:
        row.error(key, f"{key} must be between 0 and {upper}.")
        return None
    return f"{value:.2f}"


def check_project_values(
    values: dict[str, Optional[str]], today: date, can_set_price: bool = False, skip_existing: bool = False
) -> CheckedRow:
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", 100)
    if data["external_ref"] is None and not (skip_existing and _text(row, cells, "code", 100)):
        row.warn("external_ref", "No external_ref: importing this file again would add this project twice.")

    code = _text(row, cells, "code", 100)
    if code is not None and not _CODE.match(code):
        row.error("code", f"'{code}' is not a valid code: use letters, digits, -, _, or . only.")
        code = None
    data["code"] = code

    data["name"] = _text(row, cells, "name", 255)
    if not data["name"]:
        row.error("name", "A project name is needed.")

    data["objective"] = _text(row, cells, "objective", 5000)
    data["type_code"] = (cells.get("type_code") or "project").lower()
    data["customer_code"] = _text(row, cells, "customer_code", 100)
    data["client_id"] = None
    data["contract_no"] = _text(row, cells, "contract_no", 100)
    data["contract_id"] = None
    data["deal_id"] = None
    data["owning_unit_code"] = _text(row, cells, "owning_unit_code", 100)
    data["owning_unit_id"] = None

    email = cells.get("manager_email")
    if email is not None and not _EMAIL.match(email):
        row.error("manager_email", f"'{email}' is not an email address.")
        email = None
    data["manager_email"] = email.lower() if email else None
    data["manager_user_id"] = None

    pstart = _date(row, cells, "planned_start")
    pend = _date(row, cells, "planned_end")
    if pstart and pend and pend < pstart:
        row.error("planned_end", "planned_end cannot be before planned_start.")
    data["planned_start"] = pstart.isoformat() if pstart else None
    data["planned_end"] = pend.isoformat() if pend else None

    astart = _date(row, cells, "actual_start")
    aend = _date(row, cells, "actual_end")
    if aend and aend > today:
        row.error("actual_end", "actual_end cannot be in the future.")
    if astart and aend and aend < astart:
        row.error("actual_end", "actual_end cannot be before actual_start.")
    data["actual_start"] = astart.isoformat() if astart else None
    data["actual_end"] = aend.isoformat() if aend else None

    status_val = column_key(cells.get("status", "")) or "active"
    if status_val not in PROJECT_STATUSES:
        row.error("status", f"'{cells['status']}' is not a project status: use {', '.join(PROJECT_STATUSES)}.")
    data["status"] = status_val

    prio = column_key(cells.get("priority", "")) or "medium"
    if prio not in PRIORITIES:
        row.error("priority", f"'{cells['priority']}' is not a priority: use {', '.join(PRIORITIES)}.")
    data["priority"] = prio

    data["billable"] = _bool(row, cells, "billable", None)

    curr = (cells.get("currency") or "INR").upper()
    if not _CURRENCY.match(curr):
        row.error("currency", f"'{curr}' must be a 3-letter currency code.")
        curr = "INR"
    data["currency"] = curr

    default_pct = 100.0 if status_val in ("completed", "closed") else 0.0
    data["progress_pct"] = _float_pct(row, cells, "progress_pct", default_pct)

    data["agreed_price"] = _decimal(row, cells, "agreed_price")
    data["agreed_gst_pct"] = _decimal(row, cells, "agreed_gst_pct", upper=Decimal(100), digits=5)
    if (cells.get("agreed_price") or cells.get("agreed_gst_pct")) and not can_set_price:
        row.error("agreed_price" if cells.get("agreed_price") else "agreed_gst_pct", PRICE_PERMISSION_MESSAGE)
        data["agreed_price"] = data["agreed_gst_pct"] = None
    elif data["agreed_price"] is not None and data["agreed_gst_pct"] is None and "agreed_gst_pct" not in cells:
        row.warn("agreed_gst_pct", "No GST % with the price: the price is saved without GST.")
    elif data["agreed_gst_pct"] is not None and data["agreed_price"] is None:
        row.warn("agreed_price", "A GST % without a price: nothing is priced.")

    data["imported"] = {k: v[:_DETAIL_LENGTH] for k, v in cells.items() if k not in PROJECT_KNOWN_COLUMNS}
    return row


def check_milestone_values(values: dict[str, Optional[str]], today: date) -> CheckedRow:
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", 100)
    data["project_code"] = _text(row, cells, "project_code", 100)
    data["work_unit_id"] = None
    if not data["project_code"]:
        row.error("project_code", "project_code is needed.")

    code = _text(row, cells, "code", 100)
    if not code:
        row.error("code", "A milestone code is needed.")
    elif not _CODE.match(code):
        row.error("code", f"'{code}' is not a valid milestone code.")
        code = None
    data["code"] = code

    data["name"] = _text(row, cells, "name", 255)
    if not data["name"]:
        row.error("name", "A milestone name is needed.")

    seq_raw = cells.get("seq")
    seq: Optional[int] = None
    if seq_raw is not None:
        if not seq_raw.isdigit() or int(seq_raw) < 1:
            row.error("seq", f"'{seq_raw}' must be a positive whole number.")
        else:
            seq = int(seq_raw)
    data["seq"] = seq

    pstart = _date(row, cells, "planned_start")
    pdate = _date(row, cells, "planned_date")
    if pdate is None and not (cells.get("planned_date") or "").strip():
        row.error("planned_date", "planned_date is needed.")
    if pstart and pdate and pdate < pstart:
        row.error("planned_date", "planned_date cannot be before planned_start.")
    fdate = _date(row, cells, "forecast_date")
    adate = _date(row, cells, "actual_date")
    if adate and adate > today:
        row.error("actual_date", "actual_date cannot be in the future.")

    data["planned_start"] = pstart.isoformat() if pstart else None
    data["planned_date"] = pdate.isoformat() if pdate else None
    data["forecast_date"] = fdate.isoformat() if fdate else None
    data["actual_date"] = adate.isoformat() if adate else None

    data["weight"] = _float_pct(row, cells, "weight", 0.0)
    data["is_billing_milestone"] = _bool(row, cells, "is_billing_milestone", False)
    data["requires_client_acceptance"] = _bool(row, cells, "requires_client_acceptance", False)

    mstatus = column_key(cells.get("status", "")) or "pending"
    if mstatus not in MILESTONE_STATUSES:
        row.error("status", f"'{cells['status']}' is not a milestone status: use {', '.join(MILESTONE_STATUSES)}.")
    data["status"] = mstatus
    return row


# --- Starting, reading ---------------------------------------------------------------------


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False
) -> ProjectImport:
    query = select(ProjectImport).where(ProjectImport.id == import_id, ProjectImport.organization_id == org_id)
    if lock:
        # The row as it is once the lock is ours, not as this session read it before.
        query = query.with_for_update().execution_options(populate_existing=True)
    job = (await session.execute(query)).scalars().first()
    if job is None:
        raise ProjectImportNotFoundError(import_id)
    return job


async def to_response(
    session: AsyncSession, job: ProjectImport, started_by_name: Optional[str] = None
) -> ProjectImportResponse:
    counts = dict(
        (
            await session.execute(
                select(ProjectImportRow.action, func.count())
                .where(ProjectImportRow.import_id == job.id)
                .group_by(ProjectImportRow.action)
            )
        ).all()
    )
    return ProjectImportResponse(
        id=job.id,
        kind=job.kind,
        file_name=job.file_name,
        status=job.status,
        total_rows=job.total_rows,
        update_existing=job.update_existing,
        customer_import_id=job.customer_import_id,
        project_import_id=job.project_import_id,
        skip_existing=job.skip_existing,
        checked_rows=sum(counts.values()),
        to_create=counts.get("create", 0),
        to_update=counts.get("update", 0),
        to_skip=counts.get("skip", 0),
        error_rows=counts.get("error", 0),
        created=job.created,
        updated=job.updated,
        skipped=job.skipped,
        failure=job.failure,
        started_by=UserRef(id=job.started_by, name=started_by_name or "Someone"),
        started_at=job.started_at,
        finished_at=job.finished_at,
        version=job.version,
    )


def row_response(row: ProjectImportRow) -> ProjectImportRowResponse:
    data = row.data or {}
    return ProjectImportRowResponse(
        row_no=row.row_no,
        external_ref=row.external_ref,
        code=data.get("code"),
        name=data.get("name"),
        action=row.action,
        errors=[RowProblem(**p) for p in row.errors or []],
        warnings=[RowProblem(**p) for p in row.warnings or []],
        outcome=row.outcome,
        work_unit_id=row.work_unit_id,
        milestone_id=row.milestone_id,
        project_code=data.get("project_code"),
        project_name=data.get("project_name"),
        project_in_file_row=data.get("project_in_file_row"),
        customer_code=data.get("customer_code"),
        client_id=data.get("client_id"),
        customer_in_file_row=data.get("customer_in_file_row"),
        employee_code=data.get("employee_code"),
        employee_name=data.get("employee_name"),
        starts_on=data.get("starts_on"),
        ends_on=data.get("ends_on"),
        share_pct=data.get("share_pct"),
    )


async def start(session: AsyncSession, actor: Actor, data: ProjectImportCreate) -> ProjectImport:
    if data.project_import_id is not None:
        source = await _import_in_org(session, actor.organization_id, data.project_import_id)
        if source.kind != "projects":
            raise ProjectImportNotFoundError(data.project_import_id)
    job = ProjectImport(
        organization_id=actor.organization_id,
        kind=data.kind,
        file_name=data.file_name,
        status="checking",
        total_rows=data.total_rows,
        update_existing=data.update_existing,
        customer_import_id=data.customer_import_id,
        project_import_id=data.project_import_id,
        skip_existing=data.skip_existing,
        created=0,
        updated=0,
        skipped=0,
        started_by=actor.user_id,
        started_at=_now(),
        version=1,
    )
    session.add(job)
    await session.flush()
    return job


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> ProjectImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(
    session: AsyncSession, org_id: uuid.UUID, kind: Optional[ProjectImportKind], limit: int
) -> list[ProjectImport]:
    query = select(ProjectImport).where(ProjectImport.organization_id == org_id)
    if kind:
        query = query.where(ProjectImport.kind == kind)
    query = query.order_by(ProjectImport.started_at.desc()).limit(limit)
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> ProjectImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    query = (
        select(ProjectImportRow)
        .where(ProjectImportRow.import_id == import_id, ProjectImportRow.row_no > after_row)
        .order_by(ProjectImportRow.row_no)
    )
    page: list[ProjectImportRow] = []
    for row in (await session.execute(query)).scalars():
        if problems_only and not (row.errors or row.warnings):
            continue
        page.append(row)
        if len(page) > limit:
            break
    has_more = len(page) > limit
    page = page[:limit]
    return ProjectImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking ------------------------------------------------------------------------------


async def _work_unit_types(session: AsyncSession, org_id: uuid.UUID) -> dict[str, WorkUnitType]:
    rows = (
        await session.execute(
            select(WorkUnitType).where(or_(WorkUnitType.organization_id == org_id, WorkUnitType.organization_id.is_(None)))
        )
    ).scalars().all()
    # Org-specific overrides built-in if same code.
    by_code: dict[str, WorkUnitType] = {}
    for wt in sorted(rows, key=lambda r: (r.organization_id is not None,)):
        by_code[wt.code.lower()] = wt
    return by_code


async def _lookup_people(identity: IdentityClient, org_id: uuid.UUID, emails: set[str]) -> dict[str, uuid.UUID]:
    found: dict[str, uuid.UUID] = {}
    ordered = sorted(emails)
    for start_at in range(0, len(ordered), LOOKUP_BATCH_SIZE):
        people = await identity.people_by_email(org_id, ordered[start_at : start_at + LOOKUP_BATCH_SIZE])
        found.update({e.lower(): p.id for e, p in people.items()})
    return found


async def _lookup_units(identity: IdentityClient, org_id: uuid.UUID, codes: set[str]) -> dict[str, OrgUnit]:
    found: dict[str, OrgUnit] = {}
    ordered = sorted(codes)
    for start_at in range(0, len(ordered), LOOKUP_BATCH_SIZE):
        units = await identity.org_units_by_code(org_id, ordered[start_at : start_at + LOOKUP_BATCH_SIZE])
        found.update(units)
    return found


async def _lookup_customers(revenue: RevenueClient, org_id: uuid.UUID, codes: set[str]) -> dict[str, CustomerRef]:
    found: dict[str, CustomerRef] = {}
    ordered = sorted(codes)
    for start_at in range(0, len(ordered), LOOKUP_BATCH_SIZE):
        customers = await revenue.clients_by_code(org_id, ordered[start_at : start_at + LOOKUP_BATCH_SIZE])
        found.update(customers)
    return found


async def _lookup_contracts(revenue: RevenueClient, org_id: uuid.UUID, numbers: set[str]) -> dict[str, ContractRef]:
    found: dict[str, ContractRef] = {}
    ordered = sorted(numbers)
    for start_at in range(0, len(ordered), LOOKUP_BATCH_SIZE):
        found.update(await revenue.contracts_by_number(org_id, ordered[start_at : start_at + LOOKUP_BATCH_SIZE]))
    return found


async def _projects_by_contract(session: AsyncSession, org_id: uuid.UUID, contract_ids: set[uuid.UUID]) -> dict[uuid.UUID, WorkUnit]:
    """The project (not a workstream) already delivering each contract."""
    if not contract_ids:
        return {}
    found = (
        await session.execute(
            select(WorkUnit).where(
                WorkUnit.organization_id == org_id,
                WorkUnit.contract_id.in_(contract_ids),
                WorkUnit.parent_work_unit_id.is_(None),
            )
        )
    ).scalars()
    return {w.contract_id: w for w in found}


def _check_contract(
    row: CheckedRow,
    data: dict,
    contract: Optional[ContractRef],
    existing: Optional[WorkUnit],
    holder: Optional[WorkUnit],
    other_row: Optional[int],
) -> None:
    """The rules of linking a project to its contract (as PUT /work-units/{id}/contract), for one
    row: `existing` is the project the row updates, `holder` the project already delivering the
    contract, `other_row` an earlier row of the file naming the same contract."""
    number = data["contract_no"]
    if contract is None:
        row.error("contract_no", f"No contract has number '{number}'.")
        return
    data["contract_no"] = contract.contract_no
    if data.get("customer_pending"):
        row.error("contract_no", "The customer is only in this file so far, so it has no contract yet.")
        return
    if not data["client_id"]:
        row.error("contract_no", "A project linked to a contract needs the contract's customer in customer_code.")
        return
    if str(contract.client_id) != data["client_id"]:
        row.error("contract_no", f"Contract {contract.contract_no} is another customer's.")
        return
    if contract.status not in LINKABLE_CONTRACT_STATUSES:
        row.error(
            "contract_no",
            f"Contract {contract.contract_no} is {contract.status.replace('_', ' ')}: only a contract waiting for "
            "signature or active can be linked.",
        )
        return
    if existing is not None and existing.contract_id is not None:
        if existing.contract_id != contract.id:
            row.error("contract_no", f"{existing.code} is already linked to another contract; it keeps that one.")
        return
    if holder is not None and (existing is None or holder.id != existing.id):
        row.error("contract_no", f"Contract {contract.contract_no} already has a project ({holder.code}).")
        return
    if other_row is not None:
        row.error("contract_no", f"Row {other_row} already links contract {contract.contract_no}.")
        return
    data["contract_id"] = str(contract.id)
    deal_id = contract.deal_id or contract.opportunity_id
    data["deal_id"] = str(deal_id) if deal_id else None


async def check_rows(
    session: AsyncSession,
    identity: IdentityClient,
    revenue: RevenueClient,
    org_id: uuid.UUID,
    import_id: uuid.UUID,
    rows: list[ProjectImportRowInput],
    can_set_price: bool = False,
    people_cost: Optional[PeopleCostClient] = None,
) -> tuple[ProjectImport, list[ProjectImportRow]]:
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise ProjectImportClosedError(job.status)

    by_row_no = {r.row_no: r for r in rows}
    row_nos = set(by_row_no)
    others = (
        await session.execute(
            select(func.count()).where(ProjectImportRow.import_id == job.id, ProjectImportRow.row_no.not_in(row_nos))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise ProjectImportTooManyRowsError(job.total_rows)

    if job.kind == "team":
        from services import team_cost_import  # it builds on this module

        kept = await team_cost_import.check_rows(session, people_cost, org_id, job, by_row_no, row_nos)
    elif job.kind == "milestones":
        kept = await _check_milestone_rows(session, org_id, job, by_row_no, row_nos)
    else:
        kept = await _check_project_rows(session, identity, revenue, org_id, job, by_row_no, row_nos, can_set_price)

    await session.execute(
        delete(ProjectImportRow).where(ProjectImportRow.import_id == job.id, ProjectImportRow.row_no.in_(row_nos))
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


def _name_key(name: Optional[str]) -> str:
    """A project name as it is compared in one-file mode: capitals and extra spaces ignored, nothing else."""
    return " ".join((name or "").lower().split())


def _same_project_problem(existing: WorkUnit, data: dict) -> Optional[str]:
    """None when the row is the project already there (same customer, same name); else what differs."""
    differences = []
    same_customer = not data.get("customer_pending") and str(existing.client_id or "") == (data.get("client_id") or "")
    if not same_customer:
        differences.append("another customer")
    if _name_key(existing.name) != _name_key(data.get("name")):
        differences.append(f"another name ('{existing.name}')")
    if not differences:
        return None
    return (
        f"Project code '{data['code']}' already belongs to a project with {' and '.join(differences)}. "
        "Use another code, or make the row the same as that project."
    )


def _file_customer(
    row: CheckedRow, data: dict, ccode: str, existing: Optional[CustomerRef], answer: Optional[CustomerCodeAnswer]
) -> None:
    """
    What a customer_code means when the customers come from a customer import of the same file. The file's meaning
    stands only when the customer check accepted it; every case that could mean two customers is an error.
    """
    if answer is None or answer.status == "unknown":
        if existing is None:
            row.error("customer_code", f"No customer has code '{ccode}', and the customers of this file do not add one.")
            return
        data["client_id"] = str(existing.id)
        data["customer_code"] = existing.code
        return
    if answer.status == "has_errors":
        row.error("customer_code", f"The customer '{ccode}' cannot be used: {answer.message}")
        return
    if answer.status == "exists":
        if existing is not None and existing.id != answer.client_id:
            row.error(
                "customer_code",
                f"'{ccode}' is the customer {existing.code} ({existing.name}), but the customers of this file say it is "
                f"{answer.client_code} ({answer.client_name}) (row {answer.row_no}). Give one of them another code.",
            )
            return
        data["client_id"] = str(answer.client_id)
        data["customer_code"] = answer.client_code or ccode
        data["customer_in_file_row"] = answer.row_no
        data["customer_matched"] = ccode  # asked again at run: it must still be this customer
        if existing is None and answer.message:
            row.warn("customer_code", f"{answer.message} The project goes to that customer.")
        return
    # will_be_added
    if existing is not None:
        row.error(
            "customer_code",
            f"'{ccode}' is already the customer {existing.code} ({existing.name}), and the customers of this file add "
            f"another one under that name (row {answer.row_no}). Give the one in the file a code of its own.",
        )
        return
    data["customer_pending"] = {"code": ccode, "row_no": answer.row_no}
    data["customer_in_file_row"] = answer.row_no


async def _check_project_rows(
    session: AsyncSession,
    identity: IdentityClient,
    revenue: RevenueClient,
    org_id: uuid.UUID,
    job: ProjectImport,
    by_row_no: dict[int, ProjectImportRowInput],
    row_nos: set[int],
    can_set_price: bool = False,
) -> list[ProjectImportRow]:
    today = _now().date()
    checked = {row_no: check_project_values(r.values, today, can_set_price, job.skip_existing) for row_no, r in by_row_no.items()}

    types_by_code = await _work_unit_types(session, org_id)
    customers = await _lookup_customers(
        revenue, org_id, {c.data["customer_code"] for c in checked.values() if c.data["customer_code"]}
    )
    units = await _lookup_units(
        identity, org_id, {c.data["owning_unit_code"] for c in checked.values() if c.data["owning_unit_code"]}
    )
    people = await _lookup_people(
        identity, org_id, {c.data["manager_email"] for c in checked.values() if c.data["manager_email"]}
    )
    contracts = await _lookup_contracts(
        revenue, org_id, {c.data["contract_no"] for c in checked.values() if c.data["contract_no"]}
    )
    contract_holders = await _projects_by_contract(session, org_id, {c.id for c in contracts.values()})

    file_customers: Optional[CustomerImportAnswer] = None
    if job.customer_import_id is not None:
        if revenue is None:
            raise RevenueUnavailableError("The customers of this file could not be checked just now. Try again in a moment.")
        tokens = sorted({c.data["customer_code"] for c in checked.values() if c.data["customer_code"]})
        file_customers = await revenue.customer_import(org_id, job.customer_import_id, tokens)
        if tokens and file_customers.checked_rows < file_customers.total_rows:
            raise CustomerImportNotCheckedError(file_customers.checked_rows, file_customers.total_rows)

    refs = {c.data["external_ref"] for c in checked.values() if c.data["external_ref"]}
    codes_lower = {c.data["code"].lower() for c in checked.values() if c.data["code"]}

    existing_by_ref: dict[str, WorkUnit] = {}
    if refs:
        found_ref = (
            await session.execute(select(WorkUnit).where(WorkUnit.organization_id == org_id, WorkUnit.external_ref.in_(refs)))
        ).scalars()
        existing_by_ref = {w.external_ref: w for w in found_ref if w.external_ref}

    existing_by_code: dict[str, WorkUnit] = {}
    if codes_lower:
        found_code = (
            await session.execute(select(WorkUnit).where(WorkUnit.organization_id == org_id, func.lower(WorkUnit.code).in_(codes_lower)))
        ).scalars()
        existing_by_code = {w.code.lower(): w for w in found_code}

    # Prior rows in this import file for intra-file duplicate detection across batches.
    prior_refs: dict[str, int] = {}
    prior_codes: dict[str, int] = {}
    prior_contracts: dict[str, int] = {}
    if refs or codes_lower or contracts:
        prior = (
            await session.execute(
                select(ProjectImportRow)
                .where(ProjectImportRow.import_id == job.id, ProjectImportRow.row_no.not_in(row_nos))
                .order_by(ProjectImportRow.row_no)
            )
        ).scalars()
        for pr in prior:
            if pr.external_ref and pr.external_ref in refs:
                prior_refs.setdefault(pr.external_ref, pr.row_no)
            pcode = ((pr.data or {}).get("code") or "").lower()
            if pcode and pcode in codes_lower:
                prior_codes.setdefault(pcode, pr.row_no)
            pcontract = (pr.data or {}).get("contract_id")
            if pcontract and pr.action != "error":
                prior_contracts.setdefault(pcontract, pr.row_no)

    first_ref: dict[str, int] = {}
    first_code: dict[str, int] = {}
    first_contract: dict[str, int] = {}
    kept: list[ProjectImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        wt = types_by_code.get(data["type_code"])
        if wt is None:
            row.error("type_code", f"Unknown project type '{data['type_code']}'.")
        else:
            data["work_unit_type_id"] = str(wt.id)
            if data["billable"] is None:
                data["billable"] = wt.requires_client

        ccode = data["customer_code"]
        if ccode and file_customers is not None:
            _file_customer(row, data, ccode, customers.get(ccode.lower()), file_customers.codes.get(ccode.strip().lower()))
        elif ccode:
            cust = customers.get(ccode.lower())
            if cust is None:
                row.error("customer_code", f"No customer has code '{ccode}': import customers first.")
            else:
                data["client_id"] = str(cust.id)
                data["customer_code"] = cust.code
        elif wt and wt.requires_client:
            row.error("customer_code", f"Projects of type '{wt.code}' require a customer_code.")

        ucode = data["owning_unit_code"]
        if ucode:
            unit = units.get(ucode.lower())
            if unit is None:
                row.error("owning_unit_code", f"No department or team has code '{ucode}'.")
            elif unit.status != "active":
                row.error("owning_unit_code", f"Unit '{ucode}' is {unit.status} and cannot own imported projects.")
            else:
                data["owning_unit_id"] = str(unit.id)
        else:
            row.warn("owning_unit_code", "No owning_unit_code: project will not belong to a team.")

        if data["manager_email"]:
            mgr = people.get(data["manager_email"])
            if mgr is None:
                row.warn("manager_email", f"No active person has email {data['manager_email']}: left without a manager.")
            else:
                data["manager_user_id"] = str(mgr)

        ref = data["external_ref"]
        action = "create"
        existing_id: Optional[uuid.UUID] = None  # one-file mode: the project a skipped row stands for
        if ref:
            other = prior_refs.get(ref) or first_ref.get(ref)
            if other is not None:
                row.error("external_ref", f"Row {other} already has external_ref '{ref}'.")
            first_ref.setdefault(ref, row_no)
            if ref in existing_by_ref:
                action = "update" if job.update_existing else "skip"
                verb = "updated" if job.update_existing else "skipped"
                row.warn("external_ref", f"Already imported as {existing_by_ref[ref].code}: it will be {verb}.")
                if job.skip_existing:
                    existing_id = existing_by_ref[ref].id
                    if data.get("customer_pending") or str(existing_by_ref[ref].client_id or "") != (data.get("client_id") or ""):
                        # The file's payments and costs would go to the other customer's project.
                        row.error("external_ref", f"'{ref}' is already the project {existing_by_ref[ref].code}, which belongs to another customer.")

        code_lower = data["code"].lower() if data["code"] else None
        if code_lower:
            other_c = prior_codes.get(code_lower) or first_code.get(code_lower)
            if other_c is not None:
                row.error("code", f"Row {other_c} already uses code '{data['code']}'.")
            first_code.setdefault(code_lower, row_no)
            existing_c = existing_by_code.get(code_lower)
            if existing_c and (not ref or existing_c.id != getattr(existing_by_ref.get(ref), "id", None)):
                same_problem = _same_project_problem(existing_c, data) if job.skip_existing else None
                if not job.skip_existing:
                    row.error("code", f"Project code '{data['code']}' already belongs to '{existing_c.name}'.")
                elif same_problem is not None:
                    row.error("code", same_problem)
                elif not row.errors:
                    action, existing_id = "skip", existing_c.id
                    row.warn("code", f"Already there as {existing_c.code} with this customer and name: skipped.")

        # A skipped row changes nothing, so its contract isn't checked.
        if data["contract_no"] and action != "skip":
            contract = contracts.get(data["contract_no"].lower())
            existing_unit = existing_by_ref.get(ref) if ref and action == "update" else None
            other_row = None
            if contract is not None:
                other_row = prior_contracts.get(str(contract.id)) or first_contract.get(str(contract.id))
            _check_contract(
                row, data, contract, existing_unit,
                contract_holders.get(contract.id) if contract else None, other_row,
            )
            if data["contract_id"]:
                first_contract.setdefault(data["contract_id"], row_no)

        kept.append(
            ProjectImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ref,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                work_unit_id=existing_id if not row.errors and action == "skip" else None,
            )
        )
    return kept


async def _check_milestone_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    job: ProjectImport,
    by_row_no: dict[int, ProjectImportRowInput],
    row_nos: set[int],
) -> list[ProjectImportRow]:
    today = _now().date()
    checked = {row_no: check_milestone_values(r.values, today) for row_no, r in by_row_no.items()}

    project_codes = {c.data["project_code"] for c in checked.values() if c.data["project_code"]}
    projects_by_code: dict[str, WorkUnit] = {}
    projects_by_ref: dict[str, WorkUnit] = {}
    if project_codes:
        lower_pcodes = {c.lower() for c in project_codes}
        found = (
            await session.execute(
                select(WorkUnit).where(
                    WorkUnit.organization_id == org_id,
                    or_(func.lower(WorkUnit.code).in_(lower_pcodes), WorkUnit.external_ref.in_(project_codes)),
                )
            )
        ).scalars().all()
        for w in found:
            projects_by_code[w.code.lower()] = w
            if w.external_ref:
                projects_by_ref[w.external_ref] = w

    project_ids = {w.id for w in projects_by_code.values()}
    existing_ms: dict[tuple[uuid.UUID, str], Milestone] = {}
    if project_ids:
        ms_rows = (await session.execute(select(Milestone).where(Milestone.work_unit_id.in_(project_ids)))).scalars()
        existing_ms = {(m.work_unit_id, m.code.lower()): m for m in ms_rows}

    prior_keys: dict[tuple[str, str], int] = {}
    prior_rows = (
        await session.execute(
            select(ProjectImportRow)
            .where(ProjectImportRow.import_id == job.id, ProjectImportRow.row_no.not_in(row_nos))
            .order_by(ProjectImportRow.row_no)
        )
    ).scalars()
    for pr in prior_rows:
        pdata = pr.data or {}
        if pdata.get("work_unit_id") and pdata.get("code"):
            prior_keys.setdefault((pdata["work_unit_id"], pdata["code"].lower()), pr.row_no)

    batch_keys: dict[tuple[str, str], int] = {}
    kept: list[ProjectImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        pcode = data["project_code"]
        unit: Optional[WorkUnit] = None
        if pcode:
            unit = projects_by_code.get(pcode.lower()) or projects_by_ref.get(pcode)
            if unit is None:
                row.error("project_code", f"No project has code '{pcode}': import projects first.")
            else:
                data["work_unit_id"] = str(unit.id)

        action = "create"
        if unit is not None and data["code"]:
            key = (str(unit.id), data["code"].lower())
            other = prior_keys.get(key) or batch_keys.get(key)
            if other is not None:
                row.error("code", f"Row {other} already defines milestone '{data['code']}' on project {unit.code}.")
            batch_keys.setdefault(key, row_no)
            if (unit.id, data["code"].lower()) in existing_ms:
                existing_row = existing_ms[(unit.id, data["code"].lower())]
                if job.update_existing and existing_row.ongoing:
                    row.error("code", f"Milestone '{data['code']}' on {unit.code} is an ongoing stream and cannot be updated from CSV.")
                else:
                    action = "update" if job.update_existing else "skip"
                    verb = "updated" if job.update_existing else "skipped"
                    row.warn("code", f"Milestone '{data['code']}' already exists on {unit.code}: it will be {verb}.")

        kept.append(
            ProjectImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=data["external_ref"],
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                work_unit_id=unit.id if unit is not None else None,
            )
        )
    return kept


# --- Importing -----------------------------------------------------------------------------


async def run(
    session: AsyncSession,
    actor: Actor,
    import_id: uuid.UUID,
    skip_errors: bool,
    people_cost: Optional[PeopleCostClient] = None,
    revenue: Optional[RevenueClient] = None,
) -> ProjectImport:
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise ProjectImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise ProjectImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise ProjectImportHasErrorsError(summary.error_rows)

    if job.kind == "team":
        from services import team_cost_import  # it builds on this module

        return await team_cost_import.run(session, people_cost, actor, job)

    try:
        if job.customer_import_id is not None:
            await _resolve_pending_customers(session, revenue, job)
        async with session.begin_nested():
            created, updated, skipped = await _write_rows(session, actor, job)
    except Stop as stop:
        return _stopped(job, str(stop))
    except (SQLAlchemyError, ValueError) as exc:
        job.status = "failed"
        job.failure = f"Import failed cleanly and nothing was imported ({type(exc).__name__})."
        job.finished_at = _now()
        job.version += 1
        return job

    job.status = "imported"
    job.created = created
    job.updated = updated
    job.skipped = skipped
    job.finished_at = _now()
    job.version += 1
    return job


def _stopped(job: ProjectImport, reason: str) -> ProjectImport:
    """The file changed under the import since it was checked: nothing was written, the job is closed as failed."""
    job.status = "failed"
    job.failure = f"{STOPPED}{reason}"
    job.finished_at = _now()
    job.version += 1
    return job


async def _resolve_pending_customers(session: AsyncSession, revenue: Optional[RevenueClient], job: ProjectImport) -> None:
    """
    The customers of the same file must be imported first (409, the job stays open). Then every customer that was only
    in the file when the projects were checked is asked for again and becomes the real customer the customer import
    made or matched, and one that was there already must still be the same customer; anything missing, failed or no
    longer the row it was stops the run (Stop) with nothing written.
    """
    if revenue is None:
        raise RevenueUnavailableError("The customers of this file could not be checked just now. Try again in a moment.")
    rows = list(
        (
            await session.execute(
                select(ProjectImportRow).where(ProjectImportRow.import_id == job.id).order_by(ProjectImportRow.row_no)
            )
        ).scalars()
    )
    pending = [r for r in rows if (r.data or {}).get("customer_pending") and r.action in ("create", "update")]
    matched = [r for r in rows if (r.data or {}).get("customer_matched") and r.action in ("create", "update")]
    tokens = sorted({r.data["customer_pending"]["code"] for r in pending} | {r.data["customer_matched"] for r in matched})
    answer = await revenue.customer_import(job.organization_id, job.customer_import_id, tokens)
    if answer.import_status != "imported":
        raise CustomerImportNotRunError(answer.import_status)
    for row in matched:
        code = row.data["customer_matched"]
        found = answer.codes.get(code.strip().lower())
        if found is None or found.status != "exists" or str(found.client_id) != row.data["client_id"]:
            raise Stop(f"Row {row.row_no}: the customer '{code}' is no longer there. Check the file again.")
    resolved: list[tuple[ProjectImportRow, dict]] = []
    for row in pending:
        wanted = row.data["customer_pending"]
        found = answer.codes.get(wanted["code"].strip().lower())
        label = f"Row {row.row_no}: "
        if found is None or found.status == "unknown":
            raise Stop(f"{label}the customer '{wanted['code']}' is no longer there. Check the file again.")
        if found.status != "exists" or found.client_id is None:
            raise Stop(f"{label}the customer '{wanted['code']}' was not imported. Check the file again.")
        if found.row_no != wanted["row_no"]:
            raise Stop(f"{label}the customers of the file have changed since the projects were checked. Check the file again.")
        resolved.append((row, {**row.data, "client_id": str(found.client_id), "customer_code": found.client_code or wanted["code"], "customer_pending": None}))
    for row, data in resolved:  # nothing is touched unless every customer is there
        row.data = data


async def _write_rows(session: AsyncSession, actor: Actor, job: ProjectImport) -> tuple[int, int, int]:
    if job.kind == "milestones":
        return await _write_milestones(session, actor, job)
    return await _write_projects(session, actor, job)


def _d(val: Optional[str]) -> Optional[date]:
    return date.fromisoformat(val) if val else None


async def _link_contract(session: AsyncSession, unit: WorkUnit, data: dict) -> str:
    """An updated project not yet linked takes the row's contract, and so do its workstreams, each
    keeping a sale it already has (as PUT /work-units/{id}/contract). Returns the history's words."""
    if not data.get("contract_id") or unit.contract_id is not None:
        return ""
    contract_id = uuid.UUID(data["contract_id"])
    deal_id = uuid.UUID(data["deal_id"]) if data.get("deal_id") else None
    workstreams = (
        await session.execute(
            select(WorkUnit).where(WorkUnit.organization_id == unit.organization_id, WorkUnit.parent_work_unit_id == unit.id)
        )
    ).scalars().all()
    for linked in (unit, *workstreams):
        linked.contract_id = contract_id
        linked.deal_id = linked.deal_id or deal_id
        if linked is not unit:
            linked.version += 1
    return f" Linked to contract {data['contract_no']}."


async def _write_projects(session: AsyncSession, actor: Actor, job: ProjectImport) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(ProjectImportRow).where(ProjectImportRow.import_id == job.id).order_by(ProjectImportRow.row_no)
            )
        ).scalars()
    )
    existing = list(
        (await session.execute(select(WorkUnit).where(WorkUnit.organization_id == actor.organization_id))).scalars()
    )
    by_ref = {w.external_ref: w for w in existing if w.external_ref}
    used_codes = {w.code.lower() for w in existing}
    explicit_create_codes = {
        (r.data or {}).get("code", "").lower()
        for r in rows
        if r.action not in ("skip", "error", "update") and (r.data or {}).get("code")
    }
    auto_code_count = sum(
        1 for r in rows if r.action not in ("skip", "error", "update") and not (r.data or {}).get("code")
    )
    reserved_codes = iter(
        await reserve_work_unit_codes(
            session,
            actor.organization_id,
            auto_code_count,
            used_codes | explicit_create_codes,
        )
    )

    created = updated = skipped = 0
    for row in rows:
        data = row.data or {}
        if row.action in ("skip", "error"):
            row.outcome = "skipped"
            skipped += 1
            continue

        if row.action == "update":
            unit = by_ref.get(row.external_ref) if row.external_ref else None
            if unit is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            unit.name = data["name"]
            if data.get("objective") is not None:
                unit.objective = data["objective"]
            unit.planned_start = _d(data.get("planned_start"))
            unit.planned_end = _d(data.get("planned_end"))
            unit.actual_start = _d(data.get("actual_start"))
            unit.actual_end = _d(data.get("actual_end"))
            unit.priority = data["priority"]
            if data.get("billable") is not None:
                unit.billable = bool(data["billable"])
            # A blank cell never clears what is saved.
            if data.get("agreed_price") is not None:
                unit.agreed_price = Decimal(data["agreed_price"])
            if data.get("agreed_gst_pct") is not None:
                unit.agreed_gst_pct = Decimal(data["agreed_gst_pct"])
            unit.attributes = {**(unit.attributes or {}), "imported": {"file": job.file_name, "row": row.row_no, **(data.get("imported") or {})}}
            linked = await _link_contract(session, unit, data)
            unit.version += 1
            session.add(
                StatusHistory(
                    work_unit_id=unit.id,
                    from_status=unit.status,
                    to_status=unit.status,
                    changed_by=actor.user_id,
                    reason=f"Updated from {job.file_name} (row {row.row_no}, old ref {row.external_ref}).{linked}",
                )
            )
            row.work_unit_id = unit.id
            row.outcome = "updated"
            updated += 1
            continue

        code = data.get("code")
        if not code:
            code = next(reserved_codes)
        used_codes.add(code.lower())

        unit = WorkUnit(
            id=uuid.uuid4(),
            organization_id=actor.organization_id,
            code=code,
            external_ref=row.external_ref,
            name=data["name"],
            objective=data.get("objective"),
            work_unit_type_id=uuid.UUID(data["work_unit_type_id"]),
            template_version_id=None,  # Q5: never install a template
            setup_requested_at=None,
            owning_unit_id=uuid.UUID(data["owning_unit_id"]) if data.get("owning_unit_id") else None,
            client_id=uuid.UUID(data["client_id"]) if data.get("client_id") else None,
            contract_id=uuid.UUID(data["contract_id"]) if data.get("contract_id") else None,
            deal_id=uuid.UUID(data["deal_id"]) if data.get("deal_id") else None,
            manager_user_id=uuid.UUID(data["manager_user_id"]) if data.get("manager_user_id") else None,
            planned_start=_d(data.get("planned_start")),
            planned_end=_d(data.get("planned_end")),
            actual_start=_d(data.get("actual_start")),
            actual_end=_d(data.get("actual_end")),
            status=data["status"],
            priority=data["priority"],
            billable=True if data.get("billable") is None else bool(data["billable"]),
            currency=data["currency"],
            progress_pct=float(data.get("progress_pct") or 0.0),
            agreed_price=Decimal(data["agreed_price"]) if data.get("agreed_price") is not None else None,
            agreed_gst_pct=Decimal(data["agreed_gst_pct"]) if data.get("agreed_gst_pct") is not None else None,
            health="green",
            attributes={"imported": {"file": job.file_name, "row": row.row_no, **(data.get("imported") or {})}},
            version=1,
        )
        session.add(unit)
        if row.external_ref:
            by_ref[row.external_ref] = unit
        session.add(
            StatusHistory(
                work_unit_id=unit.id,
                from_status=None,
                to_status=unit.status,
                changed_by=actor.user_id,
                reason=(
                    f"Imported from {job.file_name} (row {row.row_no}"
                    f"{', old ref ' + row.external_ref if row.external_ref else ''})."
                    f"{' Linked to contract ' + data['contract_no'] + '.' if data.get('contract_id') else ''}"
                ),
            )
        )
        row.work_unit_id = unit.id
        row.outcome = "created"
        created += 1

    await session.flush()
    return created, updated, skipped


async def _write_milestones(session: AsyncSession, actor: Actor, job: ProjectImport) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(ProjectImportRow).where(ProjectImportRow.import_id == job.id).order_by(ProjectImportRow.row_no)
            )
        ).scalars()
    )
    unit_ids = {r.work_unit_id for r in rows if r.work_unit_id}
    units_by_id: dict[uuid.UUID, WorkUnit] = {}
    existing_ms: dict[tuple[uuid.UUID, str], Milestone] = {}
    next_seq: dict[uuid.UUID, int] = {}
    if unit_ids:
        for w in (await session.execute(select(WorkUnit).where(WorkUnit.id.in_(unit_ids)))).scalars():
            units_by_id[w.id] = w
            next_seq[w.id] = 1
        for ms in (await session.execute(select(Milestone).where(Milestone.work_unit_id.in_(unit_ids)))).scalars():
            existing_ms[(ms.work_unit_id, ms.code.lower())] = ms
            next_seq[ms.work_unit_id] = max(next_seq.get(ms.work_unit_id, 1), ms.seq + 1)

    created = updated = skipped = 0
    for row in rows:
        data = row.data or {}
        if row.action in ("skip", "error") or not row.work_unit_id:
            row.outcome = "skipped"
            skipped += 1
            continue
        unit = units_by_id.get(row.work_unit_id)
        if unit is None:
            row.outcome = "skipped"
            skipped += 1
            continue

        key = (unit.id, data["code"].lower())
        if row.action == "update":
            ms = existing_ms.get(key)
            if ms is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            ms.name = data["name"]
            ms.planned_start = _d(data.get("planned_start"))
            ms.planned_date = _d(data["planned_date"])
            ms.forecast_date = _d(data.get("forecast_date"))
            ms.actual_date = _d(data.get("actual_date"))
            ms.weight = float(data.get("weight") or 0.0)
            ms.is_billing_milestone = bool(data.get("is_billing_milestone"))
            ms.requires_client_acceptance = bool(data.get("requires_client_acceptance"))
            row.milestone_id = ms.id
            row.outcome = "updated"
            updated += 1
            session.add(
                StatusHistory(
                    work_unit_id=unit.id,
                    from_status=unit.status,
                    to_status=unit.status,
                    changed_by=actor.user_id,
                    reason=f"Milestone {ms.code} updated from {job.file_name} (row {row.row_no}).",
                )
            )
            continue

        seq = data.get("seq")
        if seq is None:
            seq = next_seq.get(unit.id, 1)
            next_seq[unit.id] = seq + 1
        else:
            next_seq[unit.id] = max(next_seq.get(unit.id, 1), seq + 1)

        ms = Milestone(
            id=uuid.uuid4(),
            work_unit_id=unit.id,
            code=data["code"],
            name=data["name"],
            seq=seq,
            weight=float(data.get("weight") or 0.0),
            planned_start=_d(data.get("planned_start")),
            planned_date=_d(data["planned_date"]),
            forecast_date=_d(data.get("forecast_date")),
            actual_date=_d(data.get("actual_date")),
            is_billing_milestone=bool(data.get("is_billing_milestone")),
            requires_client_acceptance=bool(data.get("requires_client_acceptance")),
            status=data["status"],
        )
        session.add(ms)
        existing_ms[key] = ms
        row.milestone_id = ms.id
        row.outcome = "created"
        created += 1
        session.add(
            StatusHistory(
                work_unit_id=unit.id,
                from_status=unit.status,
                to_status=unit.status,
                changed_by=actor.user_id,
                reason=f"Milestone {ms.code} imported from {job.file_name} (row {row.row_no}).",
            )
        )

    await session.flush()
    return created, updated, skipped
