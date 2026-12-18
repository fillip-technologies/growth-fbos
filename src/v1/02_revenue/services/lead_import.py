"""
Importing leads from a CSV file of an earlier system, checked first and written all at once.

1. `start`: the person names the file and how many lead rows it has.
2. `check_rows`, batch by batch: each row is checked and kept on the import with what will be
   written, its errors and warnings, and what will happen to it (create, update, skip, error).
   Nothing is written to leads.
3. `run`: once every row is checked and none has an error (or rows with errors are to be
   skipped), every row is written in one transaction. If writing fails, nothing is written
   and the import is marked failed with the reason; it is never left half done.

The browser reads the file and matches its columns; `FORMAT` (served at
GET /lead-imports/format) is the one description of the columns, for the screen, the template
CSV and these checks. Imported leads start their history with one `created` entry dated when
they first came in; nobody is notified and no follow-up tasks are made.
"""
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Optional

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    LeadImportClosedError,
    LeadImportHasErrorsError,
    LeadImportNotCheckedError,
    LeadImportNotFoundError,
    LeadImportTooManyRowsError,
)
from models.client import Client
from services.campaign_service import load_campaign_matcher
from models.lead import Lead
from models.lead_import import LeadImport, LeadImportRow
from models.market_segment import MarketSegment
from permissions import LEAD_WRITE
from schemas.lead_import import (
    MAX_BATCH_ROWS,
    MAX_FILE_ROWS,
    ColumnFormat,
    LeadImportCreate,
    LeadImportFormat,
    LeadImportResponse,
    LeadImportRowInput,
    LeadImportRowResponse,
    LeadImportRowsPage,
    RowProblem,
)
from schemas.opportunity import UserRef
from services.identity_client import Actor, IdentityClient
from services.lead_service import OPEN_STATUSES, lead_code, merge_attributes, next_lead_number, now_utc, record_event

logger = logging.getLogger("revenue.lead_import")

SOURCES = ("website", "referral", "campaign", "walk_in", "partner", "other")
STATUSES = ("new", "contacted", "qualified", "disqualified")
LOSS_REASONS = ("no_budget", "no_need", "unreachable", "duplicate", "competitor", "other")
CONSENT_YES = {"yes", "y", "true", "1"}
CONSENT_NO = {"no", "n", "false", "0"}
CONSENT_TEXT = "Consent as recorded in the earlier system the lead was imported from."
DATE_FORMATS = ["YYYY-MM-DD", "DD/MM/YYYY"]
# Identity answers at most this many emails per lookup.
EMAIL_LOOKUP_SIZE = 200

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_CHARACTERS = re.compile(r"^[0-9+\-(). ]+$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INDIAN_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")

