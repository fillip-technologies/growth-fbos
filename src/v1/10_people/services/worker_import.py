"""
People check-first CSV imports (I6: people; D-6/D-7/D-8 extend kinds cleanly for leave_balances,
salary_structures, and bank_details).

Rules:
- Every row is checked in batches <= 500 without writing to employee tables; then `/run`
  writes all checked rows together in one transaction.
- Decision Q2: Records only by default (`create_login=no`). With `create_login=yes`, creates
  the Identity user without sending an invitation email; exited staff NEVER get a login.
- Manager references resolve in a second pass after workers exist so row order does not fail.
- Writes one `imported` timeline event per created/updated employee and sends zero notifications.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Optional
import uuid

from fastapi import status
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import PeopleServiceError, ValidationFailedError
from models.absence import LeaveAccrualLedger, LeavePlan
from models.payroll import SalaryStructure
from models.worker import SensitiveAccessLog, Worker, WorkerBankAccount, WorkerTimelineEvent
from models.worker_import import WorkerImport, WorkerImportRow
from models.worker_post import WorkerPost
from schemas.worker_import import (
    ColumnFormat,
    RowProblem,
    StartedByRef,
    WorkerImportCreate,
    WorkerImportFormat,
    WorkerImportKind,
    WorkerImportResponse,
    WorkerImportRowInput,
    WorkerImportRowResponse,
    WorkerImportRowsPage,
)
from services import crypto
from services.codes import reserve_worker_codes
from services.document_catalog import ACCOUNT_RE, IFSC_RE
from services.identity_client import Actor, IdentityClient, IdentityOrgUnit

MAX_FILE_ROWS = 10_000
MAX_BATCH_ROWS = 500
LOOKUP_BATCH_SIZE = 200
DATE_FORMATS = ["YYYY-MM-DD", "DD/MM/YYYY"]
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_CHARACTERS = re.compile(r"^[\d\s+\-().]+$")
_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.]*$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INDIAN_DATE = re.compile(r"^\d{2}/\d{2}/\d{4}$")

EMPLOYMENT_TYPES = ("full_time", "part_time", "contractor", "intern", "freelancer")
WORKER_STATUSES = ("active", "probation", "on_leave", "noticed", "exited")
BOOL_YES = {"yes", "y", "true", "1"}
BOOL_NO = {"no", "n", "false", "0", ""}


class WorkerImportNotFoundError(PeopleServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "WORKER_IMPORT_NOT_FOUND", f"Worker import '{import_id}' not found")


class WorkerImportClosedError(PeopleServiceError):
    def __init__(self, import_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "WORKER_IMPORT_CLOSED",
            f"This import is already {import_status}. Start a new import to bring the file in again.",
        )


class WorkerImportTooManyRowsError(PeopleServiceError):
    def __init__(self, total_rows: int) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "WORKER_IMPORT_TOO_MANY_ROWS",
            f"This import was started for {total_rows} rows, and more were sent.",
        )


class WorkerImportNotCheckedError(PeopleServiceError):
    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "WORKER_IMPORT_NOT_CHECKED",
            f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
        )


class WorkerImportHasErrorsError(PeopleServiceError):
    def __init__(self, error_rows: int, detail_note: Optional[str] = None) -> None:
        base = f"{error_rows} row(s) have errors. Fix them or pass skip_errors=true."
        super().__init__(
            status.HTTP_409_CONFLICT,
            "WORKER_IMPORT_HAS_ERRORS",
            f"{base} {detail_note}" if detail_note else base,
        )


class WorkerImportFailedError(PeopleServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "WORKER_IMPORT_FAILED",
            "The import failed and nothing was imported. Try again; if it fails again, tell your administrator.",
        )


PEOPLE_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="external_ref", label="External reference", required="no", example="OLD-EMP-101",
                 description="Employee id in the earlier system. Re-importing matches it instead of duplicating."),
    ColumnFormat(key="worker_code", label="Employee code", required="no", example="EMP-101",
                 description="Unique employee code (generated as EMP-YYYY-NNNN when blank)."),
    ColumnFormat(key="first_name", label="First name", required="yes", example="Priya",
                 description="Employee first name (or provide full 'name' column)."),
    ColumnFormat(key="last_name", label="Last name", required="no", example="Sharma",
                 description="Employee last name."),
    ColumnFormat(key="work_email", label="Work email", required="yes", example="priya@company.in",
                 description="Unique work email address."),
    ColumnFormat(key="personal_email", label="Personal email", required="no", example="priya.p@gmail.com",
                 description="Optional personal email."),
    ColumnFormat(key="phone", label="Phone", required="no", example="9876543210",
                 description="Phone number (10-digit numbers have +91 added)."),
    ColumnFormat(key="date_of_birth", label="Date of birth", required="no", example="1994-07-12",
                 description="Birth date (YYYY-MM-DD or DD/MM/YYYY)."),
    ColumnFormat(key="gender", label="Gender", required="no", example="female",
                 description="Optional gender label."),
    ColumnFormat(key="unit_code", label="Department / unit code", required="no", example="SALES",
                 description="Code of the employee's department or team."),
    ColumnFormat(key="designation", label="Designation", required="yes", example="Senior Engineer",
                 description="Job role / designation title."),
    ColumnFormat(key="job_title", label="Job title", required="no", example="Backend Engineer",
                 description="Specific job title; defaults to designation."),
    ColumnFormat(key="manager_code", label="Manager code", required="no", example="EMP-001",
                 description="worker_code or external_ref of reporting manager (resolved in second pass)."),
    ColumnFormat(key="employment_type", label="Employment type", required="no", allowed=list(EMPLOYMENT_TYPES),
                 example="full_time", description="Defaults to full_time."),
    ColumnFormat(key="status", label="Status", required="no", allowed=list(WORKER_STATUSES), example="active",
                 description="active, probation, on_leave, noticed, or exited; defaults to active."),
    ColumnFormat(key="date_of_joining", label="Date of joining", required="yes", example="2023-04-01",
                 description="Joining date (YYYY-MM-DD or DD/MM/YYYY), not in the future."),
    ColumnFormat(key="probation_end_date", label="Probation end date", required="no", example="2023-10-01",
                 description="On or after date_of_joining."),
    ColumnFormat(key="confirmation_date", label="Confirmation date", required="no", example="2023-10-02",
                 description="On or after date_of_joining."),
    ColumnFormat(key="resignation_date", label="Resignation date", required="no", example="2025-11-01",
                 description="On or after date_of_joining, not in the future."),
    ColumnFormat(key="last_working_date", label="Last working date", required="no", example="2025-12-31",
                 description="On or after date_of_joining."),
    ColumnFormat(key="create_login", label="Create login", required="no", allowed=["yes", "no"], example="no",
                 description="Create a login without sending an invite; defaults to no. Ignored for exited staff."),
]

PEOPLE_FORMAT = WorkerImportFormat(
    kind="people",
    columns=PEOPLE_COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with the column names in the first row.",
        "One employee per row (at most 10,000 rows per file).",
        "By default only employee records are imported (`create_login=no`); setting `create_login=yes` creates logins without sending invitation emails.",
        "Exited employees (`status=exited`) never get a login.",
        "Manager references (`manager_code`) are resolved in a second pass, so managers may appear anywhere in the file.",
    ],
    template_csv="\n".join([
        "external_ref,worker_code,first_name,last_name,work_email,phone,unit_code,designation,manager_code,employment_type,status,date_of_joining,create_login",
        "EXT-1,EMP-001,Asha,Rao,asha@company.in,9876543210,SALES,Head of Sales,,full_time,active,2022-01-10,no",
        "EXT-2,EMP-002,Vikram,Sen,vikram@company.in,9811122233,SALES,Account Executive,EMP-001,full_time,active,15/06/2024,no",
    ]) + "\n",
)

LEAVE_BALANCE_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="external_ref", label="External reference", required="no", example="LB-101",
                 description="Optional import row reference."),
    ColumnFormat(key="worker_code", label="Employee code", required="no", example="EMP-001",
                 description="Employee code or external_ref (give worker_code or work_email)."),
    ColumnFormat(key="work_email", label="Work email", required="no", example="asha@company.in",
                 description="Employee work email used when worker_code is blank."),
    ColumnFormat(key="leave_plan_code", label="Leave plan code", required="yes", example="ANNUAL",
                 description="Code of an active leave plan."),
    ColumnFormat(key="days", label="Opening days", required="yes", example="12.5",
                 description="Opening balance in days (0 to 365)."),
    ColumnFormat(key="effective_date", label="Effective date", required="yes", example="2026-01-01",
                 description="Opening balance date (YYYY-MM-DD or DD/MM/YYYY), not in future."),
    ColumnFormat(key="description", label="Description", required="no", example="Carryover from 2025",
                 description="Note stored on the ledger entry."),
]

LEAVE_BALANCE_FORMAT = WorkerImportFormat(
    kind="leave_balances",
    columns=LEAVE_BALANCE_COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with the column names in the first row.",
        "One (employee, leave plan) opening balance per row (at most 10,000 rows).",
        "Import employees and configure leave plans before importing opening balances.",
        "Writes an `opening_balance` entry in LeaveAccrualLedger.",
    ],
    template_csv="\n".join([
        "external_ref,worker_code,work_email,leave_plan_code,days,effective_date,description",
        "LB-1,EMP-001,,ANNUAL,12.5,2026-01-01,Opening balance from prior HRMS",
    ]) + "\n",
)

SALARY_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="external_ref", label="External reference", required="no", example="SAL-101",
                 description="Optional reference id."),
    ColumnFormat(key="worker_code", label="Employee code", required="no", example="EMP-001",
                 description="Employee code or external_ref (give worker_code or work_email)."),
    ColumnFormat(key="work_email", label="Work email", required="no", example="asha@company.in",
                 description="Employee work email used when worker_code is blank."),
    ColumnFormat(key="currency", label="Currency", required="no", example="INR",
                 description="3-letter currency code; defaults to INR."),
    ColumnFormat(key="basic_salary", label="Basic salary", required="yes", example="40000",
                 description="Monthly basic salary."),
    ColumnFormat(key="hra", label="HRA", required="no", example="16000",
                 description="Monthly HRA; defaults to 0."),
    ColumnFormat(key="special_allowance", label="Special allowance", required="no", example="14000",
                 description="Monthly special allowance; defaults to 0."),
    ColumnFormat(key="pf_deduction", label="PF deduction", required="no", example="1800",
                 description="Monthly PF deduction; defaults to 0."),
    ColumnFormat(key="pt_deduction", label="PT deduction", required="no", example="200",
                 description="Monthly PT deduction; defaults to 0."),
    ColumnFormat(key="tds_tax", label="Monthly TDS", required="no", example="3500",
                 description="Monthly TDS; defaults to 0."),
    ColumnFormat(key="gross_monthly", label="Gross monthly", required="no", example="70000",
                 description="Defaults to basic + hra + special_allowance."),
    ColumnFormat(key="annual_ctc", label="Annual CTC", required="no", example="840000",
                 description="Defaults to gross_monthly * 12."),
    ColumnFormat(key="effective_from", label="Effective from", required="yes", example="2026-04-01",
                 description="Start date (YYYY-MM-DD or DD/MM/YYYY)."),
    ColumnFormat(key="is_current", label="Is current", required="no", allowed=["yes", "no"], example="yes",
                 description="Mark active current compensation; defaults to yes."),
]

SALARY_FORMAT = WorkerImportFormat(
    kind="salary_structures",
    columns=SALARY_COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with column names in the first row.",
        "One (employee, effective_from) salary structure per row (at most 10,000 rows).",
        "Setting is_current=yes marks earlier structures on that employee as not current.",
    ],
    template_csv="\n".join([
        "external_ref,worker_code,work_email,currency,basic_salary,hra,special_allowance,pf_deduction,pt_deduction,tds_tax,effective_from,is_current",
        "SAL-1,EMP-001,,INR,40000,16000,14000,1800,200,3500,2026-04-01,yes",
    ]) + "\n",
)

BANK_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="external_ref", label="External reference", required="no", example="BNK-101",
                 description="Optional reference id."),
    ColumnFormat(key="worker_code", label="Employee code", required="no", example="EMP-001",
                 description="Employee code or external_ref (give worker_code or work_email)."),
    ColumnFormat(key="work_email", label="Work email", required="no", example="asha@company.in",
                 description="Employee work email used when worker_code is blank."),
    ColumnFormat(key="account_holder_name", label="Account holder name", required="yes", example="Asha Rao",
                 description="Beneficiary name on the bank account."),
    ColumnFormat(key="bank_name", label="Bank name", required="yes", example="HDFC Bank",
                 description="Bank name."),
    ColumnFormat(key="branch", label="Branch", required="no", example="Indiranagar",
                 description="Branch name."),
    ColumnFormat(key="account_number", label="Account number", required="yes", example="50100123456789",
                 description="9 to 18 digit account number (encrypted at rest and never echoed back)."),
    ColumnFormat(key="ifsc", label="IFSC", required="yes", example="HDFC0001234",
                 description="11-character IFSC code (e.g. HDFC0001234)."),
    ColumnFormat(key="account_type", label="Account type", required="no", allowed=["savings", "current"], example="savings",
                 description="savings or current; defaults to savings."),
    ColumnFormat(key="upi_id", label="UPI ID", required="no", example="asha@hdfcbank",
                 description="Optional UPI address."),
    ColumnFormat(key="is_primary", label="Primary account", required="no", allowed=["yes", "no"], example="no",
                 description="Set as primary salary payout account; first account is primary automatically."),
]

BANK_FORMAT = WorkerImportFormat(
    kind="bank_details",
    columns=BANK_COLUMNS,
    date_formats=[],
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with column names in the first row.",
        "One bank account per row (at most 10,000 rows).",
        "Account numbers are encrypted immediately and masked (•••• last4) in check responses and never appear in errors.",
    ],
    template_csv="\n".join([
        "external_ref,worker_code,work_email,account_holder_name,bank_name,branch,account_number,ifsc,account_type,upi_id,is_primary",
        "BNK-1,EMP-001,,Asha Rao,HDFC Bank,Indiranagar,50100123456789,HDFC0001234,savings,,yes",
    ]) + "\n",
)


ATTENDANCE_FORMAT = WorkerImportFormat(
    kind="attendance",
    columns=[
        ColumnFormat(key="emp_code", label="Emp Code", required="yes", example="1",
                     description="Machine attendance code stored on the employee record."),
        ColumnFormat(key="emp_name", label="Emp Name", required="no", example="Asha Rao",
                     description="Optional name cross-check (mismatch shows a warning only)."),
    ],
    date_formats=[],
    max_rows=500,
    max_batch_rows=500,
    rules=[
        "Monthly grid export (.xls, .xlsx, or .csv) parsed on the server from the 'Emp Code' header row and day columns 1–31.",
        "Up to 500 employees, 31 day columns, and 2 MB upload size.",
        "Approved leave and app clock-in days are protected; earlier imported days are replaced only when chosen.",
    ],
    template_csv="",
)


def format_for(kind: WorkerImportKind) -> WorkerImportFormat:
    if kind == "people":
        return PEOPLE_FORMAT
    if kind == "leave_balances":
        return LEAVE_BALANCE_FORMAT
    if kind == "salary_structures":
        return SALARY_FORMAT
    if kind == "bank_details":
        return BANK_FORMAT
    if kind == "attendance":
        return ATTENDANCE_FORMAT
    raise WorkerImportNotFoundError(uuid.UUID(int=0))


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


def _phone(row: CheckedRow, raw: str) -> Optional[str]:
    if not _PHONE_CHARACTERS.match(raw):
        row.error("phone", f"'{raw}' is not a phone number.")
        return None
    digits = re.sub(r"\D", "", raw)
    if not 7 <= len(digits) <= 15:
        row.error("phone", f"'{raw}' needs 7 to 15 digits.")
        return None
    if raw.startswith("+"):
        return f"+{digits}"
    if len(digits) == 10:
        row.warn("phone", f"+91 added: {raw} is stored as +91{digits}.")
        return f"+91{digits}"
    return digits


def check_people_values(values: dict[str, Optional[str]], today: date) -> CheckedRow:
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", 100)
    if data["external_ref"] is None:
        row.warn("external_ref", "No external_ref: importing this file again would add this employee twice.")

    wcode = _text(row, cells, "worker_code", 50) or _text(row, cells, "employee_code", 50)
    if wcode is not None and not _CODE.match(wcode):
        row.error("worker_code", f"'{wcode}' is not a valid code: use letters, digits, -, _, or . only.")
        wcode = None
    data["worker_code"] = wcode

    first_name = _text(row, cells, "first_name", 100)
    last_name = _text(row, cells, "last_name", 100) or ""
    if not first_name and cells.get("name"):
        parts = cells["name"].split(None, 1)
        first_name = parts[0][:100]
        if len(parts) > 1 and not last_name:
            last_name = parts[1][:100]
    if not first_name:
        row.error("first_name", "first_name is needed.")
    data["first_name"] = first_name
    data["last_name"] = last_name
    data["display_name"] = f"{first_name or ''} {last_name}".strip() or None

    work_email = _text(row, cells, "work_email", 255)
    if not work_email:
        row.error("work_email", "work_email is needed.")
    elif not _EMAIL.match(work_email):
        row.error("work_email", f"'{work_email}' is not an email address.")
        work_email = None
    data["work_email"] = work_email.lower() if work_email else None

    pemail = _text(row, cells, "personal_email", 255)
    if pemail and not _EMAIL.match(pemail):
        row.error("personal_email", f"'{pemail}' is not an email address.")
        pemail = None
    data["personal_email"] = pemail.lower() if pemail else None

    phone_raw = cells.get("phone")
    data["phone"] = _phone(row, phone_raw) if phone_raw else None

    dob = _date(row, cells, "date_of_birth")
    if dob and dob >= today:
        row.error("date_of_birth", "date_of_birth must be in the past.")
        dob = None
    data["date_of_birth"] = dob.isoformat() if dob else None
    data["gender"] = _text(row, cells, "gender", 50)

    data["unit_code"] = _text(row, cells, "unit_code", 100)
    data["unit_id"] = None

    designation = _text(row, cells, "designation", 255)
    if not designation:
        row.error("designation", "designation is needed.")
    data["designation"] = designation
    data["job_title"] = _text(row, cells, "job_title", 255) or designation

    data["manager_code"] = _text(row, cells, "manager_code", 100)

    emp_type = column_key(cells.get("employment_type", "")) or "full_time"
    if emp_type not in EMPLOYMENT_TYPES:
        row.error("employment_type", f"'{cells['employment_type']}' must be {', '.join(EMPLOYMENT_TYPES)}.")
    data["employment_type"] = emp_type

    wstatus = column_key(cells.get("status", "")) or "active"
    if wstatus not in WORKER_STATUSES:
        row.error("status", f"'{cells['status']}' must be {', '.join(WORKER_STATUSES)}.")
    data["status"] = wstatus

    doj = _date(row, cells, "date_of_joining")
    if doj is None and "date_of_joining" not in cells:
        row.error("date_of_joining", "date_of_joining is needed.")
    elif doj and doj > today:
        row.error("date_of_joining", "date_of_joining cannot be in the future.")
    data["date_of_joining"] = doj.isoformat() if doj else None

    for key in ("probation_end_date", "confirmation_date", "resignation_date", "last_working_date"):
        dval = _date(row, cells, key)
        if dval and doj and dval < doj:
            row.error(key, f"{key} cannot be before date_of_joining.")
        if key == "resignation_date" and dval and dval > today:
            row.error(key, "resignation_date cannot be in the future.")
        data[key] = dval.isoformat() if dval else None

    raw_login = cells.get("create_login", "").lower()
    if raw_login not in BOOL_YES | BOOL_NO:
        row.error("create_login", f"'{cells['create_login']}' is not yes or no.")
    wants_login = raw_login in BOOL_YES
    if wants_login and wstatus == "exited":
        wants_login = False
        row.warn("create_login", "Exited staff never get a login; create_login ignored.")
    data["create_login"] = wants_login

    # Quick self-manager check if matching external_ref or worker_code on this row.
    mcode = data["manager_code"]
    if mcode and (
        (data["worker_code"] and mcode.lower() == data["worker_code"].lower())
        or (data["external_ref"] and mcode == data["external_ref"])
    ):
        row.error("manager_code", "An employee cannot be their own manager.")

    return row


# --- Starting, reading ---------------------------------------------------------------------


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False
) -> WorkerImport:
    query = select(WorkerImport).where(WorkerImport.id == import_id, WorkerImport.organization_id == org_id)
    job = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if job is None:
        raise WorkerImportNotFoundError(import_id)
    return job


async def to_response(
    session: AsyncSession, job: WorkerImport, started_by_name: Optional[str] = None
) -> WorkerImportResponse:
    counts = dict(
        (
            await session.execute(
                select(WorkerImportRow.action, func.count())
                .where(WorkerImportRow.import_id == job.id)
                .group_by(WorkerImportRow.action)
            )
        ).all()
    )
    return WorkerImportResponse(
        id=job.id,
        kind=job.kind,
        file_name=job.file_name,
        status=job.status,
        total_rows=job.total_rows,
        update_existing=job.update_existing,
        checked_rows=sum(counts.values()),
        to_create=counts.get("create", 0),
        to_update=counts.get("update", 0),
        to_skip=counts.get("skip", 0),
        error_rows=counts.get("error", 0),
        created=job.created,
        updated=job.updated,
        skipped=job.skipped,
        failure=job.failure,
        started_by=StartedByRef(id=job.started_by, name=started_by_name or "Someone"),
        started_at=job.started_at,
        finished_at=job.finished_at,
        version=job.version,
        options=job.options,
    )


def row_response(row: WorkerImportRow) -> WorkerImportRowResponse:
    data = row.data or {}
    return WorkerImportRowResponse(
        row_no=row.row_no,
        external_ref=row.external_ref,
        worker_code=data.get("worker_code"),
        display_name=data.get("display_name"),
        summary=data.get("summary"),
        action=row.action,
        errors=[RowProblem(**p) for p in row.errors or []],
        warnings=[RowProblem(**p) for p in row.warnings or []],
        outcome=row.outcome,
        worker_id=row.worker_id,
    )


async def start(session: AsyncSession, actor: Actor, data: WorkerImportCreate) -> WorkerImport:
    job = WorkerImport(
        organization_id=actor.organization_id,
        kind=data.kind,
        file_name=data.file_name,
        status="checking",
        total_rows=data.total_rows,
        update_existing=data.update_existing,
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


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> WorkerImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(
    session: AsyncSession,
    org_id: uuid.UUID,
    kind: Optional[WorkerImportKind],
    limit: int,
    allowed_kinds: Optional[set[str]] = None,
) -> list[WorkerImport]:
    query = select(WorkerImport).where(WorkerImport.organization_id == org_id)
    if kind:
        query = query.where(WorkerImport.kind == kind)
    elif allowed_kinds is not None:
        query = query.where(WorkerImport.kind.in_(allowed_kinds))
    query = query.order_by(WorkerImport.started_at.desc()).limit(limit)
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> WorkerImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    query = (
        select(WorkerImportRow)
        .where(WorkerImportRow.import_id == import_id, WorkerImportRow.row_no > after_row)
        .order_by(WorkerImportRow.row_no)
    )
    page: list[WorkerImportRow] = []
    for row in (await session.execute(query)).scalars():
        if problems_only and not (row.errors or row.warnings):
            continue
        page.append(row)
        if len(page) > limit:
            break
    has_more = len(page) > limit
    page = page[:limit]
    return WorkerImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking ------------------------------------------------------------------------------


async def _lookup_units(identity: IdentityClient, org_id: uuid.UUID, codes: set[str]) -> dict[str, IdentityOrgUnit]:
    found: dict[str, IdentityOrgUnit] = {}
    ordered = sorted(codes)
    for start_at in range(0, len(ordered), LOOKUP_BATCH_SIZE):
        units = await identity.org_units_by_code(org_id, ordered[start_at : start_at + LOOKUP_BATCH_SIZE])
        found.update(units)
    return found


async def _lookup_taken_emails(identity: IdentityClient, org_id: uuid.UUID, emails: set[str]) -> set[str]:
    taken: set[str] = set()
    ordered = sorted(emails)
    for start_at in range(0, len(ordered), LOOKUP_BATCH_SIZE):
        taken.update(await identity.emails_taken(ordered[start_at : start_at + LOOKUP_BATCH_SIZE], org_id))
    return taken


def _has_manager_cycle(start_key: str, manager_edges: dict[str, Optional[str]]) -> bool:
    seen = {start_key}
    cur = manager_edges.get(start_key)
    while cur:
        if cur in seen:
            return True
        seen.add(cur)
        cur = manager_edges.get(cur)
    return False


async def check_rows(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    import_id: uuid.UUID,
    rows: list[WorkerImportRowInput],
) -> tuple[WorkerImport, list[WorkerImportRow]]:
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise WorkerImportClosedError(job.status)

    by_row_no = {r.row_no: r for r in rows}
    row_nos = set(by_row_no)
    others = (
        await session.execute(
            select(func.count()).where(WorkerImportRow.import_id == job.id, WorkerImportRow.row_no.not_in(row_nos))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise WorkerImportTooManyRowsError(job.total_rows)

    if job.kind == "people":
        kept = await _check_people_rows(session, identity, actor.organization_id, job, by_row_no, row_nos)
    elif job.kind == "leave_balances":
        kept = await _check_leave_balance_rows(session, actor.organization_id, job, by_row_no, row_nos)
    elif job.kind == "salary_structures":
        kept = await _check_salary_rows(session, actor.organization_id, job, by_row_no, row_nos)
    elif job.kind == "bank_details":
        kept = await _check_bank_rows(session, actor.organization_id, job, by_row_no, row_nos)
    elif job.kind == "attendance":
        raise ValidationFailedError(
            "kind",
            "Use POST /worker-imports/attendance/check with the sheet grid for attendance imports.",
        )
    else:
        raise WorkerImportNotFoundError(import_id)

    await session.execute(
        delete(WorkerImportRow).where(WorkerImportRow.import_id == job.id, WorkerImportRow.row_no.in_(row_nos))
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


async def _check_people_rows(
    session: AsyncSession,
    identity: IdentityClient,
    org_id: uuid.UUID,
    job: WorkerImport,
    by_row_no: dict[int, WorkerImportRowInput],
    row_nos: set[int],
) -> list[ProjectImportRow] if False else list[WorkerImportRow]:
    today = _now().date()
    checked = {row_no: check_people_values(r.values, today) for row_no, r in by_row_no.items()}

    units = await _lookup_units(identity, org_id, {c.data["unit_code"] for c in checked.values() if c.data["unit_code"]})
    login_emails = {
        c.data["work_email"]
        for c in checked.values()
        if c.data["work_email"] and c.data["create_login"] and c.data["status"] != "exited"
    }
    taken_identity_emails = await _lookup_taken_emails(identity, org_id, login_emails)

    # Load existing org workers once (supports external_ref, worker_code, email, and manager_code lookup cleanly).
    existing_workers = list((await session.execute(select(Worker).where(Worker.organization_id == org_id))).scalars())
    by_ref = {w.external_ref: w for w in existing_workers if w.external_ref}
    by_code = {w.worker_code.lower(): w for w in existing_workers if w.worker_code}
    by_email = {w.work_email.lower(): w for w in existing_workers if w.work_email}

    # Index keys in prior checked rows AND current batch so manager_code can point to anyone in the file.
    prior_rows = list(
        (
            await session.execute(
                select(WorkerImportRow)
                .where(WorkerImportRow.import_id == job.id, WorkerImportRow.row_no.not_in(row_nos))
                .order_by(WorkerImportRow.row_no)
            )
        ).scalars()
    )
    prior_refs: dict[str, int] = {}
    prior_codes: dict[str, int] = {}
    prior_emails: dict[str, int] = {}
    file_keys: dict[str, tuple[int, bool]] = {}
    manager_edges: dict[str, Optional[str]] = {}

    def _register_keys(rno: int, ref: Optional[str], wcode: Optional[str], mcode: Optional[str], has_err: bool) -> None:
        mkey = mcode.lower() if mcode else None
        if ref:
            file_keys.setdefault(ref.lower(), (rno, has_err))
            manager_edges.setdefault(ref.lower(), mkey)
        if wcode:
            file_keys.setdefault(wcode.lower(), (rno, has_err))
            manager_edges.setdefault(wcode.lower(), mkey)

    for pr in prior_rows:
        pdata = pr.data or {}
        if pr.external_ref:
            prior_refs.setdefault(pr.external_ref, pr.row_no)
        if pdata.get("worker_code"):
            prior_codes.setdefault(pdata["worker_code"].lower(), pr.row_no)
        if pdata.get("work_email"):
            prior_emails.setdefault(pdata["work_email"].lower(), pr.row_no)
        _register_keys(pr.row_no, pr.external_ref, pdata.get("worker_code"), pdata.get("manager_code"), bool(pr.errors))

    for rno in sorted(checked):
        d = checked[rno].data
        _register_keys(rno, d["external_ref"], d["worker_code"], d["manager_code"], bool(checked[rno].errors))

    first_ref: dict[str, int] = {}
    first_code: dict[str, int] = {}
    first_email: dict[str, int] = {}
    kept: list[WorkerImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        ucode = data["unit_code"]
        if ucode:
            unit = units.get(ucode.lower())
            if unit is None:
                row.error("unit_code", f"No department or team has code '{ucode}'.")
            elif unit.status != "active":
                row.error("unit_code", f"Unit '{ucode}' is {unit.status}.")
            else:
                data["unit_id"] = str(unit.id)

        ref = data["external_ref"]
        wcode_low = data["worker_code"].lower() if data["worker_code"] else None
        email_low = data["work_email"]

        if ref:
            other = prior_refs.get(ref) or first_ref.get(ref)
            if other is not None:
                row.error("external_ref", f"Row {other} already has external_ref '{ref}'.")
            first_ref.setdefault(ref, row_no)

        if wcode_low:
            other_c = prior_codes.get(wcode_low) or first_code.get(wcode_low)
            if other_c is not None:
                row.error("worker_code", f"Row {other_c} already uses worker_code '{data['worker_code']}'.")
            first_code.setdefault(wcode_low, row_no)

        if email_low:
            other_e = prior_emails.get(email_low) or first_email.get(email_low)
            if other_e is not None:
                row.error("work_email", f"Row {other_e} already uses work_email '{email_low}'.")
            first_email.setdefault(email_low, row_no)

        existing_ref = by_ref.get(ref) if ref else None
        existing_code = by_code.get(wcode_low) if wcode_low else None
        existing_email = by_email.get(email_low) if email_low else None

        action = "create"
        if existing_code and (not existing_ref or existing_code.id != existing_ref.id):
            row.error("worker_code", f"worker_code '{data['worker_code']}' already belongs to {existing_code.work_email}.")
        if existing_email and (not existing_ref or existing_email.id != existing_ref.id):
            row.error("work_email", f"work_email '{email_low}' already belongs to another employee.")

        if existing_ref is not None:
            action = "update" if job.update_existing else "skip"
            verb = "updated" if job.update_existing else "skipped"
            row.warn("external_ref", f"Already imported as {existing_ref.worker_code or existing_ref.work_email}: it will be {verb}.")
        elif email_low and data["create_login"] and email_low in taken_identity_emails:
            row.error("work_email", f"A login already exists for '{email_low}'; set create_login to no for this row.")

        mcode = data["manager_code"]
        if mcode:
            mkey = mcode.lower()
            own_key = wcode_low or (ref.lower() if ref else None)
            if own_key and _has_manager_cycle(own_key, manager_edges):
                row.error("manager_code", f"Reporting cycle detected involving '{mcode}'.")
            elif mkey not in by_code and mcode not in by_ref:
                in_file = file_keys.get(mkey)
                if in_file is None:
                    row.error("manager_code", f"No employee or row in this file has code/ref '{mcode}'.")
                elif in_file[1]:
                    row.error("manager_code", f"Manager '{mcode}' on row {in_file[0]} has errors.")

        kept.append(
            WorkerImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ref,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
            )
        )
    return kept


# --- Importing -----------------------------------------------------------------------------


async def run(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    import_id: uuid.UUID,
    skip_errors: bool,
    code_map: Optional[dict[str, uuid.UUID]] = None,
) -> WorkerImport:
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise WorkerImportClosedError(job.status)
    code_map_error: Optional[str] = None
    if job.kind == "attendance" and code_map:
        from services import attendance_import

        code_map_error = await attendance_import.prepare_run_code_map(session, identity, actor, job, code_map)
    elif code_map:
        raise ValidationFailedError("code_map", "code_map is only supported for attendance imports.")
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise WorkerImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise WorkerImportHasErrorsError(summary.error_rows, code_map_error)

    try:
        async with session.begin_nested():
            created, updated, skipped = await _write_rows(session, identity, actor, job)
    except (SQLAlchemyError, PeopleServiceError, ValueError) as exc:
        await session.refresh(job)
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


async def _write_rows(
    session: AsyncSession, identity: IdentityClient, actor: Actor, job: WorkerImport
) -> tuple[int, int, int]:
    if job.kind == "people":
        return await _write_people(session, identity, actor, job)
    if job.kind == "leave_balances":
        return await _write_leave_balances(session, actor, job)
    if job.kind == "salary_structures":
        return await _write_salary_structures(session, actor, job)
    if job.kind == "bank_details":
        return await _write_bank_details(session, actor, job)
    if job.kind == "attendance":
        from services import attendance_import

        return await attendance_import.write_attendance_rows(session, actor, job)
    raise WorkerImportNotFoundError(job.id)


def _d(val: Optional[str]) -> Optional[date]:
    return date.fromisoformat(val) if val else None


async def _write_people(
    session: AsyncSession, identity: IdentityClient, actor: Actor, job: WorkerImport
) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(WorkerImportRow).where(WorkerImportRow.import_id == job.id).order_by(WorkerImportRow.row_no)
            )
        ).scalars()
    )
    existing = list(
        (await session.execute(select(Worker).where(Worker.organization_id == actor.organization_id))).scalars()
    )
    by_ref: dict[str, Worker] = {w.external_ref: w for w in existing if w.external_ref}
    by_code: dict[str, Worker] = {w.worker_code.lower(): w for w in existing if w.worker_code}
    used_codes = set(by_code)
    explicit_create_codes = {
        (r.data or {}).get("worker_code", "").lower()
        for r in rows
        if r.action not in ("skip", "error", "update") and (r.data or {}).get("worker_code")
    }
    auto_code_count = sum(
        1 for r in rows if r.action not in ("skip", "error", "update") and not (r.data or {}).get("worker_code")
    )
    reserved_codes = iter(
        await reserve_worker_codes(
            session,
            actor.organization_id,
            auto_code_count,
            used_codes=used_codes | explicit_create_codes,
        )
    )

    created = updated = skipped = 0
    created_workers: list[Worker] = []
    manager_links: list[tuple[Worker, str]] = []
    login_requests: list[tuple[Worker, Optional[str]]] = []

    # Pass 1: create or update all workers cleanly.
    for row in rows:
        data = row.data or {}
        if row.action in ("skip", "error"):
            row.outcome = "skipped"
            skipped += 1
            continue

        if row.action == "update":
            worker = by_ref.get(row.external_ref) if row.external_ref else None
            if worker is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            worker.first_name = data["first_name"]
            worker.last_name = data["last_name"]
            worker.personal_email = data.get("personal_email")
            worker.phone = data.get("phone")
            worker.date_of_birth = _d(data.get("date_of_birth"))
            worker.gender = data.get("gender")
            if data.get("unit_id"):
                worker.unit_id = uuid.UUID(data["unit_id"])
            worker.designation = data["designation"]
            worker.job_title = data["job_title"]
            worker.employment_type = data["employment_type"]
            worker.probation_end_date = _d(data.get("probation_end_date"))
            worker.confirmation_date = _d(data.get("confirmation_date"))
            worker.resignation_date = _d(data.get("resignation_date"))
            worker.last_working_date = _d(data.get("last_working_date"))
            if data.get("manager_code"):
                manager_links.append((worker, data["manager_code"]))
            session.add(
                WorkerTimelineEvent(
                    organization_id=actor.organization_id,
                    worker_id=worker.id,
                    event_category="imported",
                    title="Employee record updated from CSV",
                    description=f"Updated from {job.file_name} (row {row.row_no}, old ref {row.external_ref}).",
                    effective_date=worker.date_of_joining,
                    new_state={"designation": worker.designation, "unit_id": str(worker.unit_id) if worker.unit_id else None},
                )
            )
            row.worker_id = worker.id
            row.outcome = "updated"
            updated += 1
            continue

        wcode = data.get("worker_code")
        if not wcode:
            wcode = next(reserved_codes)
        used_codes.add(wcode.lower())

        worker = Worker(
            id=uuid.uuid4(),
            organization_id=actor.organization_id,
            worker_code=wcode,
            external_ref=row.external_ref,
            user_id=None,
            first_name=data["first_name"],
            last_name=data["last_name"],
            work_email=data["work_email"],
            personal_email=data.get("personal_email"),
            phone=data.get("phone"),
            date_of_birth=_d(data.get("date_of_birth")),
            gender=data.get("gender"),
            unit_id=uuid.UUID(data["unit_id"]) if data.get("unit_id") else None,
            designation=data["designation"],
            job_title=data["job_title"],
            manager_id=None,
            employment_type=data["employment_type"],
            status=data["status"],
            date_of_joining=_d(data["date_of_joining"]),
            probation_end_date=_d(data.get("probation_end_date")),
            confirmation_date=_d(data.get("confirmation_date")),
            resignation_date=_d(data.get("resignation_date")),
            last_working_date=_d(data.get("last_working_date")),
        )
        session.add(worker)
        created_workers.append(worker)
        if row.external_ref:
            by_ref[row.external_ref] = worker
        by_code[wcode.lower()] = worker
        if data.get("manager_code"):
            manager_links.append((worker, data["manager_code"]))
        if data.get("create_login") and worker.status != "exited":
            login_requests.append((worker, data.get("manager_code")))

        session.add(
            WorkerTimelineEvent(
                organization_id=actor.organization_id,
                worker_id=worker.id,
                event_category="imported",
                title=f"Imported employee ({worker.designation})",
                description=f"Imported from {job.file_name} (row {row.row_no}{', old ref ' + row.external_ref if row.external_ref else ''}).",
                effective_date=worker.date_of_joining,
                new_state={"designation": worker.designation, "unit_id": str(worker.unit_id) if worker.unit_id else None},
            )
        )
        row.worker_id = worker.id
        row.outcome = "created"
        created += 1

    # Pass 2: resolve reporting managers now that every employee in the file has an id,
    # then create primary posts once with final manager_id in one flush.
    for worker, manager_code in manager_links:
        mgr = by_code.get(manager_code.lower()) or by_ref.get(manager_code)
        if mgr is not None and mgr.id != worker.id:
            worker.manager_id = mgr.id
    for worker in created_workers:
        session.add(
            WorkerPost(
                organization_id=worker.organization_id,
                worker_id=worker.id,
                post_type="primary",
                title=worker.designation,
                unit_id=worker.unit_id,
                position_id=None,
                manager_id=worker.manager_id,
                start_date=worker.date_of_joining,
                status="active",
                role_codes=[],
            )
        )
    await session.flush()

    # Pass 3: provision Identity users without invite for non-exited workers with create_login=yes (Q2).
    # Order parents before direct reports so manager_user_id propagates when both request logins.
    pending_logins = [w for w, _ in login_requests if w.status != "exited" and w.user_id is None]
    pending_ids = {w.id for w in pending_logins}
    all_workers_by_id = {w.id: w for w in by_code.values()}
    while pending_logins:
        next_pass: list[Worker] = []
        progressed = False
        for worker in pending_logins:
            if worker.manager_id in pending_ids:
                next_pass.append(worker)
                continue
            mgr = all_workers_by_id.get(worker.manager_id) if worker.manager_id else None
            provisioned = await identity.provision_user_without_invite(
                actor.organization_id,
                name=f"{worker.first_name} {worker.last_name}".strip(),
                email=worker.work_email,
                phone=worker.phone,
                employee_code=worker.worker_code,
                home_unit_id=worker.unit_id,
                manager_user_id=mgr.user_id if mgr else None,
            )
            worker.user_id = provisioned.user_id
            pending_ids.discard(worker.id)
            progressed = True
        if not progressed:
            for worker in next_pass:
                provisioned = await identity.provision_user_without_invite(
                    actor.organization_id,
                    name=f"{worker.first_name} {worker.last_name}".strip(),
                    email=worker.work_email,
                    phone=worker.phone,
                    employee_code=worker.worker_code,
                    home_unit_id=worker.unit_id,
                    manager_user_id=None,
                )
                worker.user_id = provisioned.user_id
            break
        pending_logins = next_pass

    await session.flush()
    return created, updated, skipped


# --- Shared worker resolution for worker-attached imports (I7-I9) --------------------------


@dataclass
class _WorkerLookup:
    by_code: dict[str, Worker]
    by_ref: dict[str, Worker]
    by_email: dict[str, Worker]


async def _load_worker_lookup(session: AsyncSession, org_id: uuid.UUID) -> _WorkerLookup:
    workers = list((await session.execute(select(Worker).where(Worker.organization_id == org_id))).scalars())
    return _WorkerLookup(
        by_code={w.worker_code.lower(): w for w in workers if w.worker_code},
        by_ref={w.external_ref: w for w in workers if w.external_ref},
        by_email={w.work_email.lower(): w for w in workers if w.work_email},
    )


def _find_worker_in_lookup(lookup: _WorkerLookup, worker_code: Optional[str], work_email: Optional[str]) -> Optional[Worker]:
    if worker_code:
        w = lookup.by_code.get(worker_code.lower()) or lookup.by_ref.get(worker_code)
        if w is not None:
            return w
    if work_email:
        return lookup.by_email.get(work_email.lower())
    return None


def _parse_decimal(
    row: CheckedRow, cells: dict[str, str], key: str, *, required: bool = False, min_val: Decimal = Decimal("0"), max_val: Optional[Decimal] = None
) -> Optional[Decimal]:
    raw = cells.get(key)
    if raw is None:
        if required:
            row.error(key, f"{key} is needed.")
        return None
    try:
        val = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        row.error(key, f"'{raw}' is not a valid number.")
        return None
    if val < min_val or (max_val is not None and val > max_val):
        bound = f"between {min_val} and {max_val}" if max_val is not None else f">= {min_val}"
        row.error(key, f"{key} must be {bound}.")
        return None
    return val.quantize(Decimal("0.01"))


# --- Leave opening balances (I7) -----------------------------------------------------------


def check_leave_balance_values(values: dict[str, Optional[str]], today: date) -> CheckedRow:
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", 64)
    wcode = _text(row, cells, "worker_code", 100) or _text(row, cells, "employee_code", 100)
    wemail = _text(row, cells, "work_email", 255)
    if wemail and not _EMAIL.match(wemail):
        row.error("work_email", f"'{wemail}' is not an email address.")
        wemail = None
    data["worker_code"] = wcode
    data["work_email"] = wemail.lower() if wemail else None
    if not wcode and not data["work_email"]:
        row.error("worker_code", "Give worker_code or work_email to identify the employee.")

    plan_code = _text(row, cells, "leave_plan_code", 32)
    if not plan_code:
        row.error("leave_plan_code", "leave_plan_code is needed.")
    data["leave_plan_code"] = plan_code
    data["leave_plan_id"] = None

    days = _parse_decimal(row, cells, "days", required=True, min_val=Decimal("0"), max_val=Decimal("365"))
    data["days"] = str(days) if days is not None else None

    eff = _date(row, cells, "effective_date")
    if eff is None and "effective_date" not in cells:
        row.error("effective_date", "effective_date is needed.")
    elif eff and eff > today:
        row.error("effective_date", "effective_date cannot be in the future.")
    data["effective_date"] = eff.isoformat() if eff else None
    data["description"] = _text(row, cells, "description", 500) or "Opening balance imported from CSV"
    data["summary"] = f"{plan_code or '?'}: {data['days'] or '?'} day(s)"
    return row


async def _check_leave_balance_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    job: WorkerImport,
    by_row_no: dict[int, WorkerImportRowInput],
    row_nos: set[int],
) -> list[WorkerImportRow]:
    today = _now().date()
    checked = {rno: check_leave_balance_values(r.values, today) for rno, r in by_row_no.items()}
    lookup = await _load_worker_lookup(session, org_id)

    plans = list((await session.execute(select(LeavePlan).where(LeavePlan.organization_id == org_id))).scalars())
    plans_by_code = {p.code.lower(): p for p in plans}

    existing_opening: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    opening_rows = (
        await session.execute(
            select(LeaveAccrualLedger.worker_id, LeaveAccrualLedger.leave_plan_id, func.coalesce(func.sum(LeaveAccrualLedger.units_days), 0))
            .where(LeaveAccrualLedger.organization_id == org_id, LeaveAccrualLedger.transaction_type == "opening_balance")
            .group_by(LeaveAccrualLedger.worker_id, LeaveAccrualLedger.leave_plan_id)
        )
    ).all()
    for wid, pid, total_days in opening_rows:
        existing_opening[(wid, pid)] = Decimal(str(total_days))

    prior_keys: dict[tuple[str, str], int] = {}
    prior_rows = (
        await session.execute(
            select(WorkerImportRow)
            .where(WorkerImportRow.import_id == job.id, WorkerImportRow.row_no.not_in(row_nos))
            .order_by(WorkerImportRow.row_no)
        )
    ).scalars()
    for pr in prior_rows:
        pdata = pr.data or {}
        if pr.worker_id and pdata.get("leave_plan_id"):
            prior_keys.setdefault((str(pr.worker_id), pdata["leave_plan_id"]), pr.row_no)

    batch_keys: dict[tuple[str, str], int] = {}
    kept: list[WorkerImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        worker = _find_worker_in_lookup(lookup, data["worker_code"], data["work_email"])
        if worker is None:
            if data["worker_code"] or data["work_email"]:
                row.error("worker_code", f"No employee '{data['worker_code'] or data['work_email']}' found.")
        else:
            data["display_name"] = f"{worker.first_name} {worker.last_name}".strip()
            data["worker_code"] = worker.worker_code
            if worker.status == "exited":
                row.warn(None, f"Employee {worker.worker_code or worker.work_email} is exited.")

        plan: Optional[LeavePlan] = None
        if data["leave_plan_code"]:
            plan = plans_by_code.get(data["leave_plan_code"].lower())
            if plan is None:
                row.error("leave_plan_code", f"No leave plan has code '{data['leave_plan_code']}'.")
            elif plan.is_unlimited:
                row.error("leave_plan_code", f"Leave plan '{plan.code}' is unlimited and does not track balances.")
            else:
                data["leave_plan_id"] = str(plan.id)

        action = "create"
        if worker is not None and plan is not None:
            key = (str(worker.id), str(plan.id))
            other = prior_keys.get(key) or batch_keys.get(key)
            if other is not None:
                row.error("leave_plan_code", f"Row {other} already sets opening balance for {worker.worker_code} on {plan.code}.")
            batch_keys.setdefault(key, row_no)
            if (worker.id, plan.id) in existing_opening:
                action = "update" if job.update_existing else "skip"
                verb = "adjusted" if job.update_existing else "skipped"
                row.warn("leave_plan_code", f"Opening balance for {plan.code} already exists ({existing_opening[(worker.id, plan.id)]}d): it will be {verb}.")

        kept.append(
            WorkerImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=data["external_ref"],
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                worker_id=worker.id if worker is not None else None,
            )
        )
    return kept


async def _write_leave_balances(session: AsyncSession, actor: Actor, job: WorkerImport) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(WorkerImportRow).where(WorkerImportRow.import_id == job.id).order_by(WorkerImportRow.row_no)
            )
        ).scalars()
    )
    opening_sums: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    running_balances: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    balance_rows = (
        await session.execute(
            select(
                LeaveAccrualLedger.worker_id,
                LeaveAccrualLedger.leave_plan_id,
                LeaveAccrualLedger.transaction_type,
                func.coalesce(func.sum(LeaveAccrualLedger.units_days), 0),
            )
            .where(LeaveAccrualLedger.organization_id == actor.organization_id)
            .group_by(
                LeaveAccrualLedger.worker_id,
                LeaveAccrualLedger.leave_plan_id,
                LeaveAccrualLedger.transaction_type,
            )
        )
    ).all()
    for wid_key, pid_key, tx_type, total in balance_rows:
        val = Decimal(str(total))
        pair = (wid_key, pid_key)
        running_balances[pair] = running_balances.get(pair, Decimal("0")) + val
        if tx_type == "opening_balance":
            opening_sums[pair] = opening_sums.get(pair, Decimal("0")) + val

    plans_by_id = {
        p.id: p
        for p in (await session.execute(select(LeavePlan).where(LeavePlan.organization_id == actor.organization_id))).scalars()
    }

    created = updated = skipped = 0
    for row in rows:
        data = row.data or {}
        if row.action in ("skip", "error") or not row.worker_id or not data.get("leave_plan_id"):
            row.outcome = "skipped"
            skipped += 1
            continue

        wid = row.worker_id
        pid = uuid.UUID(data["leave_plan_id"])
        plan = plans_by_id.get(pid)
        if plan is None or plan.is_unlimited:
            msg = (
                f"Leave plan '{plan.code}' is unlimited and does not track balances."
                if plan is not None
                else f"No leave plan has code '{data.get('leave_plan_code')}'."
            )
            row.errors = [*(row.errors or []), {"column": "leave_plan_code", "message": msg}]
            row.action = "error"
            row.outcome = "skipped"
            skipped += 1
            continue
        target_days = Decimal(data["days"])
        eff_date = date.fromisoformat(data["effective_date"])
        ref_id = row.external_ref or f"import:{job.id}:{row.row_no}"

        if row.action == "update":
            prev_opening = opening_sums.get((wid, pid), Decimal("0"))
            delta = target_days - prev_opening
            if delta != Decimal("0"):
                new_balance = running_balances.get((wid, pid), Decimal("0")) + delta
                running_balances[(wid, pid)] = new_balance
                opening_sums[(wid, pid)] = prev_opening + delta
                session.add(
                    LeaveAccrualLedger(
                        organization_id=actor.organization_id,
                        worker_id=wid,
                        leave_plan_id=pid,
                        transaction_type="opening_balance",
                        units_days=delta,
                        balance_after=new_balance,
                        reference_id=ref_id,
                        effective_date=eff_date,
                        description=f"Opening balance adjusted to {target_days}d via {job.file_name} (row {row.row_no})",
                    )
                )
            row.outcome = "updated"
            updated += 1
        else:
            new_balance = running_balances.get((wid, pid), Decimal("0")) + target_days
            running_balances[(wid, pid)] = new_balance
            opening_sums[(wid, pid)] = opening_sums.get((wid, pid), Decimal("0")) + target_days
            session.add(
                LeaveAccrualLedger(
                    organization_id=actor.organization_id,
                    worker_id=wid,
                    leave_plan_id=pid,
                    transaction_type="opening_balance",
                    units_days=target_days,
                    balance_after=new_balance,
                    reference_id=ref_id,
                    effective_date=eff_date,
                    description=data.get("description") or f"Imported opening balance from {job.file_name} (row {row.row_no})",
                )
            )
            row.outcome = "created"
            created += 1

        session.add(
            WorkerTimelineEvent(
                organization_id=actor.organization_id,
                worker_id=wid,
                event_category="imported",
                title=f"Imported {data['leave_plan_code']} opening balance ({target_days}d)",
                description=f"Imported from {job.file_name} (row {row.row_no}).",
                effective_date=eff_date,
            )
        )

    await session.flush()
    return created, updated, skipped


# --- Salary structures (I8) ----------------------------------------------------------------


_CURRENCY = re.compile(r"^[A-Z]{3}$")


def check_salary_values(values: dict[str, Optional[str]]) -> CheckedRow:
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", 100)
    wcode = _text(row, cells, "worker_code", 100) or _text(row, cells, "employee_code", 100)
    wemail = _text(row, cells, "work_email", 255)
    if wemail and not _EMAIL.match(wemail):
        row.error("work_email", f"'{wemail}' is not an email address.")
        wemail = None
    data["worker_code"] = wcode
    data["work_email"] = wemail.lower() if wemail else None
    if not wcode and not data["work_email"]:
        row.error("worker_code", "Give worker_code or work_email to identify the employee.")

    curr = (cells.get("currency") or "INR").upper()
    if not _CURRENCY.match(curr):
        row.error("currency", f"'{curr}' must be a 3-letter currency code.")
        curr = "INR"
    data["currency"] = curr

    basic = _parse_decimal(row, cells, "basic_salary", required=True)
    hra = _parse_decimal(row, cells, "hra") if "hra" in cells else Decimal("0.00")
    special = _parse_decimal(row, cells, "special_allowance") if "special_allowance" in cells else Decimal("0.00")
    pf = _parse_decimal(row, cells, "pf_deduction") if "pf_deduction" in cells else Decimal("0.00")
    pt = _parse_decimal(row, cells, "pt_deduction") if "pt_deduction" in cells else Decimal("0.00")
    tds = _parse_decimal(row, cells, "tds_tax") if "tds_tax" in cells else Decimal("0.00")

    computed_gross = (basic or Decimal("0")) + (hra or Decimal("0")) + (special or Decimal("0"))
    gross = _parse_decimal(row, cells, "gross_monthly") if "gross_monthly" in cells else computed_gross
    if gross is not None and "gross_monthly" in cells and basic is not None and gross != computed_gross:
        row.warn("gross_monthly", f"gross_monthly ({gross}) differs from basic + hra + special_allowance ({computed_gross}).")
    annual = _parse_decimal(row, cells, "annual_ctc") if "annual_ctc" in cells else ((gross or Decimal("0")) * 12).quantize(Decimal("0.01"))

    eff = _date(row, cells, "effective_from")
    if eff is None and "effective_from" not in cells:
        row.error("effective_from", "effective_from is needed.")

    raw_cur = cells.get("is_current", "yes").lower()
    if raw_cur not in BOOL_YES | BOOL_NO:
        row.error("is_current", f"'{cells['is_current']}' is not yes or no.")
    is_cur = raw_cur in BOOL_YES

    data["basic_salary"] = str(basic) if basic is not None else None
    data["hra"] = str(hra or Decimal("0.00"))
    data["special_allowance"] = str(special or Decimal("0.00"))
    data["pf_deduction"] = str(pf or Decimal("0.00"))
    data["pt_deduction"] = str(pt or Decimal("0.00"))
    data["tds_tax"] = str(tds or Decimal("0.00"))
    data["gross_monthly"] = str(gross) if gross is not None else None
    data["annual_ctc"] = str(annual) if annual is not None else None
    data["effective_from"] = eff.isoformat() if eff else None
    data["is_current"] = is_cur
    data["summary"] = f"{curr} {gross or '?'}/mo from {data['effective_from'] or '?'}"
    return row


async def _check_salary_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    job: WorkerImport,
    by_row_no: dict[int, WorkerImportRowInput],
    row_nos: set[int],
) -> list[WorkerImportRow]:
    checked = {rno: check_salary_values(r.values) for rno, r in by_row_no.items()}
    lookup = await _load_worker_lookup(session, org_id)

    existing_structs = {
        (s.worker_id, s.effective_from.isoformat()): s
        for s in (await session.execute(select(SalaryStructure).where(SalaryStructure.organization_id == org_id))).scalars()
    }

    prior_keys: dict[tuple[str, str], int] = {}
    prior_rows = (
        await session.execute(
            select(WorkerImportRow)
            .where(WorkerImportRow.import_id == job.id, WorkerImportRow.row_no.not_in(row_nos))
            .order_by(WorkerImportRow.row_no)
        )
    ).scalars()
    for pr in prior_rows:
        pdata = pr.data or {}
        if pr.worker_id and pdata.get("effective_from"):
            prior_keys.setdefault((str(pr.worker_id), pdata["effective_from"]), pr.row_no)

    batch_keys: dict[tuple[str, str], int] = {}
    kept: list[WorkerImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        worker = _find_worker_in_lookup(lookup, data["worker_code"], data["work_email"])
        if worker is None:
            if data["worker_code"] or data["work_email"]:
                row.error("worker_code", f"No employee '{data['worker_code'] or data['work_email']}' found.")
        else:
            data["display_name"] = f"{worker.first_name} {worker.last_name}".strip()
            data["worker_code"] = worker.worker_code

        action = "create"
        eff = data["effective_from"]
        if worker is not None and eff:
            key = (str(worker.id), eff)
            other = prior_keys.get(key) or batch_keys.get(key)
            if other is not None:
                row.error("effective_from", f"Row {other} already sets salary from {eff} for {worker.worker_code}.")
            batch_keys.setdefault(key, row_no)
            if (worker.id, eff) in existing_structs:
                action = "update" if job.update_existing else "skip"
                verb = "updated" if job.update_existing else "skipped"
                row.warn("effective_from", f"Salary structure effective {eff} already exists: it will be {verb}.")

        kept.append(
            WorkerImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=data["external_ref"],
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                worker_id=worker.id if worker is not None else None,
            )
        )
    return kept


async def _write_salary_structures(session: AsyncSession, actor: Actor, job: WorkerImport) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(WorkerImportRow).where(WorkerImportRow.import_id == job.id).order_by(WorkerImportRow.row_no)
            )
        ).scalars()
    )
    existing = {
        (s.worker_id, s.effective_from.isoformat()): s
        for s in (
            await session.execute(select(SalaryStructure).where(SalaryStructure.organization_id == actor.organization_id))
        ).scalars()
    }
    current_by_worker: dict[uuid.UUID, list[SalaryStructure]] = {}
    for s in existing.values():
        if s.is_current:
            current_by_worker.setdefault(s.worker_id, []).append(s)

    # Process chronological order per worker so latest effective_from keeps is_current=True when importing history.
    ordered_rows = sorted(
        rows,
        key=lambda r: ((r.data or {}).get("effective_from") or "9999-12-31", r.row_no),
    )

    created = updated = skipped = 0
    for row in ordered_rows:
        data = row.data or {}
        if row.action in ("skip", "error") or not row.worker_id or not data.get("effective_from"):
            row.outcome = "skipped"
            skipped += 1
            continue

        wid = row.worker_id
        eff = date.fromisoformat(data["effective_from"])
        is_current = bool(data.get("is_current"))
        if is_current:
            for prev_struct in current_by_worker.pop(wid, []):
                prev_struct.is_current = False

        if row.action == "update":
            struct = existing.get((wid, data["effective_from"]))
            if struct is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            struct.currency = data["currency"]
            struct.basic_salary = Decimal(data["basic_salary"])
            struct.hra = Decimal(data["hra"])
            struct.special_allowance = Decimal(data["special_allowance"])
            struct.pf_deduction = Decimal(data["pf_deduction"])
            struct.pt_deduction = Decimal(data["pt_deduction"])
            struct.tds_tax = Decimal(data["tds_tax"])
            struct.gross_monthly = Decimal(data["gross_monthly"])
            struct.annual_ctc = Decimal(data["annual_ctc"])
            struct.is_current = is_current
            row.outcome = "updated"
            updated += 1
        else:
            struct = SalaryStructure(
                organization_id=actor.organization_id,
                worker_id=wid,
                currency=data["currency"],
                basic_salary=Decimal(data["basic_salary"]),
                hra=Decimal(data["hra"]),
                special_allowance=Decimal(data["special_allowance"]),
                pf_deduction=Decimal(data["pf_deduction"]),
                pt_deduction=Decimal(data["pt_deduction"]),
                tds_tax=Decimal(data["tds_tax"]),
                gross_monthly=Decimal(data["gross_monthly"]),
                annual_ctc=Decimal(data["annual_ctc"]),
                effective_from=eff,
                is_current=is_current,
            )
            session.add(struct)
            existing[(wid, data["effective_from"])] = struct
            row.outcome = "created"
            created += 1
        if is_current:
            current_by_worker.setdefault(wid, []).append(struct)

        session.add(
            WorkerTimelineEvent(
                organization_id=actor.organization_id,
                worker_id=wid,
                event_category="imported",
                title=f"Imported salary structure ({data['currency']} {data['gross_monthly']}/mo)",
                description=f"Imported from {job.file_name} (row {row.row_no}).",
                effective_date=eff,
            )
        )

    await session.flush()
    return created, updated, skipped


# --- Bank details (I9, G9) -----------------------------------------------------------------


def check_bank_values(values: dict[str, Optional[str]]) -> CheckedRow:
    """
    Validate and immediately encrypt bank account numbers; raw numbers are never stored in
    `data`, `errors`, `warnings`, or `summary` (G9).
    """
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", 100)
    wcode = _text(row, cells, "worker_code", 100) or _text(row, cells, "employee_code", 100)
    wemail = _text(row, cells, "work_email", 255)
    if wemail and not _EMAIL.match(wemail):
        row.error("work_email", f"'{wemail}' is not an email address.")
        wemail = None
    data["worker_code"] = wcode
    data["work_email"] = wemail.lower() if wemail else None
    if not wcode and not data["work_email"]:
        row.error("worker_code", "Give worker_code or work_email to identify the employee.")

    holder = _text(row, cells, "account_holder_name", 255)
    if not holder:
        row.error("account_holder_name", "account_holder_name is needed.")
    data["account_holder_name"] = holder

    bank_name = _text(row, cells, "bank_name", 255)
    if not bank_name:
        row.error("bank_name", "bank_name is needed.")
    data["bank_name"] = bank_name
    data["branch"] = _text(row, cells, "branch", 255)

    raw_acc = cells.get("account_number")
    encrypted: Optional[str] = None
    last4: Optional[str] = None
    if not raw_acc:
        row.error("account_number", "account_number is needed.")
    else:
        compact_acc = "".join(raw_acc.split())
        if not ACCOUNT_RE.fullmatch(compact_acc):
            # Never echo the malformed account number back in error rows (G9).
            row.error("account_number", "Account number must be 9 to 18 digits.")
        else:
            encrypted = crypto.encrypt(compact_acc)
            last4 = crypto.last4(compact_acc)
    data["account_encrypted"] = encrypted
    data["account_last4"] = last4
    masked = crypto.mask(last4)
    data["account_masked"] = masked

    raw_ifsc = cells.get("ifsc")
    ifsc: Optional[str] = None
    if not raw_ifsc:
        row.error("ifsc", "ifsc is needed.")
    else:
        candidate_ifsc = raw_ifsc.strip().upper()
        if not IFSC_RE.fullmatch(candidate_ifsc):
            row.error("ifsc", "IFSC must be 11 characters, like HDFC0001234.")
        else:
            ifsc = candidate_ifsc
    data["ifsc"] = ifsc

    atype = column_key(cells.get("account_type", "")) or "savings"
    if atype not in ("savings", "current"):
        row.error("account_type", "account_type must be savings or current.")
    data["account_type"] = atype

    data["upi_id"] = _text(row, cells, "upi_id", 255)

    raw_pri = cells.get("is_primary", "").lower()
    if raw_pri not in BOOL_YES | BOOL_NO:
        row.error("is_primary", f"'{cells['is_primary']}' is not yes or no.")
    data["is_primary"] = raw_pri in BOOL_YES
    data["summary"] = f"{bank_name or 'Bank'} {masked or ''}".strip()
    return row


async def _check_bank_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    job: WorkerImport,
    by_row_no: dict[int, WorkerImportRowInput],
    row_nos: set[int],
) -> list[WorkerImportRow]:
    checked = {rno: check_bank_values(r.values) for rno, r in by_row_no.items()}
    lookup = await _load_worker_lookup(session, org_id)

    existing_accounts: dict[tuple[uuid.UUID, str, str], WorkerBankAccount] = {}
    for acct in (
        await session.execute(
            select(WorkerBankAccount).where(
                WorkerBankAccount.organization_id == org_id, WorkerBankAccount.status != "inactive"
            )
        )
    ).scalars():
        existing_accounts[(acct.worker_id, acct.ifsc, acct.account_last4)] = acct

    prior_keys: dict[tuple[str, str, str], int] = {}
    prior_rows = (
        await session.execute(
            select(WorkerImportRow)
            .where(WorkerImportRow.import_id == job.id, WorkerImportRow.row_no.not_in(row_nos))
            .order_by(WorkerImportRow.row_no)
        )
    ).scalars()
    for pr in prior_rows:
        pdata = pr.data or {}
        if pr.worker_id and pdata.get("ifsc") and pdata.get("account_last4"):
            prior_keys.setdefault((str(pr.worker_id), pdata["ifsc"], pdata["account_last4"]), pr.row_no)

    batch_keys: dict[tuple[str, str, str], int] = {}
    kept: list[WorkerImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        worker = _find_worker_in_lookup(lookup, data["worker_code"], data["work_email"])
        if worker is None:
            if data["worker_code"] or data["work_email"]:
                row.error("worker_code", f"No employee '{data['worker_code'] or data['work_email']}' found.")
        else:
            data["display_name"] = f"{worker.first_name} {worker.last_name}".strip()
            data["worker_code"] = worker.worker_code

        action = "create"
        if worker is not None and data["ifsc"] and data["account_last4"]:
            key = (str(worker.id), data["ifsc"], data["account_last4"])
            other = prior_keys.get(key) or batch_keys.get(key)
            if other is not None:
                row.error("ifsc", f"Row {other} already lists account {data['account_masked']} for {worker.worker_code}.")
            batch_keys.setdefault(key, row_no)
            if (worker.id, data["ifsc"], data["account_last4"]) in existing_accounts:
                action = "update" if job.update_existing else "skip"
                verb = "updated" if job.update_existing else "skipped"
                row.warn("ifsc", f"Bank account {data['account_masked']} already exists: it will be {verb}.")

        kept.append(
            WorkerImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=data["external_ref"],
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                worker_id=worker.id if worker is not None else None,
            )
        )
    return kept


async def _write_bank_details(session: AsyncSession, actor: Actor, job: WorkerImport) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(WorkerImportRow).where(WorkerImportRow.import_id == job.id).order_by(WorkerImportRow.row_no)
            )
        ).scalars()
    )
    existing_rows = list(
        (
            await session.execute(
                select(WorkerBankAccount).where(
                    WorkerBankAccount.organization_id == actor.organization_id, WorkerBankAccount.status != "inactive"
                )
            )
        ).scalars()
    )
    by_key = {(a.worker_id, a.ifsc, a.account_last4): a for a in existing_rows}
    has_primary_worker = {a.worker_id for a in existing_rows if a.is_primary}
    accts_by_worker: dict[uuid.UUID, list[WorkerBankAccount]] = {}
    for a in existing_rows:
        accts_by_worker.setdefault(a.worker_id, []).append(a)
    clear_inactive_wids = {
        r.worker_id
        for r in rows
        if r.worker_id and r.action not in ("skip", "error") and bool((r.data or {}).get("is_primary"))
    }
    if clear_inactive_wids:
        await session.execute(
            update(WorkerBankAccount)
            .where(
                WorkerBankAccount.organization_id == actor.organization_id,
                WorkerBankAccount.worker_id.in_(clear_inactive_wids),
                WorkerBankAccount.status == "inactive",
            )
            .values(is_primary=False)
        )

    created = updated = skipped = 0
    for row in rows:
        data = row.data or {}
        if row.action in ("skip", "error") or not row.worker_id or not data.get("account_encrypted"):
            row.outcome = "skipped"
            skipped += 1
            continue

        wid = row.worker_id
        key = (wid, data["ifsc"], data["account_last4"])
        wants_primary = bool(data.get("is_primary"))

        if row.action == "update":
            acct = by_key.get(key)
            if acct is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            acct.account_holder_name = data["account_holder_name"]
            acct.bank_name = data["bank_name"]
            acct.branch = data.get("branch")
            acct.account_type = data["account_type"]
            acct.upi_id = data.get("upi_id")
            acct.status = "pending"
            acct.verified_by = None
            acct.verified_at = None
            acct.details_changed_by = actor.user_id
            if wants_primary:
                for other in accts_by_worker.get(wid, []):
                    other.is_primary = False
                acct.is_primary = True
                has_primary_worker.add(wid)
            session.add(
                SensitiveAccessLog(
                    organization_id=actor.organization_id,
                    worker_id=wid,
                    actor_user_id=actor.user_id,
                    action="import",
                    target=f"bank_account:{acct.id}",
                )
            )
            session.add(
                WorkerTimelineEvent(
                    organization_id=actor.organization_id,
                    worker_id=wid,
                    event_category="imported",
                    title=f"Updated bank account ({data['account_masked']})",
                    description=f"Updated from {job.file_name} (row {row.row_no}).",
                    effective_date=_now().date(),
                )
            )
            row.outcome = "updated"
            updated += 1
            continue

        make_primary = wants_primary or (wid not in has_primary_worker)
        if wants_primary and wid in has_primary_worker:
            for other in accts_by_worker.get(wid, []):
                other.is_primary = False
        acct = WorkerBankAccount(
            id=uuid.uuid4(),
            organization_id=actor.organization_id,
            worker_id=wid,
            account_holder_name=data["account_holder_name"],
            bank_name=data["bank_name"],
            branch=data.get("branch"),
            account_number_encrypted=data["account_encrypted"],
            account_last4=data["account_last4"],
            ifsc=data["ifsc"],
            account_type=data["account_type"],
            upi_id=data.get("upi_id"),
            status="pending",
            is_primary=make_primary,
            details_changed_by=actor.user_id,
        )
        session.add(acct)
        by_key[key] = acct
        accts_by_worker.setdefault(wid, []).append(acct)
        if make_primary:
            has_primary_worker.add(wid)

        session.add(
            SensitiveAccessLog(
                organization_id=actor.organization_id,
                worker_id=wid,
                actor_user_id=actor.user_id,
                action="import",
                target=f"bank_account:{acct.id}",
            )
        )
        session.add(
            WorkerTimelineEvent(
                organization_id=actor.organization_id,
                worker_id=wid,
                event_category="imported",
                title=f"Imported bank account ({data['account_masked']})",
                description=f"Imported from {job.file_name} (row {row.row_no}).",
                effective_date=_now().date(),
            )
        )
        row.outcome = "created"
        created += 1

    await session.flush()
    return created, updated, skipped
