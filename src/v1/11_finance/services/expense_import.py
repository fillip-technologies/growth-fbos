"""
Other project costs file import: bring in the costs an earlier system recorded (freelancers, software, hosting,
travel...), check every row first, then write all of them in one transaction (data import plan, step C2).

Rules:
- Needs the books start date; a cost dated before it is history (on its project, nothing in the books), one on or after
  it is posted by the same ledger posting as a typed expense, with the project on the cost line.
- A row is one cost on one project (by code, asked of Delivery). A project without a customer is fine.
- The reference is the cost's number in the earlier system: one expense per reference, so running a file again skips
  what is in. The same project + date + amount under another reference only warns.
- Each row becomes an approved, paid expense (paid on its date), however large: no approval request is raised and
  nobody is notified. Who imported it is kept (created by, and the decision).
- GST is the amount given in the file; with no CGST/SGST/IGST split it posts like an expense typed without one, to
  "GST input credit: to classify".
"""
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ConflictError,
    DeliveryUnavailableError,
    FinanceServiceError,
    NotFoundError,
    ValidationFailedError,
)
from finance.errors import FinanceError
from models.expense_import import ExpenseImport, ExpenseImportRow
from models.finance import Expense, ExpenseCategory
from schemas.common import UserRef
from schemas.expense_import import (
    ColumnFormat,
    ExpenseImportCreate,
    ExpenseImportFormat,
    ExpenseImportResponse,
    ExpenseImportRowInput,
    ExpenseImportRowResponse,
    ExpenseImportRowsPage,
    RowProblem,
)
from services import books_start, categories, chart_of_accounts, ledger_postings, project_lookup, settings_service
from services.books_lock import india_today
from services.delivery_client import DeliveryClient, ProjectImportAnswer, ProjectRef
from services.identity_client import Actor
from services.import_common import (
    DATE_FORMATS,
    CheckedRow,
    _TWO_PLACES,
    _cells,
    _find_account,
    _money_accounts,
    _month_problem,
    _now,
    norm_ref,
    parse_amount,
    parse_date,
)

MAX_FILE_ROWS = 2_000
MAX_BATCH_ROWS = 500
LOOKUP_BATCH_SIZE = 200
APPROVED = "approved"


class ExpenseImportNotFoundError(NotFoundError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__("EXPENSE_IMPORT_NOT_FOUND", f"Expense import '{import_id}'")


class ExpenseImportClosedError(ConflictError):
    def __init__(self, import_status: str) -> None:
        super().__init__(
            "EXPENSE_IMPORT_CLOSED", f"This import is already {import_status}. Start a new import to bring the file in again."
        )


class ExpenseImportTooManyRowsError(FinanceServiceError):
    def __init__(self, total_rows: int) -> None:
        super().__init__(
            422, "EXPENSE_IMPORT_TOO_MANY_ROWS", f"This import was started for {total_rows} rows, and more were sent."
        )


class ExpenseImportNotCheckedError(ConflictError):
    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            "EXPENSE_IMPORT_NOT_CHECKED", f"Only {checked} of {total} rows are checked. Check the whole file before importing it."
        )


class ExpenseImportHasErrorsError(ConflictError):
    def __init__(self, error_rows: int) -> None:
        super().__init__(
            "EXPENSE_IMPORT_HAS_ERRORS", f"{error_rows} row(s) have errors. Fix them or import without those rows."
        )


class BooksStartNotSetError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "BOOKS_START_NOT_SET",
            "Set the books start date in the finance settings first. It decides which costs are history and "
            "which are posted to the books.",
        )


class ExpenseImportFailedError(FinanceServiceError):
    """409: the run was stopped; nothing was imported."""

    def __init__(self, import_id: uuid.UUID, reason: str) -> None:
        super().__init__(
            409, "EXPENSE_IMPORT_FAILED", f"The import stopped and nothing was imported. {reason}",
            meta={"import_id": str(import_id)},
        )


class _Stop(Exception):
    """A change since the file was checked that makes the whole import unsafe."""


