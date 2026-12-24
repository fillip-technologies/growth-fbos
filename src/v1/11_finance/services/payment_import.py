"""
Payment file import: bring in the payments an earlier system recorded, check every row first, then write all of
them in one transaction (data import plan, step B).

Rules:
- Needs the books start date; a payment dated before it is history (its customer and project, no books entries),
  one on or after it posts like any recorded payment.
- A row is a payment against a project: the project (by its code, asked of Delivery) gives the customer.
- The reference is the payment's number in the earlier system; one payment per reference, so running a file again
  skips what is already in.
- Amounts are Decimals ("1,50,000" is fine). "Amount received" excludes TDS, which is the TDS the customer withheld.
- Sends no emails or notifications. Receipt numbers come from the normal series, in the file's order.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal
import re
from typing import Optional
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from finance.errors import FinanceError
from exceptions import (
    ClientNotFoundError,
    ConflictError,
    DeliveryUnavailableError,
    FinanceServiceError,
    NotFoundError,
    ValidationFailedError,
)
from models.payment import Payment
from models.payment_import import PaymentImport, PaymentImportRow
from schemas.common import Money, UserRef
from schemas.payment import PaymentCreate
from schemas.payment_import import (
    ColumnFormat,
    PaymentImportCreate,
    PaymentImportFormat,
    PaymentImportResponse,
    PaymentImportRowInput,
    PaymentImportRowResponse,
    PaymentImportRowsPage,
    RowProblem,
)
from services import books_start, chart_of_accounts, customers
from services.import_common import (  # noqa: F401  (names the tests and callers know)
    DATE_FORMATS,
    CheckedRow,
    _TWO_PLACES,
    _cells,
    _find_account,
    _money_accounts,
    _month_problem,
    _now,
    column_key,
    norm_ref,
    parse_amount,
    parse_date,
)
from services.books_lock import india_today
from services import project_lookup
from services.delivery_client import DeliveryClient, ProjectImportAnswer, ProjectRef
from services.identity_client import Actor
from services.payment_service import PaymentService, ReceiptNumbering, receipt_format_exists
from services.posting import BOOKS_CURRENCY

METHODS = ("bank_transfer", "upi", "cheque", "card", "cash")
MAX_FILE_ROWS = 2_000
MAX_BATCH_ROWS = 500
LOOKUP_BATCH_SIZE = 200


class PaymentImportNotFoundError(NotFoundError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__("PAYMENT_IMPORT_NOT_FOUND", f"Payment import '{import_id}'")


class PaymentImportClosedError(ConflictError):
    def __init__(self, import_status: str) -> None:
        super().__init__(
            "PAYMENT_IMPORT_CLOSED",
            f"This import is already {import_status}. Start a new import to bring the file in again.",
        )


class PaymentImportTooManyRowsError(FinanceServiceError):
    def __init__(self, total_rows: int) -> None:
        super().__init__(
            422, "PAYMENT_IMPORT_TOO_MANY_ROWS", f"This import was started for {total_rows} rows, and more were sent."
        )


class PaymentImportNotCheckedError(ConflictError):
    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            "PAYMENT_IMPORT_NOT_CHECKED",
            f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
        )


class PaymentImportHasErrorsError(ConflictError):
    def __init__(self, error_rows: int) -> None:
        super().__init__(
            "PAYMENT_IMPORT_HAS_ERRORS", f"{error_rows} row(s) have errors. Fix them or import without those rows."
        )


class BooksStartNotSetError(ConflictError):
    def __init__(self) -> None:
        super().__init__(
            "BOOKS_START_NOT_SET",
            "Set the books start date in the finance settings first. It decides which payments are history and "
            "which are posted to the books.",
        )


class PaymentImportFailedError(FinanceServiceError):
    """409: the run was stopped; nothing was imported."""

    def __init__(self, import_id: uuid.UUID, reason: str) -> None:
        super().__init__(
            409, "PAYMENT_IMPORT_FAILED", f"The import stopped and nothing was imported. {reason}",
            meta={"import_id": str(import_id)},
        )


class _Stop(Exception):
    """A change since the file was checked that makes the whole import unsafe."""


PAYMENT_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="reference", label="Reference", required="yes", example="RCPT-2024-0117",
                 description="The payment's number in the earlier system, unique in the file. A payment already "
                             "imported with this reference is skipped."),
    ColumnFormat(key="project_code", label="Project code", required="yes", example="PRJ-2024-0007",
                 description="The project the payment was received for. Its customer is the payment's customer."),
    ColumnFormat(key="date", label="Date received", required="yes", example="2024-08-12",
                 description="YYYY-MM-DD or DD/MM/YYYY; not in the future."),
    ColumnFormat(key="amount_received", label="Amount received", required="yes", example="1,50,000",
                 description="What came into the account, in rupees, without the TDS. At most two decimals."),
    ColumnFormat(key="tds", label="TDS withheld", required="no", example="15,000",
                 description="Tax the customer deducted before paying. Blank means none."),
    ColumnFormat(key="method", label="Method", required="no", allowed=list(METHODS), example="bank_transfer",
                 description="How it was paid; blank means bank_transfer."),
    ColumnFormat(key="bank_reference", label="Bank reference", required="no", example="UTR123456789",
                 description="The bank's reference (UTR, cheque number)."),
    ColumnFormat(key="account", label="Received in", required="no", example="1010",
                 description="The bank or cash account it came into, by its code or name. Blank means your default."),
]

_TEMPLATE_CSV = "\n".join([
    "reference,project_code,date,amount_received,tds,method,bank_reference,account",
    "RCPT-2024-0117,PRJ-2024-0007,2024-08-12,\"1,50,000\",\"15,000\",bank_transfer,UTR123456789,",
]) + "\n"


async def format_for(session: AsyncSession, org_id: uuid.UUID) -> PaymentImportFormat:
    accounts = await _money_accounts(session, org_id)
    columns = [c.model_copy() for c in PAYMENT_COLUMNS]
    for column in columns:
        if column.key == "account":
            column.allowed = [f"{a.code} {a.name}" for a in accounts]
    return PaymentImportFormat(
        columns=columns,
        date_formats=DATE_FORMATS,
        max_rows=MAX_FILE_ROWS,
        max_batch_rows=MAX_BATCH_ROWS,
        rules=[
            "A CSV file in UTF-8, with the column names in the first row; at most 2,000 rows: split a bigger file into several.",
            "Each row is one payment received for one project. The project must be one of a customer's.",
            "Amounts in rupees, written 150000, 150000.50 or 1,50,000 (at most two decimals). "
            "Amount received does not include the TDS; the customer's total is both together.",
            "Dates must be YYYY-MM-DD or DD/MM/YYYY and not in the future.",
            "Payments dated before the books start date are kept as history on the customer and project, without "
            "entries in the books. Payments on or after it are posted like any recorded payment.",
            "A reference already used by a payment is skipped, so a file can be run again. Capitals and spaces around a "
            "reference do not matter. A reference twice in one file is an error; the same project, date and amount under two references is a warning.",
            "Payments in a month that is closed or locked cannot be imported until the month is open.",
            "No notifications are sent to customers or staff.",
        ],
        template_csv=_TEMPLATE_CSV,
    )


def check_values(values: dict[str, Optional[str]], today: date, start: Optional[date]) -> CheckedRow:
    """The checks that need only the row (and the books start date); lookups come after."""
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["reference"] = cells.get("reference")
    if not data["reference"]:
        row.error("reference", "A reference is needed: the payment's number in the earlier system.")
    elif len(data["reference"]) > 100:
        row.error("reference", "The reference is longer than 100 characters.")

    data["project_code"] = cells.get("project_code")
    if not data["project_code"]:
        row.error("project_code", "A project code is needed.")

    data["received_on"] = None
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
                data["received_on"] = day.isoformat()

    data["amount"] = None
    raw_amount = cells.get("amount_received")
    if not raw_amount:
        row.error("amount_received", "The amount received is needed.")
    else:
        try:
            amount = parse_amount(raw_amount)
        except ValueError:
            row.error("amount_received", f"'{raw_amount}' is not an amount: use digits with at most two decimals, like 1,50,000.")
        else:
            if amount <= Decimal("0"):
                row.error("amount_received", "The amount received must be more than zero.")
            else:
                data["amount"] = str(amount)

    data["tds_amount"] = None
    raw_tds = cells.get("tds")
    if raw_tds:
        try:
            tds = parse_amount(raw_tds)
        except ValueError:
            row.error("tds", f"'{raw_tds}' is not an amount: use digits with at most two decimals, like 15,000.")
        else:
            data["tds_amount"] = str(tds) if tds > Decimal("0") else None

    data["method"] = "bank_transfer"
    raw_method = cells.get("method")
    if raw_method:
        method = re.sub(r"[\s\-]+", "_", raw_method.lower())
        if method in METHODS:
            data["method"] = method
        else:
            row.error("method", f"'{raw_method}' is not a method: use one of {', '.join(METHODS)}.")

    data["bank_reference"] = cells.get("bank_reference")
    if data["bank_reference"] and len(data["bank_reference"]) > 255:
        row.error("bank_reference", "The bank reference is longer than 255 characters.")
    data["account"] = cells.get("account")

    received = date.fromisoformat(data["received_on"]) if data["received_on"] else None
    data["before_books_start"] = books_start.is_history(start, received)
    return row


# --- The job ------------------------------------------------------------------------------------


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False
) -> PaymentImport:
    query = select(PaymentImport).where(PaymentImport.id == import_id, PaymentImport.organization_id == org_id)
    job = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if job is None:
        raise PaymentImportNotFoundError(import_id)
    return job


async def to_response(session: AsyncSession, job: PaymentImport, started_by_name: Optional[str] = None) -> PaymentImportResponse:
    counts = dict(
        (
            await session.execute(
                select(PaymentImportRow.action, func.count())
                .where(PaymentImportRow.import_id == job.id)
                .group_by(PaymentImportRow.action)
            )
        ).all()
    )
    return PaymentImportResponse(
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


def row_response(row: PaymentImportRow) -> PaymentImportRowResponse:
    data = row.data or {}
    return PaymentImportRowResponse(
        row_no=row.row_no,
        reference=row.external_ref,
        project_code=data.get("project_code"),
        project_id=data.get("project_id"),
        project_name=data.get("project_name"),
        project_in_file_row=data.get("project_in_file_row"),
        customer_id=data.get("client_id"),
        customer_name=data.get("client_name"),
        received_on=data.get("received_on"),
        amount=data.get("amount"),
        tds_amount=data.get("tds_amount"),
        before_books_start=bool(data.get("before_books_start")),
        action=row.action,
        errors=[RowProblem(**p) for p in row.errors or []],
        warnings=[RowProblem(**p) for p in row.warnings or []],
        outcome=row.outcome,
        skip_reason=row.skip_reason,
        payment_id=row.payment_id,
    )


async def start(
    session: AsyncSession, actor: Actor, data: PaymentImportCreate, delivery: Optional[DeliveryClient] = None
) -> PaymentImport:
    if data.total_rows > MAX_FILE_ROWS:
        raise ValidationFailedError(
            "total_rows", f"A payment file can have at most {MAX_FILE_ROWS:,} rows. Split it into several files."
        )
    if await books_start.start_date(session, actor.organization_id) is None:
        raise BooksStartNotSetError()
    if data.project_import_id is not None:
        # Fail now, not at the first check, when it is not this organization's projects import (404) or Delivery is down (503).
        if delivery is None:
            raise DeliveryUnavailableError()
        await delivery.project_import(actor.organization_id, data.project_import_id, [])
    job = PaymentImport(
        organization_id=actor.organization_id,
        file_name=data.file_name,
        status="checking",
        total_rows=data.total_rows,
        project_import_id=data.project_import_id,
        created=0,
        skipped=0,
        started_by=actor.user_id,
        started_at=_now(),
        version=1,
    )
    session.add(job)
    await session.flush()
    return job


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> PaymentImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(session: AsyncSession, org_id: uuid.UUID, limit: int) -> list[PaymentImport]:
    query = (
        select(PaymentImport).where(PaymentImport.organization_id == org_id).order_by(PaymentImport.started_at.desc()).limit(limit)
    )
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> PaymentImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    query = (
        select(PaymentImportRow)
        .where(PaymentImportRow.import_id == import_id, PaymentImportRow.row_no > after_row)
        .order_by(PaymentImportRow.row_no)
    )
    if problems_only:
        query = query.where(PaymentImportRow.action == "error")
    rows = list((await session.execute(query.limit(limit + 1))).scalars())
    has_more = len(rows) > limit
    page = rows[:limit]
    return PaymentImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking -----------------------------------------------------------------------------------


def _differences(existing: Payment, data: dict) -> str:
    """What the stored payment of a reference has other than the row says (amount, date, project), or ''."""
    diffs = []
    if str(Decimal(str(existing.amount)).quantize(_TWO_PLACES)) != data.get("amount"):
        diffs.append(f"amount ({Decimal(str(existing.amount)).quantize(_TWO_PLACES)})")
    if existing.received_at and existing.received_at.date().isoformat() != data.get("received_on"):
        diffs.append(f"date ({existing.received_at.date().isoformat()})")
    if existing.work_unit_id is None or str(existing.work_unit_id) != data.get("project_id"):
        diffs.append("project")
    return ", ".join(diffs)


def _fingerprint(project_id: str, day: str, amount: str) -> str:
    return f"{project_id}|{day}|{amount}"


async def check_rows(
    session: AsyncSession,
    delivery: Optional[DeliveryClient],
    org_id: uuid.UUID,
    import_id: uuid.UUID,
    rows: list[PaymentImportRowInput],
) -> tuple[PaymentImport, list[PaymentImportRow]]:
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise PaymentImportClosedError(job.status)
    start = await books_start.start_date(session, org_id)
    if start is None:
        raise BooksStartNotSetError()
    if delivery is None:
        raise DeliveryUnavailableError()

    by_row_no = {r.row_no: r for r in rows}
    row_nos = set(by_row_no)
    others = (
        await session.execute(
            select(func.count()).where(PaymentImportRow.import_id == job.id, PaymentImportRow.row_no.not_in(row_nos))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise PaymentImportTooManyRowsError(job.total_rows)

    today = india_today()
    checked = {row_no: check_values(r.values, today, start) for row_no, r in by_row_no.items()}

    # Projects, by code (Delivery, and the projects import of the same file), then each project's customer.
    codes = [c.data["project_code"] for c in checked.values() if c.data["project_code"]]
    found = await project_lookup.lookup(delivery, org_id, codes, job.project_import_id)
    projects = found.projects
    customer_names: dict[uuid.UUID, Optional[str]] = {}
    client_ids = {ref.client_id for ref in projects.values()} | {a.client_id for a in found.pending.values()}
    for client_id in client_ids:
        if client_id is not None and client_id not in customer_names:
            try:
                customer_names[client_id] = (await customers.get(session, org_id, client_id)).name
            except ClientNotFoundError:
                customer_names[client_id] = None

    accounts = await _money_accounts(session, org_id)

    refs = {norm_ref(c.data["reference"]) for c in checked.values() if c.data["reference"]}
    in_database: dict[str, Payment] = {}
    earlier_refs: dict[str, int] = {}
    if refs:
        for payment in (
            await session.execute(
                select(Payment).where(Payment.organization_id == org_id, func.lower(func.trim(Payment.external_ref)).in_(refs))
            )
        ).scalars():
            in_database[norm_ref(payment.external_ref)] = payment
        for ref_value, row_no in (
            await session.execute(
                select(PaymentImportRow.external_ref, PaymentImportRow.row_no).where(
                    PaymentImportRow.import_id == job.id,
                    PaymentImportRow.row_no.not_in(row_nos),
                    func.lower(func.trim(PaymentImportRow.external_ref)).in_(refs),
                )
            )
        ).all():
            key = norm_ref(ref_value)
            earlier_refs[key] = min(row_no, earlier_refs.get(key, row_no))

    # Payments already recorded for the same project on the same day for the same amount.
    project_ids = {ref.id for ref in projects.values()}
    days = [date.fromisoformat(c.data["received_on"]) for c in checked.values() if c.data["received_on"]]
    recorded: dict[tuple[uuid.UUID, str, str], str] = {}
    if project_ids and days:
        for work_unit_id, received_at, amount, receipt_no, external_ref in (
            await session.execute(
                select(Payment.work_unit_id, Payment.received_at, Payment.amount, Payment.receipt_no, Payment.external_ref).where(
                    Payment.organization_id == org_id,
                    Payment.work_unit_id.in_(project_ids),
                    Payment.received_at >= datetime.combine(min(days), datetime.min.time()),
                    Payment.received_at < datetime.combine(max(days) + timedelta(days=1), datetime.min.time()),
                )
            )
        ).all():
            key = (work_unit_id, received_at.date().isoformat(), str(Decimal(str(amount)).quantize(_TWO_PLACES)))
            recorded.setdefault(key, external_ref or receipt_no)

    fingerprints = {}
    for row_no in sorted(checked):
        data = checked[row_no].data
        if data["project_code"] and (key := found.key_of(data["project_code"].lower())) and data["received_on"] and data["amount"]:
            fingerprints[row_no] = _fingerprint(key, data["received_on"], data["amount"])
    earlier_prints: dict[str, int] = {}
    if fingerprints:
        for print_value, row_no in (
            await session.execute(
                select(PaymentImportRow.fingerprint, PaymentImportRow.row_no).where(
                    PaymentImportRow.import_id == job.id,
                    PaymentImportRow.row_no.not_in(row_nos),
                    PaymentImportRow.fingerprint.in_(set(fingerprints.values())),
                )
            )
        ).all():
            earlier_prints[print_value] = min(row_no, earlier_prints.get(print_value, row_no))

    month_cache: dict[date, Optional[str]] = {}
    format_cache: dict[date, bool] = {}
    first_ref: dict[str, int] = {}
    first_print: dict[str, int] = {}
    kept: list[PaymentImportRow] = []
    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        action = "create"

        token = (data["project_code"] or "").lower()
        project = projects.get(token) if data["project_code"] else None
        pending = found.pending.get(token) if data["project_code"] else None
        if data["project_code"]:
            if token in found.problems:
                row.error("project_code", found.problems[token])
            elif pending is not None:
                if pending.client_id is None and not pending.customer_pending:
                    row.error("project_code", f"Project '{pending.project_name}' has no customer, so a payment cannot be recorded for it.")
                elif pending.client_id is not None and customer_names.get(pending.client_id) is None:
                    row.error("project_code", f"The customer of project '{pending.project_name}' was not found.")
            elif project is None:
                suffix = "" if job.project_import_id is None else ", and the projects of this file do not add one"
                row.error("project_code", f"No project has the code '{data['project_code']}'{suffix}.")
            elif project.client_id is None:
                row.error("project_code", f"Project '{project.name}' has no customer, so a payment cannot be recorded for it.")
            elif customer_names.get(project.client_id) is None:
                row.error("project_code", f"The customer of project '{project.name}' was not found.")
        data["project_id"] = str(project.id) if project else None
        if project is not None and project.code and job.project_import_id is not None:
            data["project_code"] = project.code  # the file may name it by its reference; the run looks the code up again
        data["project_name"] = project.name if project else (pending.project_name if pending else None)
        client_id = project.client_id if project else (pending.client_id if pending else None)
        data["client_id"] = str(client_id) if client_id else None
        data["client_name"] = customer_names.get(client_id) if client_id else None
        data["project_in_file_row"] = pending.row_no if pending else None
        # A project only the file adds so far: found again, as the real project, when the payments run.
        data["project_pending"] = {"code": data["project_code"], "row_no": pending.row_no} if pending and not row.errors else None

        data["account_id"] = None
        if data["account"]:
            account, why = _find_account(accounts, data["account"])
            if account is None:
                row.error("account", why)
            else:
                data["account_id"] = str(account.id)

        ref = data["reference"]
        existing_payment: Optional[Payment] = None
        if ref:
            key = norm_ref(ref)
            earlier = earlier_refs.get(key) or first_ref.get(key)
            if earlier is not None:
                row.error("reference", f"Row {earlier} already has the reference '{ref}' (capitals and spaces do not matter).")
            first_ref.setdefault(key, row_no)
            existing_payment = in_database.get(key)
            if existing_payment is not None and not row.errors:
                action = "skip"
                differs = _differences(existing_payment, data)
                note = f"A payment with this reference is already in (receipt {existing_payment.receipt_no}): it will be skipped."
                if differs:
                    note = f"{note[:-1]}, but it has a different {differs} from this row."
                row.warn("reference", note)
                data["skip_note"] = note[:250]
                data["existing_payment_id"] = str(existing_payment.id)
            elif existing_payment is not None:
                row.warn("reference", "A payment with this reference is already in.")

        if data["received_on"] and not data["before_books_start"] and action != "skip":
            day = date.fromisoformat(data["received_on"])
            problem = await _month_problem(session, org_id, day, month_cache)
            if problem:
                row.error("date", problem)
            elif day not in format_cache:
                format_cache[day] = await receipt_format_exists(session, org_id, day)
            if not problem and not format_cache[day]:
                row.error("date", "No receipt number format is set up for this date, so a payment on it cannot be posted.")

        fingerprint = fingerprints.get(row_no)
        if fingerprint is not None and action != "skip":
            other = earlier_prints.get(fingerprint) or first_print.get(fingerprint)
            if other is not None:
                row.warn("amount_received", f"Row {other} has the same project, date and amount under another reference.")
            first_print.setdefault(fingerprint, row_no)
            key = (project.id, data["received_on"], data["amount"]) if project else None
            if key in recorded:
                row.warn("amount_received", f"Payment {recorded[key]} already has the same project, date and amount.")

        if data["before_books_start"] and not row.errors:
            row.warn("date", "Before the books start date: kept as history, without entries in the books.")

        kept.append(
            PaymentImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ref,
                fingerprint=fingerprint if not row.errors else None,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
                payment_id=existing_payment.id if existing_payment is not None and not row.errors and action == "skip" else None,
            )
        )

    await session.execute(
        delete(PaymentImportRow).where(PaymentImportRow.import_id == job.id, PaymentImportRow.row_no.in_(row_nos))
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


# --- Running ------------------------------------------------------------------------------------


async def run(
    session: AsyncSession, delivery: Optional[DeliveryClient], actor: Actor, import_id: uuid.UUID, skip_errors: bool
) -> PaymentImport:
    org_id = actor.organization_id
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise PaymentImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise PaymentImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise PaymentImportHasErrorsError(summary.error_rows)
    if delivery is None:
        raise DeliveryUnavailableError()

    rows = list(
        (await session.execute(select(PaymentImportRow).where(PaymentImportRow.import_id == job.id).order_by(PaymentImportRow.row_no))).scalars()
    )
    kept = [(row, uuid.UUID(row.data["existing_payment_id"]) if row.data.get("existing_payment_id") else None) for row in rows]
    resolution = await project_lookup.require_imported(delivery, job, rows)  # 409 here leaves the job open
    try:
        # Things can change between the check and the run. Anything that makes the file unsafe stops it with
        # nothing written; a reference that has appeared since only skips its row.
        await _resolve_pending(session, org_id, resolution, rows)
        to_write = await _recheck(session, delivery, org_id, rows)
        async with session.begin_nested():
            created = await _write(session, actor, to_write)
    except _Stop as stop:
        return _failed(job, str(stop), kept)
    except DeliveryUnavailableError:
        raise  # not the file's fault: the job stays open to run again
    except FinanceServiceError as exc:
        message = exc.detail["message"] if isinstance(exc.detail, dict) else str(exc.detail)
        return _failed(job, message, kept)
    except FinanceError as exc:  # a tax-setup problem (no receipt format ...): stop cleanly, like any other
        return _failed(job, exc.message, kept)
    except IntegrityError as exc:
        if "external_ref" in str(exc):
            return _failed(
                job,
                "A payment reference is used twice (references that differ only in capitals or accents count as the "
                "same). Check the file again.",
                kept,
            )
        return _failed(job, f"Something went wrong saving the payments ({type(exc).__name__}).", kept)
    except (SQLAlchemyError, ValueError) as exc:
        return _failed(job, f"Something went wrong saving the payments ({type(exc).__name__}).", kept)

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


def _failed(job: PaymentImport, reason: str, rows: list[tuple[PaymentImportRow, Optional[uuid.UUID]]]) -> PaymentImport:
    """`rows`: each row with the payment its reference already had when it was checked (read before any rollback)."""
    for row, existing in rows:
        row.outcome = row.skip_reason = None
        row.payment_id = existing
    job.status = "failed"
    job.failure = f"The import stopped and nothing was imported. {reason}"
    job.finished_at = _now()
    job.version += 1
    return job


async def _resolve_pending(
    session: AsyncSession, org_id: uuid.UUID, resolution: Optional[ProjectImportAnswer], rows: list[PaymentImportRow]
) -> None:
    """Each project that was only in the projects of the file when the payments were checked becomes the real project the
    projects import made or matched, with its real customer; anything missing or changed stops the run."""
    if resolution is None:
        return
    resolved: list[tuple[PaymentImportRow, dict]] = []
    for row in rows:
        pend = (row.data or {}).get("project_pending")
        if not pend or row.action != "create":
            continue
        label = f"Row {row.row_no}: "
        said = resolution.codes.get((pend["code"] or "").strip().lower())
        if said is None or said.status != "exists" or said.project_id is None:
            raise _Stop(f"{label}project '{pend['code']}' is no longer there. Check the file again.")
        if said.row_no != pend["row_no"]:
            raise _Stop(f"{label}the projects of the file have changed since the payments were checked. Check the file again.")
        if said.client_id is None:
            raise _Stop(f"{label}project '{pend['code']}' has no customer. Check the file again.")
        try:
            customer = await customers.get(session, org_id, said.client_id)
        except ClientNotFoundError:
            raise _Stop(f"{label}the customer of project '{pend['code']}' is no longer there. Check the file again.") from None
        resolved.append((row, {
            **row.data, "project_id": str(said.project_id), "project_code": said.project_code or pend["code"],
            "project_name": said.project_name, "client_id": str(said.client_id), "client_name": customer.name, "project_pending": None,
        }))
    for row, data in resolved:  # nothing is touched unless every project is there
        row.data = data


async def _recheck(
    session: AsyncSession, delivery: DeliveryClient, org_id: uuid.UUID, rows: list[PaymentImportRow]
) -> list[PaymentImportRow]:
    """The rows still safe to write; rows whose reference is now taken are marked skipped."""
    start = await books_start.start_date(session, org_id)
    if start is None:
        raise _Stop("The books start date is no longer set.")
    writable = [r for r in rows if r.action == "create"]

    refs = [norm_ref(r.external_ref) for r in writable if r.external_ref]
    taken: dict[str, uuid.UUID] = {}
    for offset in range(0, len(refs), LOOKUP_BATCH_SIZE):
        for payment in (
            await session.execute(
                select(Payment).where(
                    Payment.organization_id == org_id,
                    func.lower(func.trim(Payment.external_ref)).in_(refs[offset : offset + LOOKUP_BATCH_SIZE]),
                )
            )
        ).scalars():
            taken[norm_ref(payment.external_ref)] = payment.id
    for row in writable:
        if row.external_ref and norm_ref(row.external_ref) in taken:
            row.outcome = "skipped"
            row.payment_id = taken[norm_ref(row.external_ref)]
            row.skip_reason = "A payment with this reference was added after the file was checked."
    writable = [r for r in writable if r.outcome is None]

    codes = list(dict.fromkeys(r.data["project_code"] for r in writable))
    projects: dict[str, ProjectRef] = {}
    for offset in range(0, len(codes), LOOKUP_BATCH_SIZE):
        projects.update(await delivery.projects_by_code(org_id, codes[offset : offset + LOOKUP_BATCH_SIZE]))

    accounts = {str(a.id) for a in await _money_accounts(session, org_id)}
    month_cache: dict[date, Optional[str]] = {}
    for row in writable:
        data = row.data
        label = f"Row {row.row_no}: "
        project = projects.get(data["project_code"].lower())
        if project is None or str(project.id) != data["project_id"]:
            raise _Stop(f"{label}project '{data['project_code']}' has changed since the file was checked. Check the file again.")
        if str(project.client_id) != data["client_id"]:
            raise _Stop(f"{label}project '{data['project_code']}' now belongs to another customer. Check the file again.")
        if data.get("account_id") and data["account_id"] not in accounts:
            raise _Stop(f"{label}the account '{data['account']}' is no longer active. Check the file again.")
        day = date.fromisoformat(data["received_on"])
        if books_start.is_history(start, day) != bool(data["before_books_start"]):
            raise _Stop(f"{label}the books start date has moved since the file was checked. Check the file again.")
        if not data["before_books_start"]:
            problem = await _month_problem(session, org_id, day, month_cache)
            if problem:
                raise _Stop(f"{label}{problem}")
    return writable


async def _write(session: AsyncSession, actor: Actor, rows: list[PaymentImportRow]) -> int:
    org_id = actor.organization_id
    numbering = ReceiptNumbering()
    created = 0
    # The chart of accounts is seeded once for the whole run, not again for every account a posting looks up.
    await chart_of_accounts.ensure_chart(session, org_id)
    session.info["chart_seeded"] = org_id
    try:
        created = await _write_rows(session, actor, rows, numbering)
    finally:
        session.info.pop("chart_seeded", None)
    return created


async def _write_rows(session: AsyncSession, actor: Actor, rows: list[PaymentImportRow], numbering: ReceiptNumbering) -> int:
    org_id = actor.organization_id
    created = 0
    for row in rows:
        data = row.data
        client_id = uuid.UUID(data["client_id"])
        payload = PaymentCreate(
            client_id=client_id,
            received_on=date.fromisoformat(data["received_on"]),
            amount=Money(amount=float(Decimal(data["amount"])), currency=BOOKS_CURRENCY),
            method=data["method"],
            bank_reference=data.get("bank_reference"),
            tds_amount=Money(amount=float(Decimal(data["tds_amount"])), currency=BOOKS_CURRENCY) if data.get("tds_amount") else None,
            received_in_account_id=uuid.UUID(data["account_id"]) if data.get("account_id") else None,
            work_unit_id=uuid.UUID(data["project_id"]),
        )
        payment = await PaymentService.record_payment(
            session, org_id, actor.user_id, payload,
            refresh_customer=False, external_ref=row.external_ref, numbering=numbering, respond=False,
        )
        row.outcome = "created"
        row.payment_id = payment.id
        created += 1
    return created