COLUMNS: list[ColumnFormat] = [
    ColumnFormat(
        key="external_ref", label="External ref", required="recommended", example="OLD-1001",
        description="The lead's id in the old system. Importing the same file again skips (or updates) these leads instead of copying them.",
    ),
    ColumnFormat(key="contact_name", label="Contact name", required="yes", example="Priya Sharma", description="The person's name."),
    ColumnFormat(
        key="contact_email", label="Contact email", required="email_or_phone", example="priya@acme.in",
        description="Their email. Each lead needs an email or a phone.",
    ),
    ColumnFormat(
        key="contact_phone", label="Contact phone", required="email_or_phone", example="9876543210",
        description="Their phone. A 10-digit number gets +91 in front.",
    ),
    ColumnFormat(key="company_name", label="Company", required="no", example="Acme Pvt Ltd", description="Their company."),
    ColumnFormat(
        key="source", label="Source", required="no", allowed=list(SOURCES), example="referral",
        description="Where the lead came from. Anything else, or blank, is recorded as other.",
    ),
    ColumnFormat(key="campaign", label="Campaign", required="no", example="Diwali-2025", description="Campaign name or code."),
    ColumnFormat(key="segment", label="Market segment", required="no", example="ENT", description="Market segment code or name."),
    ColumnFormat(
        key="owner_email", label="Owner email", required="no", example="rahul@yourcompany.in",
        description="Email of the person handling the lead. Someone not found, or not allowed to work leads, leaves the lead unclaimed.",
    ),
    ColumnFormat(
        key="status", label="Status", required="no", allowed=[*STATUSES, "lost"], example="contacted",
        description="Where the lead stands; blank is new. lost is recorded as disqualified. Converted leads come with the customers import.",
    ),
    ColumnFormat(
        key="loss_reason", label="Loss reason", required="when_disqualified", allowed=list(LOSS_REASONS), example="competitor",
        description="Why a disqualified (or lost) lead was dropped; blank is other.",
    ),
    ColumnFormat(
        key="next_follow_up_on", label="Next follow-up", required="no", example="2026-12-20",
        description="The next follow-up date. A past date shows the lead as overdue.",
    ),
    ColumnFormat(
        key="created_on", label="Created on", required="no", example="2025-03-14",
        description="When the lead first came in, not in the future; blank is the import date.",
    ),
    ColumnFormat(
        key="consent", label="Consent", required="no", allowed=["yes", "no"], example="yes",
        description="Whether the person agreed to marketing messages; blank is no.",
    ),
    ColumnFormat(
        key="notes", label="Notes", required="no", example="Asked for a demo in January",
        description="Kept as the note on the lead's first history entry.",
    ),
    ColumnFormat(
        key="lead_name", label="Lead name", required="no", example="Acme website revamp",
        description="The old system's name for the lead, kept with its imported details (the lead's own name is its new code).",
    ),
    ColumnFormat(
        key="business_line", label="Business line", required="no", example="Web development",
        description="Business line or vertical, kept with the imported details for now.",
    ),
    ColumnFormat(
        key="customer_code", label="Customer code", required="no", example="ACME-001",
        description="For a converted lead, the code (or external_ref) of the already-imported customer it became.",
    ),
]
KNOWN_COLUMNS = {column.key for column in COLUMNS}
# Columns kept with the lead's imported details rather than in a field of their own.
IMPORTED_DETAIL_COLUMNS = ("lead_name", "business_line")
# Column lengths on leads.
_LENGTHS = {"external_ref": 100, "contact_name": 255, "contact_email": 255, "company_name": 255, "campaign": 255}
_NOTES_LENGTH = 10_000
_DETAIL_LENGTH = 1_000

TEMPLATE_ROWS = [
    "external_ref,contact_name,contact_email,contact_phone,company_name,source,campaign,owner_email,status,loss_reason,next_follow_up_on,created_on,consent,notes",
    "OLD-1001,Priya Sharma,priya@acme.in,9876543210,Acme Pvt Ltd,referral,,rahul@yourcompany.in,contacted,,2026-12-20,2025-03-14,yes,Asked for a demo in January",
    "OLD-1002,Arjun Mehta,,+91 98111 22233,Mehta Traders,walk_in,,,new,,,14/06/2025,no,",
    "OLD-1003,Neha Gupta,neha@globex.com,,Globex,campaign,Diwali-2025,,lost,competitor,,2025-10-02,no,Went with a cheaper vendor",
]

FORMAT = LeadImportFormat(
    columns=COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8 (Excel: Save as CSV UTF-8), with the column names in the first row.",
        "Column names are matched without regard to case, spaces, - or _; their order does not matter.",
        "One lead per row; blank rows are left out. At most 10,000 rows per file.",
        "Each lead needs a contact name, and an email or a phone.",
        "Dates are YYYY-MM-DD or DD/MM/YYYY; nothing else.",
        "Other columns are kept with the lead's imported details.",
        "The whole file is checked first; nothing is imported until every row is checked, and then all rows are imported together.",
    ],
    template_csv="\n".join(TEMPLATE_ROWS) + "\n",
)


