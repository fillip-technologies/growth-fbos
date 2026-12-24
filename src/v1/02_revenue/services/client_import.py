"""
Customers + contacts CSV import: check every row first, then import them together in one transaction (I4).

Multi-contact customers are supported by repeating the same `external_ref` (or `code`) with
additional contact columns. Duplicate checks reuse `services.client_matches.find_matches`.
Sends no emails or notifications during import.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time
import json
import re
from typing import Optional
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientImportClosedError,
    ClientImportHasErrorsError,
    ClientImportNotCheckedError,
    ClientImportNotFoundError,
    ClientImportTooManyRowsError,
)
from finance.tax.registrations import _gstin_problem
from models.activity import Activity
from models.client import Client, ClientContact
from models.client_import import ClientImport, ClientImportRow
from models.market_segment import MarketSegment
from permissions import CLIENT_WRITE
from schemas.client_import import (
    ClientImportCreate,
    ClientImportFormat,
    ClientImportResponse,
    ClientImportRowInput,
    ClientImportRowResponse,
    ClientImportRowsPage,
    ColumnFormat,
    RowProblem,
)
from schemas.opportunity import UserRef
from services import client_matches
from services.client_service import HOME_COUNTRY
from services.identity_client import Actor, IdentityClient
from services.lead_import import DATE_FORMATS, parse_date
from services.lead_service import merge_attributes, now_utc

MAX_FILE_ROWS = 10_000
MAX_BATCH_ROWS = 500
EMAIL_LOOKUP_SIZE = 200
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_CHARACTERS = re.compile(r"^[\d\s+\-().]+$")
_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.]*$")
_PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_COUNTRY = re.compile(r"^[A-Z]{2}$")
_STATE_CODE = re.compile(r"^[0-9]{2}$")

CLIENT_TYPES = ("company", "individual", "government", "partnership", "trust", "nonprofit")
STATUSES = ("active", "prospect", "inactive")
CONSENT_YES = {"yes", "y", "true", "1"}
CONSENT_NO = {"no", "n", "false", "0", ""}

_LENGTHS = {
    "external_ref": 100,
    "code": 100,
    "name": 255,
    "legal_name": 512,
    "source": 100,
    "contact_name": 255,
    "contact_designation": 255,
    "contact_email": 255,
}
_DETAIL_LENGTH = 1_000

COLUMNS: list[ColumnFormat] = [
    ColumnFormat(
        key="external_ref", label="External reference", required="no", example="OLD-C-101",
        description="The customer's id in the earlier system. Re-importing finds it instead of adding twice.",
    ),
    ColumnFormat(
        key="code", label="Customer code", required="no", example="ACME-001",
        description="Short unique customer code (letters, digits, -, _, .). Generated as CL-NNNN when blank.",
    ),
    ColumnFormat(
        key="name", label="Customer name", required="yes", example="Acme Pvt Ltd",
        description="Display or trading name of the customer.",
    ),
    ColumnFormat(
        key="legal_name", label="Legal name", required="no", example="Acme Technologies Private Limited",
        description="Registered legal entity name.",
    ),
    ColumnFormat(
        key="client_type", label="Customer type", required="no", allowed=list(CLIENT_TYPES), example="company",
        description="Customer legal classification; defaults to company.",
    ),
    ColumnFormat(
        key="status", label="Status", required="no", allowed=list(STATUSES), example="active",
        description="active, prospect, or inactive; defaults to active.",
    ),
    ColumnFormat(
        key="gstin", label="GSTIN", required="no", example="29AABCU9603R1ZJ",
        description="15-character Indian GSTIN (verified with checksum).",
    ),
    ColumnFormat(
        key="pan", label="PAN", required="no", example="AABCU9603R",
        description="10-character PAN (inferred from valid GSTIN when blank).",
    ),
    ColumnFormat(
        key="billing_line1", label="Address line 1", required="no", example="123 MG Road",
        description="Billing street address.",
    ),
    ColumnFormat(
        key="billing_line2", label="Address line 2", required="no", example="Indiranagar",
        description="Second line of billing address.",
    ),
    ColumnFormat(
        key="billing_city", label="City", required="no", example="Bengaluru",
        description="Billing city.",
    ),
    ColumnFormat(
        key="billing_state", label="State", required="no", example="Karnataka",
        description="Billing state or province name.",
    ),
    ColumnFormat(
        key="billing_state_code", label="State code", required="no", example="29",
        description="2-digit GST state code (inferred from GSTIN if blank).",
    ),
    ColumnFormat(
        key="billing_postal_code", label="Postal code", required="no", example="560001",
        description="Postal or PIN code.",
    ),
    ColumnFormat(
        key="billing_country", label="Country", required="no", example="IN",
        description="2-letter ISO country code; defaults to IN.",
    ),
    ColumnFormat(
        key="billing_address", label="Full billing address", required="no", example="123 MG Road, Bengaluru 560001",
        description="Free-text billing address used when structured address columns are omitted.",
    ),
    ColumnFormat(
        key="owner_email", label="Account owner email", required="no", example="rahul@yourcompany.in",
        description="Work email of an active staff member who manages customers; defaults to importer.",
    ),
    ColumnFormat(
        key="source", label="Source", required="no", example="migration",
        description="Origin label; defaults to import.",
    ),
    ColumnFormat(
        key="segment", label="Market segment", required="no", example="ENT",
        description="Market segment code or name.",
    ),
    ColumnFormat(
        key="created_on", label="Customer since", required="no", example="2024-04-01",
        description="When the customer was added in the earlier system, not in the future; blank is the import date.",
    ),
    ColumnFormat(
        key="contact_name", label="Contact name", required="no", example="Priya Sharma",
        description="Person to add as a contact on this customer. Repeat customer rows to add more contacts.",
    ),
    ColumnFormat(
        key="contact_designation", label="Contact designation", required="no", example="Finance Lead",
        description="Role or job title of the contact.",
    ),
    ColumnFormat(
        key="contact_email", label="Contact email", required="no", example="priya@acme.in",
        description="Work email of the contact.",
    ),
    ColumnFormat(
        key="contact_phone", label="Contact phone", required="no", example="9876543210",
        description="Phone number of the contact; 10-digit numbers have +91 added.",
    ),
    ColumnFormat(
        key="is_primary", label="Primary contact", required="no", allowed=["yes", "no"], example="yes",
        description="Whether this is the primary contact (first contact is primary if none marked).",
    ),
]
KNOWN_COLUMNS = {c.key for c in COLUMNS}

TEMPLATE_ROWS = [
    "external_ref,code,name,legal_name,client_type,status,gstin,pan,billing_line1,billing_city,billing_state,billing_state_code,billing_postal_code,billing_country,owner_email,created_on,contact_name,contact_designation,contact_email,contact_phone,is_primary",
    "CUST-101,ACME-001,Acme Pvt Ltd,Acme Technologies Private Limited,company,active,,AABCU9603R,123 MG Road,Bengaluru,Karnataka,29,560001,IN,,2024-04-01,Priya Sharma,CFO,priya@acme.in,9876543210,yes",
    "CUST-101,ACME-001,Acme Pvt Ltd,,,,,,,,,,,,,,Rajesh Nair,Procurement,rajesh@acme.in,9811122233,no",
]

FORMAT = ClientImportFormat(
    columns=COLUMNS,
    date_formats=DATE_FORMATS,
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8 (Excel: Save as CSV UTF-8), with the column names in the first row.",
        "Column names are matched without regard to case, spaces, - or _; their order does not matter.",
        "One customer per row (repeat external_ref or code with additional contact columns to import multiple contacts).",
        "A customer already in the system is left out (or updated, if you choose) when its external_ref, code, GSTIN or exact name matches. Capitals and extra spaces do not count.",
        "A row that matches two different customers is an error; add the customer code or external_ref to say which one.",
        "The same customer on several rows is added once; repeat it only to add contacts.",
        "At most 10,000 rows per file.",
        "Other columns are kept with the customer's imported details.",
        "The whole file is checked first; nothing is imported until every row is checked.",
    ],
    template_csv="\n".join(TEMPLATE_ROWS) + "\n",
)


def column_key(header: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[\s\-]+", "_", header.strip().lower())).strip("_")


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


def _billing_address_fields(row: CheckedRow, cells: dict[str, str], gstin: Optional[str]) -> tuple[Optional[str], str, Optional[str]]:
    country = (cells.get("billing_country") or HOME_COUNTRY).upper()
    if not _COUNTRY.match(country):
        row.error("billing_country", f"'{country}' is not a 2-letter ISO country code.")
        country = HOME_COUNTRY

    raw_state_code = cells.get("billing_state_code")
    state_code: Optional[str] = None
    if raw_state_code:
        if not _STATE_CODE.match(raw_state_code):
            row.error("billing_state_code", f"'{raw_state_code}' is not a 2-digit GST state code.")
        else:
            state_code = raw_state_code
    elif gstin and len(gstin) >= 2 and gstin[:2].isdigit():
        state_code = gstin[:2]

    structured = {
        field_name: cells[csv_key]
        for csv_key, field_name in (
            ("billing_line1", "line1"),
            ("billing_line2", "line2"),
            ("billing_city", "city"),
            ("billing_state", "state"),
            ("billing_postal_code", "postal_code"),
        )
        if csv_key in cells
    }
    if state_code:
        structured["state_code"] = state_code
    if structured:
        structured["country"] = country
        return json.dumps(structured), country, state_code

    free_text = cells.get("billing_address")
    if free_text:
        return free_text[:2000], country, state_code
    return None, country, state_code


def check_values(values: dict[str, Optional[str]], today: Optional[date] = None) -> CheckedRow:
    """Syntax and field-level checks for one customer + contact CSV row (no DB lookups)."""
    today = today or now_utc().date()
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    data["external_ref"] = _text(row, cells, "external_ref", _LENGTHS["external_ref"])

    code = _text(row, cells, "code", _LENGTHS["code"])
    if code is not None and not _CODE.match(code):
        row.error("code", f"'{code}' is not a valid code: use letters, digits, -, _, or . only.")
        code = None
    data["code"] = code

    data["name"] = _text(row, cells, "name", _LENGTHS["name"])
    if data["name"] is None:
        row.error("name", "A customer name is needed.")

    data["legal_name"] = _text(row, cells, "legal_name", _LENGTHS["legal_name"])

    ctype = column_key(cells.get("client_type", "")) or "company"
    if ctype not in CLIENT_TYPES:
        row.warn("client_type", f"'{cells['client_type']}' is not a known client_type; recorded as company.")
        ctype = "company"
    data["client_type"] = ctype

    client_status = column_key(cells.get("status", "")) or "active"
    if client_status not in STATUSES:
        row.error("status", f"'{cells['status']}' is not a customer status: use active, prospect, or inactive.")
    data["status"] = client_status

    gstin_raw = cells.get("gstin")
    gstin: Optional[str] = None
    if gstin_raw:
        candidate = gstin_raw.upper()
        problem = _gstin_problem(candidate)
        if problem:
            row.error("gstin", f"'{candidate}' is not a valid GSTIN: {problem}.")
        else:
            gstin = candidate
    data["gstin"] = gstin

    pan_raw = cells.get("pan")
    pan: Optional[str] = None
    if pan_raw:
        candidate_pan = pan_raw.upper()
        if not _PAN.match(candidate_pan):
            row.error("pan", f"'{candidate_pan}' is not a valid 10-character PAN.")
        else:
            pan = candidate_pan
    if gstin and pan and gstin[2:12] != pan:
        row.error("pan", f"PAN '{pan}' does not match digits 3-12 of GSTIN '{gstin}'.")
    elif gstin and not pan:
        pan = gstin[2:12]
    data["pan"] = pan

    billing_address, country, state_code = _billing_address_fields(row, cells, gstin)
    data["billing_address"] = billing_address
    data["country"] = country
    data["state_code"] = state_code

    owner_email = cells.get("owner_email")
    if owner_email is not None and not _EMAIL.match(owner_email):
        row.error("owner_email", f"'{owner_email}' is not an email address.")
        owner_email = None
    data["owner_email"] = owner_email.lower() if owner_email else None
    data["owner_user_id"] = None

    data["source"] = _text(row, cells, "source", _LENGTHS["source"]) or "import"
    data["segment"] = _text(row, cells, "segment", 255)
    data["market_segment_id"] = None

    created_on: Optional[date] = None
    raw_created = cells.get("created_on")
    if raw_created is not None:
        try:
            created_on = parse_date(raw_created)
        except ValueError:
            row.error("created_on", f"'{raw_created}' is not a date: write it as YYYY-MM-DD (2024-04-01) or DD/MM/YYYY (01/04/2024).")
    if created_on is not None and created_on > today:
        row.error("created_on", "The date the customer was added cannot be in the future.")
        created_on = None
    data["created_on"] = created_on.isoformat() if created_on else None

    # Optional contact fields.
    contact_name = _text(row, cells, "contact_name", _LENGTHS["contact_name"])
    contact_designation = _text(row, cells, "contact_designation", _LENGTHS["contact_designation"])
    contact_email = _text(row, cells, "contact_email", _LENGTHS["contact_email"])
    if contact_email is not None and not _EMAIL.match(contact_email):
        row.error("contact_email", f"'{contact_email}' is not an email address.")
        contact_email = None
    phone_raw = cells.get("contact_phone")
    contact_phone = _phone(row, phone_raw) if phone_raw else None

    raw_primary = cells.get("is_primary", "").lower()
    if raw_primary not in CONSENT_YES | CONSENT_NO:
        row.error("is_primary", f"'{cells['is_primary']}' is not yes or no.")
    is_primary = raw_primary in CONSENT_YES

    has_contact_details = any(v is not None for v in (contact_designation, contact_email, phone_raw)) or raw_primary in CONSENT_YES
    if has_contact_details and not contact_name:
        row.error("contact_name", "A contact_name is needed when contact details are supplied.")

    data["contact_name"] = contact_name
    data["contact_designation"] = contact_designation
    data["contact_email"] = contact_email.lower() if contact_email else None
    data["contact_phone"] = contact_phone
    data["is_primary"] = is_primary
    data["has_contact"] = bool(contact_name or data["contact_email"] or data["contact_phone"])

    details = {key: value[:_DETAIL_LENGTH] for key, value in cells.items() if key not in KNOWN_COLUMNS}
    data["imported"] = details
    return row


# --- Starting, reading ---------------------------------------------------------------------


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False
) -> ClientImport:
    query = select(ClientImport).where(ClientImport.id == import_id, ClientImport.organization_id == org_id)
    job = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if job is None:
        raise ClientImportNotFoundError(import_id)
    return job


async def to_response(
    session: AsyncSession, job: ClientImport, started_by_name: Optional[str] = None
) -> ClientImportResponse:
    counts = dict(
        (
            await session.execute(
                select(ClientImportRow.action, func.count())
                .where(ClientImportRow.import_id == job.id)
                .group_by(ClientImportRow.action)
            )
        ).all()
    )
    return ClientImportResponse(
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


def row_response(row: ClientImportRow) -> ClientImportRowResponse:
    data = row.data or {}
    return ClientImportRowResponse(
        row_no=row.row_no,
        external_ref=row.external_ref,
        code=data.get("code"),
        name=data.get("name"),
        action=row.action,
        errors=[RowProblem(**p) for p in row.errors or []],
        warnings=[RowProblem(**p) for p in row.warnings or []],
        outcome=row.outcome,
        client_id=row.client_id,
    )


async def start(session: AsyncSession, actor: Actor, data: ClientImportCreate) -> ClientImport:
    job = ClientImport(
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


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> ClientImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(session: AsyncSession, org_id: uuid.UUID, limit: int) -> list[ClientImport]:
    query = (
        select(ClientImport)
        .where(ClientImport.organization_id == org_id)
        .order_by(ClientImport.started_at.desc())
        .limit(limit)
    )
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> ClientImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    query = (
        select(ClientImportRow)
        .where(ClientImportRow.import_id == import_id, ClientImportRow.row_no > after_row)
        .order_by(ClientImportRow.row_no)
    )
    page: list[ClientImportRow] = []
    for row in (await session.execute(query)).scalars():
        if problems_only and not (row.errors or row.warnings):
            continue
        page.append(row)
        if len(page) > limit:
            break
    has_more = len(page) > limit
    page = page[:limit]
    return ClientImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking ------------------------------------------------------------------------------


async def _owners(identity: IdentityClient, org_id: uuid.UUID, emails: set[str]) -> dict[str, uuid.UUID]:
    found: dict[str, uuid.UUID] = {}
    ordered = sorted(emails)
    for start_at in range(0, len(ordered), EMAIL_LOOKUP_SIZE):
        people = await identity.people_by_email(org_id, ordered[start_at : start_at + EMAIL_LOOKUP_SIZE], CLIENT_WRITE)
        found.update({email: person.id for email, person in people.items()})
    return found


def _ref_key(ref: Optional[str]) -> Optional[str]:
    """External references are the same when they differ only in capitals or surrounding spaces, as the database sees them."""
    return ref.strip().lower() if ref else None


def _name_key(name: Optional[str]) -> Optional[str]:
    """Exact-name key: capitals and extra spaces ignored, nothing else (the fuzzy matcher is a warning only)."""
    key = " ".join((name or "").lower().split())
    return key or None


@dataclass
class _Known:
    """An existing customer, reduced to the fields the match needs."""

    id: uuid.UUID
    code: str
    name: str
    external_ref: Optional[str]
    gstin: Optional[str]
    name_key: Optional[str]

    def label(self) -> str:
        return f"{self.code} ({self.name})"


@dataclass
class _KnownIndex:
    by_ref: dict[str, _Known] = field(default_factory=dict)
    by_code: dict[str, _Known] = field(default_factory=dict)
    by_gstin: dict[str, list[_Known]] = field(default_factory=dict)
    by_name: dict[str, list[_Known]] = field(default_factory=dict)


def _build_known(rows) -> _KnownIndex:
    """Index (id, code, name, external_ref, gstin) tuples by the four match keys."""
    index = _KnownIndex()
    for client_id, code, name, ref, gstin in rows:
        gstin_key = gstin.strip().upper() if gstin else None
        known = _Known(client_id, code, name, ref, gstin_key, _name_key(name))
        if ref:
            index.by_ref[_ref_key(ref)] = known
        index.by_code[code.lower()] = known
        if gstin_key:
            index.by_gstin.setdefault(gstin_key, []).append(known)
        if known.name_key:
            index.by_name.setdefault(known.name_key, []).append(known)
    return index


async def _load_known(session: AsyncSession, org_id: uuid.UUID) -> _KnownIndex:
    """Every customer of this organization (and no other), indexed by the four match keys."""
    rows = await session.execute(
        select(Client.id, Client.code, Client.name, Client.external_ref, Client.gstin)
        .where(Client.organization_id == org_id)
        .order_by(Client.code)
    )
    return _build_known(rows.all())


def _pick_weak(gstin_hits: list, name_hits: list) -> tuple[Optional[object], Optional[str], list]:
    """Which one customer a GSTIN and a name point to, or why they do not agree.

    Returns (match, problem, candidates); problem is "split" (GSTIN and name point to different
    customers), "several_gstin" or "several_name". A GSTIN that matches exactly one customer wins
    unless the name matches only other customers.
    """
    name_ids = {id(x) for x in name_hits}
    if len(gstin_hits) == 1:
        if not name_hits or id(gstin_hits[0]) in name_ids:
            return gstin_hits[0], None, []
        return None, "split", [gstin_hits[0], *name_hits]
    if len(gstin_hits) > 1:
        both = [x for x in gstin_hits if id(x) in name_ids]
        if len(both) == 1:
            return both[0], None, []
        return None, "several_gstin", gstin_hits
    if len(name_hits) > 1:
        return None, "several_name", name_hits
    if name_hits:
        return name_hits[0], None, []
    return None, None, []


def _find_existing(
    index: _KnownIndex, ref: Optional[str], code: Optional[str], gstin: Optional[str], name_key: Optional[str]
) -> tuple[Optional[_Known], Optional[RowProblem], str]:
    """The one existing customer this row is, by external_ref, code, GSTIN, then exact name.

    A reference or code names a customer outright, but only when the GSTIN or name does not point
    to somebody else. With no reference or code, GSTIN then name must lead to exactly one customer:
    several are an error, never an arbitrary pick.
    """
    by_ref = index.by_ref.get(_ref_key(ref)) if ref else None
    by_code = index.by_code.get(code.lower()) if code else None
    if by_ref and by_code and by_ref.id != by_code.id:
        return None, RowProblem(
            column="code",
            message=f"External reference '{ref}' belongs to {by_ref.label()}, but code '{code}' belongs to {by_code.label()}.",
        ), ""

    by_gstin = index.by_gstin.get(gstin, []) if gstin else []
    by_name = index.by_name.get(name_key, []) if name_key else []
    weak = by_gstin or by_name
    weak_ids = {k.id for k in weak}

    strong = by_ref or by_code
    if strong is not None:
        if by_ref is not None:
            consistent = not weak or strong.id in weak_ids
            column, via = "external_ref", "external reference"
        else:
            consistent = strong.id in weak_ids or (name_key is not None and strong.name_key == name_key)
            column, via = "code", "code"
            if consistent and ref and strong.external_ref and _ref_key(strong.external_ref) != _ref_key(ref):
                return None, RowProblem(
                    column="external_ref",
                    message=f"Code '{code}' belongs to {strong.label()}, which has another external reference ('{strong.external_ref}').",
                ), ""
        if not consistent:
            others = ", ".join(k.label() for k in weak)
            clash = f"this row's GSTIN or name matches a different customer ({others})" if others else "this row has a different name"
            return None, RowProblem(
                column=column,
                message=f"The {via} points to {strong.label()}, but {clash}.",
            ), ""
        return strong, None, via

    match, problem, candidates = _pick_weak(by_gstin, by_name)
    if problem == "split":
        gstin_customer, *name_customers = candidates
        return None, RowProblem(
            column="gstin",
            message=(
                f"The GSTIN is {gstin_customer.label()}'s, but the name belongs to {', '.join(k.label() for k in name_customers)}. "
                "Add the customer code or external reference to say which one."
            ),
        ), ""
    if problem:
        via = "GSTIN" if problem == "several_gstin" else "name"
        return None, RowProblem(
            column="gstin" if problem == "several_gstin" else "name",
            message=(
                f"Several customers already have this {via}: {', '.join(k.label() for k in candidates[:5])}. "
                "Add the customer code or external reference to say which one."
            ),
        ), ""
    if match is None:
        return None, None, ""
    return match, None, "GSTIN" if match.id in {k.id for k in by_gstin} else "name"


def _gstin_differs(row_gstin: Optional[str], other_gstin: Optional[str]) -> bool:
    return bool(row_gstin and other_gstin and row_gstin != other_gstin)


@dataclass
class _FileCustomer:
    """The first row of a customer in this file; later rows for the same customer attach to it."""

    row_no: int
    ref: Optional[str]
    code: Optional[str]
    gstin: Optional[str]
    name: str
    name_key: Optional[str]
    action: str
    client_id: Optional[uuid.UUID]


class _FileIndex:
    """Customers seen so far in this file, across every batch, found by the same four keys."""

    def __init__(self) -> None:
        self.by_ref: dict[str, list[_FileCustomer]] = {}
        self.by_code: dict[str, list[_FileCustomer]] = {}
        self.by_gstin: dict[str, list[_FileCustomer]] = {}
        self.by_name: dict[str, list[_FileCustomer]] = {}

    def add(self, customer: _FileCustomer) -> None:
        for table, key in (
            (self.by_ref, _ref_key(customer.ref)),
            (self.by_code, customer.code.lower() if customer.code else None),
            (self.by_gstin, customer.gstin),
            (self.by_name, customer.name_key),
        ):
            if key:
                table.setdefault(key, []).append(customer)

    def find(
        self, ref: Optional[str], code: Optional[str], gstin: Optional[str], name_key: Optional[str]
    ) -> tuple[Optional[_FileCustomer], Optional[RowProblem]]:
        strong = {c.row_no: c for c in (self.by_ref.get(_ref_key(ref), []) if ref else [])}
        strong.update({c.row_no: c for c in (self.by_code.get(code.lower(), []) if code else [])})
        if len(strong) > 1:
            rows = " and ".join(str(n) for n in sorted(strong))
            return None, RowProblem(column="external_ref" if ref else "code", message=f"Rows {rows} are different customers, but this row's external reference and code point to both.")
        if strong:
            (found,) = strong.values()
            return found, None

        by_gstin = list({c.row_no: c for c in (self.by_gstin.get(gstin, []) if gstin else [])}.values())
        by_name = list({c.row_no: c for c in (self.by_name.get(name_key, []) if name_key else [])}.values())
        match, problem, candidates = _pick_weak(by_gstin, by_name)
        if problem:
            rows = " and ".join(str(c.row_no) for c in sorted(candidates, key=lambda c: c.row_no))
            return None, RowProblem(
                column="gstin" if problem != "several_name" else "name",
                message=f"Rows {rows} look like different customers, and this row matches them. Add the customer code or external_ref to say which one.",
            )
        return match, None


def _file_conflict(
    first: _FileCustomer, ref: Optional[str], code: Optional[str], gstin: Optional[str], name_key: Optional[str]
) -> Optional[RowProblem]:
    """A later row that shares a customer's key is the same customer only if it says nothing different."""
    shared_ref = bool(ref and _ref_key(ref) == _ref_key(first.ref))
    shared_code = bool(code and first.code and code.lower() == first.code.lower())
    two = "If they are two customers, give each its own name and its own external_ref and code."
    if name_key is not None and first.name_key is not None and name_key != first.name_key:
        if shared_ref:
            return RowProblem(column="external_ref", message=f"Row {first.row_no} already used external_ref '{ref}' for '{first.name}'.")
        if shared_code:
            return RowProblem(column="code", message=f"Row {first.row_no} already uses code '{code}' for '{first.name}'.")
        return RowProblem(column="name", message=f"Same GSTIN as row {first.row_no} ('{first.name}') but a different name. {two}")
    if _gstin_differs(gstin, first.gstin):
        return RowProblem(
            column="gstin",
            message=(
                f"Same name as row {first.row_no} ('{first.name}') but a different GSTIN ({first.gstin} there, {gstin} here). "
                "If this is a separate customer (for example a branch in another state), give it a distinct name."
            ),
        )
    if ref and not shared_ref:
        there = f"external_ref '{first.ref}'" if first.ref else "no external_ref"
        return RowProblem(column="external_ref", message=f"Same customer as row {first.row_no}, but that row has {there}. {two}")
    if code and not shared_code:
        there = f"code '{first.code}'" if first.code else "no code"
        return RowProblem(column="code", message=f"Same customer as row {first.row_no}, but that row has {there}. {two}")
    return None