EXPENSE_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="reference", label="Reference", required="yes", example="BILL-2024-0031",
                 description="The cost's number in the earlier system, unique in the file. A cost already imported with "
                             "this reference is skipped."),
    ColumnFormat(key="project_code", label="Project code", required="yes", example="PRJ-2024-0007",
                 description="The project the cost belongs to. The project does not need a customer."),
    ColumnFormat(key="date", label="Date", required="yes", example="2024-08-12",
                 description="YYYY-MM-DD or DD/MM/YYYY; not in the future. The cost is recorded as paid on this date."),
    ColumnFormat(key="amount", label="Amount (before GST)", required="yes", example="45,000",
                 description="In rupees, without GST. At most two decimals."),
    ColumnFormat(key="gst", label="GST", required="no", example="8,100",
                 description="The GST charged on it, in rupees. Blank means none."),
    ColumnFormat(key="category", label="Category", required="yes", example="software",
                 description="The cost category, by its code or name. Only categories that are switched on can be used."),
    ColumnFormat(key="description", label="Description", required="yes", example="Freelance designer, 3 weeks",
                 description="What it was for, up to 500 characters."),
    ColumnFormat(key="account", label="Paid from", required="no", example="1010",
                 description="The bank or cash account it was paid from, by its code or name. Blank means your default."),
]

_TEMPLATE_CSV = "\n".join([
    "reference,project_code,date,amount,gst,category,description,account",
    "BILL-2024-0031,PRJ-2024-0007,2024-08-12,\"45,000\",\"8,100\",software,Freelance designer 3 weeks,",
]) + "\n"


async def format_for(session: AsyncSession, org_id: uuid.UUID) -> ExpenseImportFormat:
    accounts = await _money_accounts(session, org_id)
    usable = [c for c in await _categories(session, org_id) if c.is_active]
    columns = [c.model_copy() for c in EXPENSE_COLUMNS]
    for column in columns:
        if column.key == "account":
            column.allowed = [f"{a.code} {a.name}" for a in accounts]
        if column.key == "category":
            column.allowed = [f"{c.code} {c.name}" for c in usable]
    return ExpenseImportFormat(
        columns=columns,
        date_formats=DATE_FORMATS,
        max_rows=MAX_FILE_ROWS,
        max_batch_rows=MAX_BATCH_ROWS,
        rules=[
            "A CSV file in UTF-8, with the column names in the first row; at most 2,000 rows: split a bigger file into several.",
            "Each row is one cost on one project. The project may belong to no customer.",
            "Amounts in rupees, written 45000, 45000.50 or 45,000 (at most two decimals). The amount does not include GST.",
            "Dates must be YYYY-MM-DD or DD/MM/YYYY and not in the future.",
            "Every cost is recorded as approved and paid on its date, whatever its size. No approval is asked for and nobody "
            "is notified. The cost is kept as imported by you.",
            "Costs dated before the books start date are kept as history on the project, without entries in the books. "
            "Costs on or after it are posted like any typed expense, with the project on the cost line.",
            "GST: the file has no CGST/SGST/IGST split, so the GST is posted as GST input credit still to be classified, "
            "exactly as for an expense typed without a split. Your accountant classifies it later.",
            "A reference already used by a cost is skipped, so a file can be run again. Capitals and spaces around a "
            "reference do not matter. A reference twice in one file is an error; the same project, date and amount under "
            "two references is a warning.",
            "A cost in a month that is closed or locked cannot be imported until the month is open.",
        ],
        template_csv=_TEMPLATE_CSV,
    )


def _key(text: str) -> str:
    return " ".join(text.lower().split())