def column_key(header: str) -> str:
    """A column name as the format names it: `Owner Email`, `owner-email` and `OWNER_EMAIL` are `owner_email`."""
    return re.sub(r"_+", "_", re.sub(r"[\s\-]+", "_", header.strip().lower())).strip("_")


def parse_date(text: str) -> date:
    """YYYY-MM-DD or DD/MM/YYYY; anything else is refused, so no date is read the wrong way round."""
    if _ISO_DATE.match(text):
        return date.fromisoformat(text)
    match = _INDIAN_DATE.match(text)
    if match:
        day, month, year = (int(part) for part in match.groups())
        return date(year, month, day)
    raise ValueError(text)


@dataclass
class CheckedRow:
    """What one row will write (`data`), with its errors and warnings."""

    data: dict = field(default_factory=dict)
    errors: list[RowProblem] = field(default_factory=list)
    warnings: list[RowProblem] = field(default_factory=list)

    def error(self, column: Optional[str], message: str) -> None:
        self.errors.append(RowProblem(column=column, message=message))

    def warn(self, column: Optional[str], message: str) -> None:
        self.warnings.append(RowProblem(column=column, message=message))


def _cells(values: dict[str, Optional[str]]) -> dict[str, str]:
    """The row's non-blank cells by column key, trimmed."""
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


def _phone(row: CheckedRow, raw: str) -> Optional[str]:
    if not _PHONE_CHARACTERS.match(raw):
        row.error("contact_phone", f"'{raw}' is not a phone number: use digits, spaces, +, - or brackets only.")
        return None
    digits = re.sub(r"\D", "", raw)
    if not 7 <= len(digits) <= 15:
        row.error("contact_phone", f"'{raw}' is not a phone number: it needs 7 to 15 digits.")
        return None
    if raw.startswith("+"):
        return f"+{digits}"
    if len(digits) == 10:
        row.warn("contact_phone", f"+91 added: {raw} is stored as +91{digits}.")
        return f"+91{digits}"
    return digits


def _date(row: CheckedRow, cells: dict[str, str], key: str) -> Optional[date]:
    raw = cells.get(key)
    if raw is None:
        return None
    try:
        return parse_date(raw)
    except ValueError:
        row.error(key, f"'{raw}' is not a date: write it as YYYY-MM-DD (2025-03-14) or DD/MM/YYYY (14/03/2025).")
        return None