async def check_rows(
    session: AsyncSession,
    identity: IdentityClient,
    actor_user_id: uuid.UUID,
    org_id: uuid.UUID,
    import_id: uuid.UUID,
    rows: list[ClientImportRowInput],
) -> tuple[ClientImport, list[ClientImportRow]]:
    """Check one batch (<= 500 rows); reuses ClientMatch for duplicate hints and writes no customers."""
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise ClientImportClosedError(job.status)

    by_row_no = {row.row_no: row for row in rows}
    row_nos = set(by_row_no)
    others = (
        await session.execute(
            select(func.count()).where(ClientImportRow.import_id == job.id, ClientImportRow.row_no.not_in(row_nos))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise ClientImportTooManyRowsError(job.total_rows)

    checked = {row_no: check_values(row.values) for row_no, row in by_row_no.items()}
    owner_emails = {c.data["owner_email"] for c in checked.values() if c.data["owner_email"]}
    owners = await _owners(identity, org_id, owner_emails)
    known = await _load_known(session, org_id)
    prior = (
        await session.execute(
            select(ClientImportRow.row_no, ClientImportRow.external_ref, ClientImportRow.data, ClientImportRow.action, ClientImportRow.client_id)
            .where(ClientImportRow.import_id == job.id, ClientImportRow.row_no.not_in(row_nos))
            .order_by(ClientImportRow.row_no)
        )
    ).all()
    # Rows from other batches that begin a customer; a row only sees the ones above it in the file.
    # A row with an error still starts its customer (later rows wait for it to be fixed), unless the
    # error is that it clashes with an earlier customer: then it is no customer of its own.
    prior_firsts = [r for r in prior if not (r.data or {}).get("continuation") and not (r.data or {}).get("clash")]
    in_file = _FileIndex()
    next_prior = 0

    matcher = await client_matches.ClientMatcher.load(session, org_id)
    segments = list(
        (await session.execute(select(MarketSegment).where(MarketSegment.organization_id == org_id))).scalars().all()
    )
    seg_by_code = {s.code.strip().lower(): s for s in segments}
    seg_by_name = {s.name.strip().lower(): s for s in segments}

    kept: list[ClientImportRow] = []

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        email = data["owner_email"]
        if email:
            owner_id = owners.get(email)
            if owner_id is not None:
                data["owner_user_id"] = str(owner_id)
            else:
                data["owner_user_id"] = str(actor_user_id)
                row.warn("owner_email", f"No active person who may manage customers has email {email}: assigned to importer.")
        else:
            data["owner_user_id"] = str(actor_user_id)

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

        while next_prior < len(prior_firsts) and prior_firsts[next_prior].row_no < row_no:
            earlier = prior_firsts[next_prior]
            next_prior += 1
            earlier_data = earlier.data or {}
            gstin_earlier = earlier_data.get("gstin")
            customer = _FileCustomer(
                row_no=earlier.row_no,
                ref=earlier.external_ref,
                code=earlier_data.get("code"),
                gstin=gstin_earlier.upper() if gstin_earlier else None,
                name=earlier_data.get("name") or "",
                name_key=_name_key(earlier_data.get("name")),
                action=earlier.action,
                client_id=earlier.client_id,
            )
            in_file.add(customer)

        ref = data["external_ref"]
        code = data["code"]
        name_key = _name_key(data["name"])
        first, clash = in_file.find(ref, code, data["gstin"], name_key)
        action = "create"
        client_id: Optional[uuid.UUID] = None

        data["clash"] = False
        if clash is not None:
            row.errors.append(clash)
            data["continuation"] = False
            data["clash"] = True
        elif first is not None:
            data["continuation"] = True
            data["group"] = first.row_no
            client_id = first.client_id
            problem = _file_conflict(first, ref, code, data["gstin"], name_key)
            if problem is not None:
                row.errors.append(problem)  # the error says it all: no "added once" next to it
            elif data["has_contact"] and first.action in ("create", "update"):
                action = "update"
                row.warn(None, f"Additional contact row for customer on row {first.row_no} ('{first.name}').")
            else:
                action = "skip"
                if first.action == "error":
                    row.warn(None, f"Left out: this is the customer on row {first.row_no}, which has an error. Fix row {first.row_no} first, then check the file again.")
                elif first.action == "skip" and data["has_contact"]:
                    row.warn(None, f"Left out: customer on row {first.row_no} is already there and 'update existing' is not ticked.")
                else:
                    row.warn(None, f"Same customer as row {first.row_no} ('{first.name}'): added once.")
        else:
            data["continuation"] = False
            match, problem, via = _find_existing(known, ref, code, data["gstin"], name_key)
            if problem is not None:
                row.errors.append(problem)
                data["clash"] = True
            elif match is not None:
                client_id = match.id
                action = "update" if job.update_existing else "skip"
                verb = "it will be updated (details and contacts)" if job.update_existing else "skipped"
                message = f"Already there as {match.label()}: {verb}. Matched on {via}."
                if via == "name" and _gstin_differs(data["gstin"], match.gstin):
                    message += (
                        f" Its GSTIN is {match.gstin}, this row's is {data['gstin']}. "
                        "If this is a separate customer (for example a branch in another state), give it a distinct name to add it."
                    )
                row.warn(None, message)
            elif not row.errors:
                matches = matcher.match(
                    gstin=data["gstin"],
                    pan=data["pan"],
                    email=data["contact_email"],
                    name=data["name"],
                )
                if matches:
                    top = matches[0]
                    row.warn(None, f"Possible duplicate of {top.code} ({top.name}) by {', '.join(top.reasons)}.")
                if not data["billing_address"]:
                    row.warn("billing_address", "No billing address: one will be needed before issuing invoices.")

        final_action = "error" if row.errors else action
        if not data["continuation"]:
            data["group"] = row_no
        if not data["continuation"] and not data["clash"]:
            customer = _FileCustomer(
                row_no=row_no,
                ref=ref,
                code=code,
                gstin=data["gstin"],
                name=data["name"] or "",
                name_key=name_key,
                action=final_action,
                client_id=client_id,
            )
            in_file.add(customer)

        kept.append(
            ClientImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ref,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action=final_action,
                client_id=client_id if final_action in ("update", "skip") else None,
            )
        )

    await session.execute(
        delete(ClientImportRow).where(ClientImportRow.import_id == job.id, ClientImportRow.row_no.in_(row_nos))
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


# --- Importing -----------------------------------------------------------------------------


async def run(session: AsyncSession, actor: Actor, import_id: uuid.UUID, skip_errors: bool) -> ClientImport:
    """Import every checked customer and contact in one transaction; nothing writes on failure."""
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise ClientImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise ClientImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise ClientImportHasErrorsError(summary.error_rows)

    try:
        async with session.begin_nested():
            created, updated, skipped = await _write_rows(session, actor, job)
    except (SQLAlchemyError, ValueError) as exc:
        job.status = "failed"
        job.failure = f"Import failed cleanly and nothing was imported ({type(exc).__name__})."
        job.finished_at = now_utc()
        job.version += 1
        return job

    job.status = "imported"
    job.created = created
    job.updated = updated
    job.skipped = skipped
    job.finished_at = now_utc()
    job.version += 1
    return job


def _code_sequence(code: str) -> int:
    match = re.search(r"(\d+)$", code)
    return int(match.group(1)) if match else 0


async def _add_contact_if_new(
    session: AsyncSession,
    client_id: uuid.UUID,
    data: dict,
    contacts_cache: Optional[dict[uuid.UUID, list[ClientContact]]] = None,
) -> bool:
    if not data.get("has_contact"):
        return False
    if contacts_cache is not None:
        existing = contacts_cache.setdefault(client_id, [])
    else:
        existing = list((await session.execute(select(ClientContact).where(ClientContact.client_id == client_id))).scalars())
    email = data.get("contact_email")
    name = (data.get("contact_name") or "").strip()
    already = any(
        (c.email or "").strip().lower() == email.lower() if email else c.name.strip().lower() == name.lower()
        for c in existing
    )
    if already:
        return False
    has_primary = any(c.is_primary for c in existing)
    make_primary = bool(data.get("is_primary")) or not has_primary
    if data.get("is_primary") and has_primary:
        for current in existing:
            current.is_primary = False
    contact = ClientContact(
        client_id=client_id,
        name=name or email or "Contact",
        designation=data.get("contact_designation"),
        email=email,
        phone=data.get("contact_phone"),
        is_primary=make_primary,
    )
    session.add(contact)
    if contacts_cache is not None:
        existing.append(contact)
    return True


def _created_at(data: dict) -> Optional[datetime]:
    created_on = data.get("created_on")
    return datetime.combine(date.fromisoformat(created_on), time.min) if created_on else None


def _imported_details(row: ClientImportRow, job: ClientImport) -> dict:
    return {"file": job.file_name, "row": row.row_no, **(row.data.get("imported") or {})}


async def _write_rows(session: AsyncSession, actor: Actor, job: ClientImport) -> tuple[int, int, int]:
    rows = list(
        (
            await session.execute(
                select(ClientImportRow).where(ClientImportRow.import_id == job.id).order_by(ClientImportRow.row_no)
            )
        ).scalars()
    )
    existing_clients = list(
        (await session.execute(select(Client).where(Client.organization_id == actor.organization_id))).scalars()
    )
    by_id: dict[uuid.UUID, Client] = {c.id: c for c in existing_clients}
    by_ref: dict[str, Client] = {_ref_key(c.external_ref): c for c in existing_clients if c.external_ref}
    used_codes: set[str] = {c.code.lower() for c in existing_clients}
    # Codes the file itself names for customers it adds: generated codes must never take one of these.
    reserved_codes: set[str] = {
        (r.data or {})["code"].lower()
        for r in rows
        if r.action == "create" and not (r.data or {}).get("continuation") and (r.data or {}).get("code")
    }
    known_now = _build_known([(c.id, c.code, c.name, c.external_ref, c.gstin) for c in existing_clients])
    by_code: dict[str, Client] = {c.code.lower(): c for c in existing_clients}
    contacts_cache: dict[uuid.UUID, list[ClientContact]] = {c.id: [] for c in existing_clients}
    if existing_clients:
        for contact in (
            await session.execute(
                select(ClientContact).join(Client, Client.id == ClientContact.client_id).where(Client.organization_id == actor.organization_id)
            )
        ).scalars():
            contacts_cache.setdefault(contact.client_id, []).append(contact)
    next_seq = max([len(existing_clients), *(_code_sequence(c.code) for c in existing_clients if c.code.startswith("CL-"))]) + 1

    # The customer each customer's first row ended as, so later rows for it add contacts to the same one.
    customer_of_row: dict[int, Client] = {}
    created = updated = skipped = 0
    for row in rows:
        data = row.data or {}
        if row.action in ("skip", "error"):
            row.outcome = "skipped"
            skipped += 1
            continue

        if data.get("continuation"):
            if "group" in data:
                parent = customer_of_row.get(data["group"])
            else:  # checked before rows were grouped
                parent = (row.external_ref and by_ref.get(_ref_key(row.external_ref))) or (
                    data.get("code") and by_code.get(data["code"].lower())
                )
            if parent is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            await _add_contact_if_new(session, parent.id, data, contacts_cache)
            row.client_id = parent.id
            row.outcome = "updated"
            updated += 1
            continue

        if row.action == "update":
            # The customer found at check time. If it was deleted since, leave the row out.
            existing = by_id.get(row.client_id) if row.client_id else None
            if existing is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            existing.name = data["name"]
            if data.get("legal_name") is not None:
                existing.legal_name = data["legal_name"]
            if data.get("gstin") is not None:
                existing.gstin = data["gstin"]
            if data.get("pan") is not None:
                existing.pan = data["pan"]
            if data.get("billing_address") is not None:
                existing.billing_address = data["billing_address"]
                existing.country = data["country"]
                existing.state_code = data["state_code"]
            if data.get("source"):
                existing.source = data["source"]
            if data.get("market_segment_id"):
                existing.market_segment_id = uuid.UUID(data["market_segment_id"])
            created_at = _created_at(data)
            if created_at is not None:
                existing.created_at = created_at
            existing.attributes = merge_attributes(existing.attributes, {"imported": _imported_details(row, job)})
            existing.version += 1
            await _add_contact_if_new(session, existing.id, data, contacts_cache)
            session.add(
                Activity(
                    organization_id=actor.organization_id,
                    subject_type="client",
                    subject_id=existing.id,
                    activity_type="imported",
                    owner_user_id=existing.owner_user_id,
                    occurred_at=now_utc(),
                    summary=f"Updated from {job.file_name} (row {row.row_no}, old ref {row.external_ref}).",
                )
            )
            row.client_id = existing.id
            row.outcome = "updated"
            customer_of_row[row.row_no] = existing
            updated += 1
            continue

        # action == "create": the customer may have been added since the check (by hand, or by another
        # file checked at the same time). If it is there now, leave the row out; if it now clashes, fail cleanly.
        match, problem, via = _find_existing(
            known_now, row.external_ref, data.get("code"), data.get("gstin"), _name_key(data.get("name"))
        )
        if problem is not None:
            raise ValueError(f"row {row.row_no} clashes with a customer added after the check")
        if match is not None:
            row.warnings = [
                *(row.warnings or []),
                RowProblem(
                    column=None, message=f"Already there as {match.label()} (matched on {via}) since the check: left out."
                ).model_dump(),
            ]
            row.client_id = match.id
            row.outcome = "skipped"
            skipped += 1
            continue
        code = data.get("code")
        if not code:
            while True:
                candidate = f"CL-{next_seq:04d}"
                next_seq += 1
                if candidate.lower() not in used_codes and candidate.lower() not in reserved_codes:
                    code = candidate
                    break
        used_codes.add(code.lower())
        owner_uid = uuid.UUID(data["owner_user_id"]) if data.get("owner_user_id") else actor.user_id

        client = Client(
            id=uuid.uuid4(),
            organization_id=actor.organization_id,
            code=code,
            external_ref=row.external_ref,
            name=data["name"],
            legal_name=data.get("legal_name"),
            client_type=data.get("client_type") or "company",
            pan=data.get("pan"),
            gstin=data.get("gstin"),
            status=data.get("status") or "active",
            billing_address=data.get("billing_address"),
            country=data.get("country") or HOME_COUNTRY,
            state_code=data.get("state_code"),
            owner_user_id=owner_uid,
            market_segment_id=uuid.UUID(data["market_segment_id"]) if data.get("market_segment_id") else None,
            source=data.get("source") or "import",
            attributes={"imported": _imported_details(row, job)},
            created_at=_created_at(data) or now_utc(),
            version=1,
        )
        session.add(client)
        if row.external_ref:
            by_ref[_ref_key(row.external_ref)] = client
        by_code[code.lower()] = client
        await _add_contact_if_new(session, client.id, data, contacts_cache)
        session.add(
            Activity(
                organization_id=actor.organization_id,
                subject_type="client",
                subject_id=client.id,
                activity_type="imported",
                owner_user_id=owner_uid,
                occurred_at=now_utc(),
                summary=f"Imported from {job.file_name} (row {row.row_no}{', old ref ' + row.external_ref if row.external_ref else ''}).",
            )
        )
        by_id[client.id] = client
        customer_of_row[row.row_no] = client
        row.client_id = client.id
        row.outcome = "created"
        created += 1

    await session.flush()
    return created, updated, skipped