def check_values(values: dict[str, Optional[str]], today: date, start: Optional[date]) -> CheckedRow:
    """The checks that need only the row (and the books start date); lookups come after."""
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["reference"] = cells.get("reference")
    if not data["reference"]:
        row.error("reference", "A reference is needed: the cost's number in the earlier system.")
    elif len(data["reference"]) > 100:
        row.error("reference", "The reference is longer than 100 characters.")

    data["project_code"] = cells.get("project_code")
    if not data["project_code"]:
        row.error("project_code", "A project code is needed.")

    data["expense_date"] = None
    raw_date = cells.get("date")
    if not raw_date:
        row.error("date", "A date is needed.")
    else:
        try:
            day = parse_date(raw_date)
        except ValueError:
            row.error("date", f"'{raw_date}' is not a date: write it as YYYY-MM-DD or DD/MM/YYYY.")
        else:
            if day > today:
                row.error("date", "The date is in the future.")
            else:
                data["expense_date"] = day.isoformat()

    data["amount"] = None
    raw_amount = cells.get("amount")
    if not raw_amount:
        row.error("amount", "The amount is needed.")
    else:
        try:
            amount = parse_amount(raw_amount)
        except ValueError:
            row.error("amount", f"'{raw_amount}' is not an amount: use digits with at most two decimals, like 45,000.")
        else:
            if amount <= Decimal("0"):
                row.error("amount", "The amount must be more than zero.")
            else:
                data["amount"] = str(amount)

    data["gst"] = None
    raw_gst = cells.get("gst")
    if raw_gst:
        try:
            gst = parse_amount(raw_gst)
        except ValueError:
            row.error("gst", f"'{raw_gst}' is not an amount: use digits with at most two decimals, like 8,100.")
        else:
            data["gst"] = str(gst) if gst > Decimal("0") else None

    data["category"] = cells.get("category")
    if not data["category"]:
        row.error("category", "A category is needed.")

    data["description"] = cells.get("description")
    if not data["description"]:
        row.error("description", "A description is needed.")
    elif len(data["description"]) > 500:
        row.error("description", "The description is longer than 500 characters.")

    data["account"] = cells.get("account")
    day = date.fromisoformat(data["expense_date"]) if data["expense_date"] else None
    data["before_books_start"] = books_start.is_history(start, day)
    return row


# --- The job ------------------------------------------------------------------------------------


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False
) -> ExpenseImport:
    query = select(ExpenseImport).where(ExpenseImport.id == import_id, ExpenseImport.organization_id == org_id)
    job = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if job is None:
        raise ExpenseImportNotFoundError(import_id)
    return job


async def to_response(session: AsyncSession, job: ExpenseImport, started_by_name: Optional[str] = None) -> ExpenseImportResponse:
    counts = dict(
        (
            await session.execute(
                select(ExpenseImportRow.action, func.count())
                .where(ExpenseImportRow.import_id == job.id)
                .group_by(ExpenseImportRow.action)
            )
        ).all()
    )
    return ExpenseImportResponse(
        id=job.id,
        file_name=job.file_name,
        status=job.status,
        total_rows=job.total_rows,
        project_import_id=job.project_import_id,
        checked_rows=sum(counts.values()),
        to_create=counts.get("create", 0),
        to_skip=counts.get("skip", 0),
        error_rows=counts.get("error", 0),
        created=job.created,
        skipped=job.skipped,
        failure=job.failure,
        started_by=UserRef(id=job.started_by, name=started_by_name or "Someone"),
        started_at=job.started_at,
        finished_at=job.finished_at,
        version=job.version,
    )


def row_response(row: ExpenseImportRow) -> ExpenseImportRowResponse:
    data = row.data or {}
    return ExpenseImportRowResponse(
        row_no=row.row_no,
        reference=row.external_ref,
        project_code=data.get("project_code"),
        project_id=data.get("project_id"),
        project_name=data.get("project_name"),
        project_in_file_row=data.get("project_in_file_row"),
        expense_date=data.get("expense_date"),
        amount=data.get("amount"),
        gst=data.get("gst"),
        category_code=data.get("category_code"),
        category_name=data.get("category_name"),
        before_books_start=bool(data.get("before_books_start")),
        action=row.action,
        errors=[RowProblem(**p) for p in row.errors or []],
        warnings=[RowProblem(**p) for p in row.warnings or []],
        outcome=row.outcome,
        skip_reason=row.skip_reason,
        expense_id=row.expense_id,
    )