def check_values(values: dict[str, Optional[str]], today: date) -> CheckedRow:
    """One row's own checks, without looking anything up: what it would write, and what is wrong with it."""
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", _LENGTHS["external_ref"])
    if data["external_ref"] is None:
        row.warn("external_ref", "No external_ref: importing this file again would add this lead a second time.")

    data["contact_name"] = _text(row, cells, "contact_name", _LENGTHS["contact_name"])
    if data["contact_name"] is None:
        row.error("contact_name", "A contact name is needed.")

    email = _text(row, cells, "contact_email", _LENGTHS["contact_email"])
    if email is not None and not _EMAIL.match(email):
        row.error("contact_email", f"'{email}' is not an email address.")
        email = None
    data["contact_email"] = email.lower() if email else None
    phone_raw = cells.get("contact_phone")
    data["contact_phone"] = _phone(row, phone_raw) if phone_raw else None
    if "contact_email" not in cells and phone_raw is None:
        row.error(None, "An email or a phone is needed.")

    data["company_name"] = _text(row, cells, "company_name", _LENGTHS["company_name"])
    data["campaign"] = _text(row, cells, "campaign", _LENGTHS["campaign"])
    data["segment"] = _text(row, cells, "segment", 255)
    data["market_segment_id"] = None

    source = column_key(cells.get("source", ""))
    if source and source not in SOURCES:
        row.warn("source", f"'{cells['source']}' is not a known source; recorded as other.")
    data["source"] = source if source in SOURCES else "other"

    status = column_key(cells.get("status", "")) or "new"
    if status == "lost":
        row.warn("status", "lost is recorded as disqualified.")
        status = "disqualified"
    if status == "converted":
        pass
    elif status not in STATUSES:
        row.error("status", f"'{cells['status']}' is not a lead status: use {', '.join(STATUSES)}, converted or lost.")
    data["status"] = status

    customer_code = _text(row, cells, "customer_code", 100)
    if status == "converted" and not customer_code:
        row.error("customer_code", "A converted lead needs customer_code naming the customer it became.")
    elif status != "converted" and customer_code:
        row.warn("customer_code", "customer_code is only used when status is converted; left out.")
        customer_code = None
    data["customer_code"] = customer_code
    data["client_id"] = None

    reason = column_key(cells.get("loss_reason", ""))
    if status == "disqualified":
        if reason not in LOSS_REASONS:
            message = f"'{cells['loss_reason']}' is not a loss reason" if reason else "No loss reason"
            row.warn("loss_reason", f"{message}; recorded as other.")
            reason = "other"
        data["loss_reason"] = reason
    else:
        if reason:
            row.warn("loss_reason", "A loss reason is kept only on a disqualified lead; left out.")
        data["loss_reason"] = None

    follow_up = _date(row, cells, "next_follow_up_on")
    if follow_up is not None and status in ("disqualified", "converted"):
        row.warn("next_follow_up_on", f"A {status} lead has no follow-up; left out.")
        follow_up = None
    elif follow_up is not None and follow_up < today:
        row.warn("next_follow_up_on", "The follow-up date has passed: the lead will show as overdue.")
    data["next_follow_up_on"] = follow_up.isoformat() if follow_up else None

    created_on = _date(row, cells, "created_on")
    if created_on is not None and created_on > today:
        row.error("created_on", "The date the lead came in cannot be in the future.")
        created_on = None
    data["created_on"] = created_on.isoformat() if created_on else None

    consent = cells.get("consent", "no").lower()
    if consent not in CONSENT_YES | CONSENT_NO:
        row.error("consent", f"'{cells['consent']}' is not yes or no.")
    data["consent"] = consent in CONSENT_YES

    notes = cells.get("notes")
    data["notes"] = notes[:_NOTES_LENGTH] if notes else None
    data["owner_email"] = cells.get("owner_email", "").lower() or None
    data["owner_user_id"] = None

    details = {key: value[:_DETAIL_LENGTH] for key, value in cells.items() if key not in KNOWN_COLUMNS or key in IMPORTED_DETAIL_COLUMNS}
    data["imported"] = details
    return row


# --- Starting, reading ---------------------------------------------------------------------


async def _import_in_org(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False) -> LeadImport:
    query = select(LeadImport).where(LeadImport.id == import_id, LeadImport.organization_id == org_id)
    job = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if job is None:
        raise LeadImportNotFoundError(import_id)
    return job


async def to_response(session: AsyncSession, job: LeadImport, started_by_name: Optional[str] = None) -> LeadImportResponse:
    counts = dict(
        (
            await session.execute(
                select(LeadImportRow.action, func.count()).where(LeadImportRow.import_id == job.id).group_by(LeadImportRow.action)
            )
        ).all()
    )
    return LeadImportResponse(
        id=job.id,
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
        started_by=UserRef(id=job.started_by, name=started_by_name or "Someone"),
        started_at=job.started_at,
        finished_at=job.finished_at,
        version=job.version,
    )


def row_response(row: LeadImportRow) -> LeadImportRowResponse:
    return LeadImportRowResponse(
        row_no=row.row_no,
        external_ref=row.external_ref,
        contact_name=(row.data or {}).get("contact_name"),
        action=row.action,
        errors=[RowProblem(**problem) for problem in row.errors or []],
        warnings=[RowProblem(**problem) for problem in row.warnings or []],
        outcome=row.outcome,
        lead_id=row.lead_id,
    )