async def start(
    session: AsyncSession, actor: Actor, data: ExpenseImportCreate, delivery: Optional[DeliveryClient] = None
) -> ExpenseImport:
    if data.total_rows > MAX_FILE_ROWS:
        raise ValidationFailedError(
            "total_rows", f"An expense file can have at most {MAX_FILE_ROWS:,} rows. Split it into several files."
        )
    if await books_start.start_date(session, actor.organization_id) is None:
        raise BooksStartNotSetError()
    if data.project_import_id is not None:
        # Fail now, not at the first check, when it is not this organization's projects import (404) or Delivery is down (503).
        if delivery is None:
            raise DeliveryUnavailableError()
        await delivery.project_import(actor.organization_id, data.project_import_id, [])
    job = ExpenseImport(
        organization_id=actor.organization_id, file_name=data.file_name, status="checking", total_rows=data.total_rows,
        project_import_id=data.project_import_id, created=0, skipped=0, started_by=actor.user_id, started_at=_now(), version=1,
    )
    session.add(job)
    await session.flush()
    return job


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> ExpenseImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(session: AsyncSession, org_id: uuid.UUID, limit: int) -> list[ExpenseImport]:
    query = select(ExpenseImport).where(ExpenseImport.organization_id == org_id).order_by(ExpenseImport.started_at.desc()).limit(limit)
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> ExpenseImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    query = (
        select(ExpenseImportRow)
        .where(ExpenseImportRow.import_id == import_id, ExpenseImportRow.row_no > after_row)
        .order_by(ExpenseImportRow.row_no)
    )
    if problems_only:
        query = query.where(ExpenseImportRow.action == "error")
    rows = list((await session.execute(query.limit(limit + 1))).scalars())
    has_more = len(rows) > limit
    page = rows[:limit]
    return ExpenseImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking -----------------------------------------------------------------------------------


async def _categories(session: AsyncSession, org_id: uuid.UUID) -> list[ExpenseCategory]:
    await categories.ensure_builtin_categories(session, org_id)
    return list(
        (
            await session.execute(
                select(ExpenseCategory).where(ExpenseCategory.organization_id == org_id).order_by(ExpenseCategory.name)
            )
        ).scalars()
    )


def find_category(all_categories: list[ExpenseCategory], text: str) -> tuple[Optional[ExpenseCategory], Optional[str]]:
    """The category written as its code, its name or the listed "code name" among those switched on; (None, why not) when it is not one."""
    wanted = _key(text)
    usable = [c for c in all_categories if c.is_active]
    by_code = [c for c in usable if _key(c.code) == wanted]
    if by_code:
        return by_code[0], None
    listed = [c for c in usable if _key(f"{c.code} {c.name}") == wanted]  # the text the format lists
    if listed:
        return listed[0], None
    named = [c for c in usable if _key(c.name) == wanted]
    if len(named) == 1:
        return named[0], None
    if len(named) > 1:
        codes = ", ".join(sorted(c.code for c in named))
        return None, f"More than one category is called '{text}' (codes {codes}): write the code instead."
    if any(wanted in (_key(c.code), _key(c.name), _key(f"{c.code} {c.name}")) for c in all_categories):
        return None, f"The category '{text}' is switched off. Use one of: {_listed(usable)}."
    return None, f"'{text}' is not a category. Use one of: {_listed(usable)}."


def _listed(usable: list[ExpenseCategory]) -> str:
    return ", ".join(f"{c.code} {c.name}" for c in usable)


def _differences(existing: Expense, data: dict, category: Optional[ExpenseCategory]) -> str:
    """What the stored cost of a reference has other than the row says (amount, date, project, category), or ''."""
    diffs = []
    if str(Decimal(str(existing.amount)).quantize(_TWO_PLACES)) != data.get("amount"):
        diffs.append(f"amount ({Decimal(str(existing.amount)).quantize(_TWO_PLACES)})")
    if existing.expense_date.isoformat() != data.get("expense_date"):
        diffs.append(f"date ({existing.expense_date.isoformat()})")
    if existing.work_unit_id is None or str(existing.work_unit_id) != data.get("project_id"):
        diffs.append("project")
    if category is not None and existing.category_id != category.id:
        diffs.append("category")
    return ", ".join(diffs)


def _fingerprint(project_id: str, day: str, amount: str) -> str:
    return f"{project_id}|{day}|{amount}"


async def check_rows(
    session: AsyncSession,
    delivery: Optional[DeliveryClient],
    org_id: uuid.UUID,
    import_id: uuid.UUID,
    rows: list[ExpenseImportRowInput],
) -> tuple[ExpenseImport, list[ExpenseImportRow]]:
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise ExpenseImportClosedError(job.status)
    start = await books_start.start_date(session, org_id)
    if start is None:
        raise BooksStartNotSetError()
    if delivery is None:
        raise DeliveryUnavailableError()

    by_row_no = {r.row_no: r for r in rows}
    row_nos = set(by_row_no)
    others = (
        await session.execute(
            select(func.count()).where(ExpenseImportRow.import_id == job.id, ExpenseImportRow.row_no.not_in(row_nos))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise ExpenseImportTooManyRowsError(job.total_rows)

    today = india_today()
    checked = {row_no: check_values(r.values, today, start) for row_no, r in by_row_no.items()}

    codes = [c.data["project_code"] for c in checked.values() if c.data["project_code"]]
    found = await project_lookup.lookup(delivery, org_id, codes, job.project_import_id)
    projects = found.projects

    accounts = await _money_accounts(session, org_id)
    all_categories = await _categories(session, org_id)

    refs = {norm_ref(c.data["reference"]) for c in checked.values() if c.data["reference"]}
    in_database: dict[str, Expense] = {}
    earlier_refs: dict[str, int] = {}
    if refs:
        for expense in (
            await session.execute(
                select(Expense).where(Expense.organization_id == org_id, func.lower(func.trim(Expense.external_ref)).in_(refs))
            )
        ).scalars():
            in_database[norm_ref(expense.external_ref)] = expense
        for ref_value, row_no in (
            await session.execute(
                select(ExpenseImportRow.external_ref, ExpenseImportRow.row_no).where(
                    ExpenseImportRow.import_id == job.id,
                    ExpenseImportRow.row_no.not_in(row_nos),
                    func.lower(func.trim(ExpenseImportRow.external_ref)).in_(refs),
                )
            )
        ).all():
            key = norm_ref(ref_value)
            earlier_refs[key] = min(row_no, earlier_refs.get(key, row_no))

    # Costs already recorded for the same project on the same day for the same amount.
    project_ids = {ref.id for ref in projects.values()}
    days = [date.fromisoformat(c.data["expense_date"]) for c in checked.values() if c.data["expense_date"]]
    recorded: dict[tuple[uuid.UUID, str, str], str] = {}
    if project_ids and days:
        for work_unit_id, day, amount, external_ref, description in (
            await session.execute(
                select(Expense.work_unit_id, Expense.expense_date, Expense.amount, Expense.external_ref, Expense.description).where(
                    Expense.organization_id == org_id,
                    Expense.work_unit_id.in_(project_ids),
                    Expense.expense_date >= min(days),
                    Expense.expense_date <= max(days),
                )
            )
        ).all():
            key = (work_unit_id, day.isoformat(), str(Decimal(str(amount)).quantize(_TWO_PLACES)))
            recorded.setdefault(key, external_ref or description[:40])

    fingerprints: dict[int, str] = {}
    for row_no in sorted(checked):
        data = checked[row_no].data
        if data["project_code"] and (key := found.key_of(data["project_code"].lower())) and data["expense_date"] and data["amount"]:
            fingerprints[row_no] = _fingerprint(key, data["expense_date"], data["amount"])
    earlier_prints: dict[str, int] = {}
    if fingerprints:
        for print_value, row_no in (
            await session.execute(
                select(ExpenseImportRow.fingerprint, ExpenseImportRow.row_no).where(
                    ExpenseImportRow.import_id == job.id,
                    ExpenseImportRow.row_no.not_in(row_nos),
                    ExpenseImportRow.fingerprint.in_(set(fingerprints.values())),
                )
            )
        ).all():
            earlier_prints[print_value] = min(row_no, earlier_prints.get(print_value, row_no))

    month_cache: dict[date, Optional[str]] = {}
    first_ref: dict[str, int] = {}
    first_print: dict[str, int] = {}
    kept: list[ExpenseImportRow] = []
    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        action = "create"

        token = (data["project_code"] or "").lower()
        project = projects.get(token) if data["project_code"] else None
        pending = found.pending.get(token) if data["project_code"] else None
        if token in found.problems:
            row.error("project_code", found.problems[token])
        elif data["project_code"] and project is None and pending is None:
            suffix = "" if job.project_import_id is None else ", and the projects of this file do not add one"
            row.error("project_code", f"No project has the code '{data['project_code']}'{suffix}.")
        data["project_id"] = str(project.id) if project else None
        if project is not None and project.code and job.project_import_id is not None:
            data["project_code"] = project.code  # the file may name it by its reference; the run looks the code up again
        data["project_name"] = project.name if project else (pending.project_name if pending else None)
        data["project_in_file_row"] = pending.row_no if pending else None
        # A project only the file adds so far: found again, as the real project, when the costs run.
        data["project_pending"] = {"code": data["project_code"], "row_no": pending.row_no} if pending and not row.errors else None

        category: Optional[ExpenseCategory] = None
        data["category_id"] = data["category_code"] = data["category_name"] = None
        if data["category"]:
            category, why = find_category(all_categories, data["category"])
            if category is None:
                row.error("category", why)
            else:
                data["category_id"], data["category_code"], data["category_name"] = str(category.id), category.code, category.name

        data["account_id"] = None
        if data["account"]:
            account, why = _find_account(accounts, data["account"])
            if account is None:
                row.error("account", why)
            else:
                data["account_id"] = str(account.id)

        ref = data["reference"]
        existing: Optional[Expense] = None
        if ref:
            key = norm_ref(ref)
            earlier = earlier_refs.get(key) or first_ref.get(key)
            if earlier is not None:
                row.error("reference", f"Row {earlier} already has the reference '{ref}' (capitals and spaces do not matter).")
            first_ref.setdefault(key, row_no)
            existing = in_database.get(key)
            if existing is not None and not row.errors:
                action = "skip"
                differs = _differences(existing, data, category)
                note = "A cost with this reference is already in: it will be skipped."
                if differs:
                    note = f"{note[:-1]}, but it has a different {differs} from this row."
                row.warn("reference", note)
                data["skip_note"] = note[:250]
                data["existing_expense_id"] = str(existing.id)
            elif existing is not None:
                row.warn("reference", "A cost with this reference is already in.")

        if data["expense_date"] and not data["before_books_start"] and action != "skip":
            problem = await _month_problem(session, org_id, date.fromisoformat(data["expense_date"]), month_cache)
            if problem:
                row.error("date", problem)

        fingerprint = fingerprints.get(row_no)
        if fingerprint is not None and action != "skip":
            other = earlier_prints.get(fingerprint) or first_print.get(fingerprint)
            if other is not None:
                row.warn("amount", f"Row {other} has the same project, date and amount under another reference.")
            first_print.setdefault(fingerprint, row_no)
            key2 = (project.id, data["expense_date"], data["amount"]) if project else None
            if key2 in recorded:
                row.warn("amount", f"Cost {recorded[key2]} already has the same project, date and amount.")

        if data["before_books_start"] and not row.errors:
            row.warn("date", "Before the books start date: kept as history, without entries in the books.")

        kept.append(
            ExpenseImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ref,
                fingerprint=fingerprint if not row.errors else None,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                expense_id=existing.id if existing is not None and not row.errors and action == "skip" else None,
            )
        )

    await session.execute(
        delete(ExpenseImportRow).where(ExpenseImportRow.import_id == job.id, ExpenseImportRow.row_no.in_(row_nos))
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


# --- Running ------------------------------------------------------------------------------------


async def run(
    session: AsyncSession, delivery: Optional[DeliveryClient], actor: Actor, import_id: uuid.UUID, skip_errors: bool
) -> ExpenseImport:
    org_id = actor.organization_id
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise ExpenseImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise ExpenseImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise ExpenseImportHasErrorsError(summary.error_rows)
    if delivery is None:
        raise DeliveryUnavailableError()

    rows = list(
        (await session.execute(select(ExpenseImportRow).where(ExpenseImportRow.import_id == job.id).order_by(ExpenseImportRow.row_no))).scalars()
    )
    kept = [(row, uuid.UUID(row.data["existing_expense_id"]) if row.data.get("existing_expense_id") else None) for row in rows]
    resolution = await project_lookup.require_imported(delivery, job, rows)  # 409 here leaves the job open
    try:
        await _resolve_pending(resolution, rows)
        to_write = await _recheck(session, delivery, org_id, rows)
        async with session.begin_nested():
            created = await _write(session, actor, job, to_write)
    except _Stop as stop:
        return _failed(job, str(stop), kept)
    except DeliveryUnavailableError:
        raise  # not the file's fault: the job stays open to run again
    except FinanceServiceError as exc:
        message = exc.detail["message"] if isinstance(exc.detail, dict) else str(exc.detail)
        return _failed(job, message, kept)
    except FinanceError as exc:
        return _failed(job, exc.message, kept)
    except IntegrityError as exc:
        if "external_ref" in str(exc):
            return _failed(
                job,
                "A cost reference is used twice (references that differ only in capitals or accents count as the same). "
                "Check the file again.",
                kept,
            )
        return _failed(job, f"Something went wrong saving the costs ({type(exc).__name__}).", kept)
    except (SQLAlchemyError, ValueError) as exc:
        return _failed(job, f"Something went wrong saving the costs ({type(exc).__name__}).", kept)

    for row in rows:
        if row.outcome is None:
            row.outcome = "skipped"
            row.skip_reason = row.skip_reason or (
                "The row had errors." if row.action == "error" else row.data.get("skip_note") or "Already imported."
            )
    job.status = "imported"
    job.created = created
    job.skipped = sum(1 for r in rows if r.outcome == "skipped")
    job.finished_at = _now()
    job.version += 1
    return job


def _failed(job: ExpenseImport, reason: str, rows: list[tuple[ExpenseImportRow, Optional[uuid.UUID]]]) -> ExpenseImport:
    """`rows`: each row with the expense its reference already had when it was checked (read before any rollback)."""
    for row, existing in rows:
        row.outcome = row.skip_reason = None
        row.expense_id = existing
    job.status = "failed"
    job.failure = f"The import stopped and nothing was imported. {reason}"
    job.finished_at = _now()
    job.version += 1
    return job


async def _resolve_pending(resolution: Optional[ProjectImportAnswer], rows: list[ExpenseImportRow]) -> None:
    """Each project that was only in the projects of the file when the costs were checked becomes the real project the
    projects import made or matched; anything missing or changed stops the run."""
    if resolution is None:
        return
    resolved: list[tuple[ExpenseImportRow, dict]] = []
    for row in rows:
        pend = (row.data or {}).get("project_pending")
        if not pend or row.action != "create":
            continue
        label = f"Row {row.row_no}: "
        said = resolution.codes.get((pend["code"] or "").strip().lower())
        if said is None or said.status != "exists" or said.project_id is None:
            raise _Stop(f"{label}project '{pend['code']}' is no longer there. Check the file again.")
        if said.row_no != pend["row_no"]:
            raise _Stop(f"{label}the projects of the file have changed since the costs were checked. Check the file again.")
        resolved.append((row, {
            **row.data, "project_id": str(said.project_id), "project_code": said.project_code or pend["code"],
            "project_name": said.project_name, "project_pending": None,
        }))
    for row, data in resolved:  # nothing is touched unless every project is there
        row.data = data


async def _recheck(
    session: AsyncSession, delivery: DeliveryClient, org_id: uuid.UUID, rows: list[ExpenseImportRow]
) -> list[ExpenseImportRow]:
    """The rows still safe to write; rows whose reference is now taken are marked skipped."""
    start = await books_start.start_date(session, org_id)
    if start is None:
        raise _Stop("The books start date is no longer set.")
    writable = [r for r in rows if r.action == "create"]

    refs = [norm_ref(r.external_ref) for r in writable if r.external_ref]
    taken: dict[str, uuid.UUID] = {}
    for offset in range(0, len(refs), LOOKUP_BATCH_SIZE):
        for expense in (
            await session.execute(
                select(Expense).where(
                    Expense.organization_id == org_id,
                    func.lower(func.trim(Expense.external_ref)).in_(refs[offset : offset + LOOKUP_BATCH_SIZE]),
                )
            )
        ).scalars():
            taken[norm_ref(expense.external_ref)] = expense.id
    for row in writable:
        if row.external_ref and norm_ref(row.external_ref) in taken:
            row.outcome = "skipped"
            row.expense_id = taken[norm_ref(row.external_ref)]
            row.skip_reason = "A cost with this reference was added after the file was checked."
    writable = [r for r in writable if r.outcome is None]

    codes = list(dict.fromkeys(r.data["project_code"] for r in writable))
    projects: dict[str, ProjectRef] = {}
    for offset in range(0, len(codes), LOOKUP_BATCH_SIZE):
        projects.update(await delivery.projects_by_code(org_id, codes[offset : offset + LOOKUP_BATCH_SIZE]))

    accounts = {str(a.id) for a in await _money_accounts(session, org_id)}
    usable = {str(c.id) for c in await _categories(session, org_id) if c.is_active}
    month_cache: dict[date, Optional[str]] = {}
    for row in writable:
        data = row.data
        label = f"Row {row.row_no}: "
        project = projects.get(data["project_code"].lower())
        if project is None or str(project.id) != data["project_id"]:
            raise _Stop(f"{label}project '{data['project_code']}' has changed since the file was checked. Check the file again.")
        if data["category_id"] not in usable:
            raise _Stop(f"{label}the category '{data['category']}' is no longer available. Check the file again.")
        if data.get("account_id") and data["account_id"] not in accounts:
            raise _Stop(f"{label}the account '{data['account']}' is no longer active. Check the file again.")
        day = date.fromisoformat(data["expense_date"])
        if books_start.is_history(start, day) != bool(data["before_books_start"]):
            raise _Stop(f"{label}the books start date has moved since the file was checked. Check the file again.")
        if not data["before_books_start"]:
            problem = await _month_problem(session, org_id, day, month_cache)
            if problem:
                raise _Stop(f"{label}{problem}")
    return writable


async def _write(session: AsyncSession, actor: Actor, job: ExpenseImport, rows: list[ExpenseImportRow]) -> int:
    org_id = actor.organization_id
    # The chart of accounts is seeded once for the whole run, not again for every account a posting looks up.
    await chart_of_accounts.ensure_chart(session, org_id)
    session.info["chart_seeded"] = org_id
    try:
        return await _write_rows(session, actor, job, rows)
    finally:
        session.info.pop("chart_seeded", None)


async def _write_rows(session: AsyncSession, actor: Actor, job: ExpenseImport, rows: list[ExpenseImportRow]) -> int:
    org_id = actor.organization_id
    start = await books_start.start_date(session, org_id)
    currency = await settings_service.default_currency(session, org_id)
    by_id = {str(c.id): c for c in await _categories(session, org_id)}
    now = _now()
    created = 0
    for row in rows:
        data = row.data
        day = date.fromisoformat(data["expense_date"])
        expense = Expense(
            id=uuid.uuid4(),
            organization_id=org_id,
            category_id=uuid.UUID(data["category_id"]),
            description=data["description"],
            expense_date=day,
            amount=Decimal(data["amount"]),
            tax_amount=Decimal(data["gst"]) if data.get("gst") else Decimal("0"),
            currency=currency,
            payment_status="paid",
            paid_on=day,
            paid_from_account_id=uuid.UUID(data["account_id"]) if data.get("account_id") else None,
            work_unit_id=uuid.UUID(data["project_id"]),
            # Imported costs were approved and paid long ago: no approval request, whatever the size.
            approval_status=APPROVED,
            decided_by=actor.user_id,
            decided_at=now,
            decision_comment=f"Imported from {job.file_name} (row {row.row_no})"[:500],
            approval_version=0,
            history_only=books_start.is_history(start, day),
            external_ref=row.external_ref,
            notes=f"Imported from {job.file_name}, row {row.row_no}.",
            created_by=actor.user_id,
        )
        session.add(expense)
        await session.flush()
        await ledger_postings.sync_expense(session, expense, by_id[data["category_id"]], created_by=actor.user_id)
        row.outcome = "created"
        row.expense_id = expense.id
        created += 1
    return created