async def start(session: AsyncSession, actor: Actor, data: LeadImportCreate) -> LeadImport:
    job = LeadImport(
        organization_id=actor.organization_id,
        file_name=data.file_name,
        status="checking",
        total_rows=data.total_rows,
        update_existing=data.update_existing,
        created=0,
        updated=0,
        skipped=0,
        started_by=actor.user_id,
        started_at=now_utc(),
        version=1,
    )
    session.add(job)
    await session.flush()
    return job


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> LeadImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(session: AsyncSession, org_id: uuid.UUID, limit: int) -> list[LeadImport]:
    query = select(LeadImport).where(LeadImport.organization_id == org_id).order_by(LeadImport.started_at.desc()).limit(limit)
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> LeadImportRowsPage:
    """The checked rows in file order; with `problems_only`, those with an error or a warning."""
    await _import_in_org(session, org_id, import_id)
    query = (
        select(LeadImportRow)
        .where(LeadImportRow.import_id == import_id, LeadImportRow.row_no > after_row)
        .order_by(LeadImportRow.row_no)
    )
    page: list[LeadImportRow] = []
    # Problems are read from each row's lists, so rows are scanned in file order until a page is full.
    for row in (await session.execute(query)).scalars():
        if problems_only and not (row.errors or row.warnings):
            continue
        page.append(row)
        if len(page) > limit:
            break
    has_more = len(page) > limit
    page = page[:limit]
    return LeadImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking ------------------------------------------------------------------------------


async def _owners(identity: IdentityClient, org_id: uuid.UUID, emails: set[str]) -> dict[str, uuid.UUID]:
    """Lower-cased email → user, for the emails of active people who may work leads."""
    found: dict[str, uuid.UUID] = {}
    ordered = sorted(emails)
    for start_at in range(0, len(ordered), EMAIL_LOOKUP_SIZE):
        people = await identity.people_by_email(org_id, ordered[start_at:start_at + EMAIL_LOOKUP_SIZE], LEAD_WRITE)
        found.update({email: person.id for email, person in people.items()})
    return found


async def _leads_by_ref(session: AsyncSession, org_id: uuid.UUID, refs: set[str]) -> dict[str, Lead]:
    if not refs:
        return {}
    rows = await session.execute(select(Lead).where(Lead.organization_id == org_id, Lead.external_ref.in_(refs)))
    return {lead.external_ref: lead for lead in rows.scalars()}


async def _open_leads_by_contact(
    session: AsyncSession, org_id: uuid.UUID, emails: set[str], phones: set[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Open leads sharing an email or a phone: email → lead code, phone → lead code."""
    conditions = []
    if emails:
        conditions.append(func.lower(Lead.contact_email).in_(emails))
    if phones:
        conditions.append(Lead.contact_phone.in_(phones))
    if not conditions:
        return {}, {}
    rows = await session.execute(
        select(Lead.name, Lead.contact_email, Lead.contact_phone).where(
            Lead.organization_id == org_id, Lead.status.in_(OPEN_STATUSES), or_(*conditions)
        )
    )
    by_email: dict[str, str] = {}
    by_phone: dict[str, str] = {}
    for code, email, phone in rows.all():
        if email:
            by_email.setdefault(email.lower(), code)
        if phone:
            by_phone.setdefault(phone, code)
    return by_email, by_phone


async def _refs_elsewhere_in_file(
    session: AsyncSession, import_id: uuid.UUID, refs: set[str], row_nos: set[int]
) -> dict[str, int]:
    """external_ref → the first other already-checked row of this file that has it."""
    if not refs:
        return {}
    rows = await session.execute(
        select(LeadImportRow.external_ref, LeadImportRow.row_no).where(
            LeadImportRow.import_id == import_id, LeadImportRow.external_ref.in_(refs), LeadImportRow.row_no.not_in(row_nos)
        ).order_by(LeadImportRow.row_no)
    )
    first: dict[str, int] = {}
    for ref, row_no in rows.all():
        first.setdefault(ref, row_no)
    return first


async def check_rows(
    session: AsyncSession, identity: IdentityClient, org_id: uuid.UUID, import_id: uuid.UUID, rows: list[LeadImportRowInput]
) -> tuple[LeadImport, list[LeadImportRow]]:
    """
    Checks a batch of the file's rows and keeps them on the import (checking a row again
    replaces it). Writes nothing to leads.
    """
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise LeadImportClosedError(job.status)
    # A row sent twice in one batch: the last one counts.
    by_row_no = {row.row_no: row for row in rows}
    others = (
        await session.execute(
            select(func.count()).where(LeadImportRow.import_id == job.id, LeadImportRow.row_no.not_in(set(by_row_no)))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise LeadImportTooManyRowsError(job.total_rows)

    today = now_utc().date()
    checked = {row_no: check_values(row.values, today) for row_no, row in by_row_no.items()}

    owner_emails = {c.data["owner_email"] for c in checked.values() if c.data["owner_email"]}
    owners = await _owners(identity, org_id, {email for email in owner_emails if _EMAIL.match(email)})
    refs = {c.data["external_ref"] for c in checked.values() if c.data["external_ref"]}
    existing = await _leads_by_ref(session, org_id, refs)
    elsewhere = await _refs_elsewhere_in_file(session, job.id, refs, set(by_row_no))
    by_email, by_phone = await _open_leads_by_contact(
        session,
        org_id,
        {c.data["contact_email"] for c in checked.values() if c.data["contact_email"]},
        {c.data["contact_phone"] for c in checked.values() if c.data["contact_phone"]},
    )
    customers_by_code, customers_by_ref = await _customers_for_converted(
        session,
        org_id,
        {c.data["customer_code"] for c in checked.values() if c.data["status"] == "converted" and c.data.get("customer_code")},
    )
    segments = list(
        (await session.execute(select(MarketSegment).where(MarketSegment.organization_id == org_id))).scalars().all()
    )
    seg_by_code = {s.code.strip().lower(): s for s in segments}
    seg_by_name = {s.name.strip().lower(): s for s in segments}

    first_row_of_ref: dict[str, int] = {}
    kept: list[LeadImportRow] = []
    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        _place_owner(row, owners)
        seg_raw = data.get("segment")
        if seg_raw:
            seg_key = seg_raw.strip().lower()
            matched_seg = seg_by_code.get(seg_key) or seg_by_name.get(seg_key)
            if matched_seg is None:
                row.error("segment", f"Unknown market segment '{seg_raw}'.")
            elif matched_seg.archived:
                row.error("segment", f"Market segment '{seg_raw}' is archived.")
            else:
                data["market_segment_id"] = str(matched_seg.id)
        if data["status"] == "converted" and data.get("customer_code"):
            ccode = data["customer_code"]
            client = customers_by_code.get(ccode.lower()) or customers_by_ref.get(ccode)
            if client is None:
                row.error("customer_code", f"No customer has code '{ccode}': import customers before converted leads.")
            else:
                data["client_id"] = str(client.id)
                data["customer_code"] = client.code
        ref = data["external_ref"]
        action = "create"
        if ref:
            other_row = elsewhere.get(ref) or first_row_of_ref.get(ref)
            if other_row is not None:
                row.error("external_ref", f"Row {other_row} has the same external_ref; each lead needs its own.")
            first_row_of_ref.setdefault(ref, row_no)
            if ref in existing:
                action = "update" if job.update_existing else "skip"
                verb = "updated (contact details and follow-up date only)" if job.update_existing else "skipped"
                row.warn("external_ref", f"Already imported as {existing[ref].name}: it will be {verb}.")
        duplicate = (data["contact_email"] and by_email.get(data["contact_email"])) or (
            data["contact_phone"] and by_phone.get(data["contact_phone"])
        )
        if duplicate and action == "create":
            row.warn(None, f"Possible duplicate of {duplicate} (same email or phone).")
        kept.append(
            LeadImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ref,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
            )
        )

    await session.execute(delete(LeadImportRow).where(LeadImportRow.import_id == job.id, LeadImportRow.row_no.in_(set(by_row_no))))
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


def _place_owner(row: CheckedRow, owners: dict[str, uuid.UUID]) -> None:
    email = row.data["owner_email"]
    if not email:
        return
    owner = owners.get(email)
    if owner is not None:
        row.data["owner_user_id"] = str(owner)
        return
    row.warn("owner_email", f"No active person who may work leads has the email {email}: the lead is left unclaimed.")
    row.data["imported"] = {**row.data["imported"], "owner_email": email}


async def _customers_for_converted(
    session: AsyncSession, org_id: uuid.UUID, codes: set[str]
) -> tuple[dict[str, Client], dict[str, Client]]:
    if not codes:
        return {}, {}
    lower_codes = {c.lower() for c in codes}
    rows = await session.execute(
        select(Client).where(
            Client.organization_id == org_id,
            or_(func.lower(Client.code).in_(lower_codes), Client.external_ref.in_(codes)),
        )
    )
    by_code: dict[str, Client] = {}
    by_ref: dict[str, Client] = {}
    for client in rows.scalars():
        by_code[client.code.lower()] = client
        if client.external_ref:
            by_ref[client.external_ref] = client
    return by_code, by_ref


async def _link_converted_leads(session: AsyncSession, job: LeadImport) -> None:
    rows = (
        await session.execute(
            select(LeadImportRow, Lead)
            .join(Lead, Lead.id == LeadImportRow.lead_id)
            .where(LeadImportRow.import_id == job.id, Lead.status == "converted")
        )
    ).all()
    for imp_row, lead in rows:
        client_id_str = (imp_row.data or {}).get("client_id")
        if client_id_str:
            lead.client_id = uuid.UUID(client_id_str)
            lead.converted_at = lead.created_at
            lead.converted_by_user_id = lead.owner_user_id
    await session.flush()


# --- Importing -----------------------------------------------------------------------------


async def run(session: AsyncSession, actor: Actor, import_id: uuid.UUID, skip_errors: bool) -> LeadImport:
    """
    Writes every checked row in one go. Refused until the whole file is checked, and while rows
    have errors unless they are to be skipped. A failure writes nothing and marks the import
    failed; the caller commits either way.
    """
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise LeadImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise LeadImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise LeadImportHasErrorsError(summary.error_rows)

    try:
        await _write_rows(session, actor, job)
        await _link_converted_leads(session, job)
    except SQLAlchemyError as exc:
        logger.exception("Lead import %s failed; nothing was imported", import_id)
        await session.rollback()
        job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
        job.status = "failed"
        job.failure = f"Writing the leads failed ({exc.__class__.__name__}); nothing was imported."
        job.finished_at = now_utc()
        job.version += 1
        await session.flush()
    return job


async def _write_rows(session: AsyncSession, actor: Actor, job: LeadImport) -> None:
    rows = list(
        (await session.execute(select(LeadImportRow).where(LeadImportRow.import_id == job.id).order_by(LeadImportRow.row_no))).scalars()
    )
    # Looked up again: a lead may have been imported since the file was checked.
    existing = await _leads_by_ref(session, job.organization_id, {r.external_ref for r in rows if r.external_ref})
    campaign_matcher = await load_campaign_matcher(session, job.organization_id)
    to_create = [r for r in rows if r.action != "error" and r.external_ref not in existing]
    first_number = await next_lead_number(session, job.organization_id, len(to_create)) if to_create else 0
    now = now_utc()

    created = updated = skipped = 0
    for row in rows:
        matched_campaign = campaign_matcher.match_exact((row.data or {}).get("campaign"))
        matched_campaign_id = matched_campaign.id if matched_campaign else None
        if row.action == "error":
            row.outcome = "skipped"
            skipped += 1
        elif row.external_ref in existing:
            lead = existing[row.external_ref]
            if job.update_existing:
                _update_lead(lead, row, job, campaign_id=matched_campaign_id)
                row.outcome, row.lead_id = "updated", lead.id
                updated += 1
            else:
                row.outcome, row.lead_id = "skipped", lead.id
                skipped += 1
        else:
            lead = _new_lead(row, job, lead_code(first_number + created), now, campaign_id=matched_campaign_id)
            session.add(lead)
            record_event(
                session, lead, "created", actor.user_id, to_user_id=lead.owner_user_id, to_status=lead.status,
                occurred_at=lead.created_at, note=_history_note(row, job),
            )
            row.outcome, row.lead_id = "created", lead.id
            created += 1

    job.status = "imported"
    job.created, job.updated, job.skipped = created, updated, skipped
    job.finished_at = now
    job.version += 1
    await session.flush()


def _consent(given: bool, captured_at: datetime) -> dict:
    return {"given": given, "text": CONSENT_TEXT, "channel": "import", "captured_at": captured_at.isoformat()}


def _imported_details(row: LeadImportRow, job: LeadImport) -> dict:
    return {"file": job.file_name, "row": row.row_no, **row.data.get("imported", {})}


def _history_note(row: LeadImportRow, job: LeadImport) -> str:
    note = f"Imported from {job.file_name} (row {row.row_no}"
    note += f", old ref {row.external_ref})." if row.external_ref else ")."
    notes = row.data.get("notes")
    return f"{note}\n{notes}" if notes else note


def _new_lead(
    row: LeadImportRow,
    job: LeadImport,
    code: str,
    now: datetime,
    *,
    campaign_id: Optional[uuid.UUID] = None,
) -> Lead:
    data = row.data
    created_on = data.get("created_on")
    created_at = datetime.combine(date.fromisoformat(created_on), time.min) if created_on else now
    follow_up = data.get("next_follow_up_on")
    owner = data.get("owner_user_id")
    return Lead(
        id=uuid.uuid4(),
        organization_id=job.organization_id,
        name=code,
        external_ref=row.external_ref,
        contact_name=data.get("contact_name"),
        contact_email=data.get("contact_email"),
        contact_phone=data.get("contact_phone"),
        company_name=data.get("company_name"),
        company_ref=data.get("campaign"),
        campaign_id=campaign_id,
        market_segment_id=uuid.UUID(data["market_segment_id"]) if data.get("market_segment_id") else None,
        source=data.get("source"),
        owner_user_id=uuid.UUID(owner) if owner else None,
        status=data.get("status") or "new",
        loss_reason=data.get("loss_reason"),
        next_follow_up_on=date.fromisoformat(follow_up) if follow_up else None,
        attributes={"consent": _consent(bool(data.get("consent")), created_at), "imported": _imported_details(row, job)},
        created_at=created_at,
        version=1,
    )


def _update_lead(
    lead: Lead,
    row: LeadImportRow,
    job: LeadImport,
    *,
    campaign_id: Optional[uuid.UUID] = None,
) -> None:
    """Contact details, the follow-up date and the imported details; never the status or the owner."""
    data = row.data
    for attribute in ("contact_name", "contact_email", "contact_phone", "company_name"):
        if data.get(attribute):
            setattr(lead, attribute, data[attribute])
    if lead.campaign_id is None and campaign_id is not None:
        lead.campaign_id = campaign_id
    if lead.market_segment_id is None and data.get("market_segment_id"):
        lead.market_segment_id = uuid.UUID(data["market_segment_id"])
    follow_up = data.get("next_follow_up_on")
    if follow_up and lead.status in OPEN_STATUSES:
        lead.next_follow_up_on = date.fromisoformat(follow_up)
    lead.attributes = merge_attributes(lead.attributes, {"imported": _imported_details(row, job)})
    lead.version += 1
