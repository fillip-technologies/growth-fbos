"""
Organization units CSV import: check every row first, then import them together in one transaction.

Follows the check-first import flow (I2: departments CSV `code, name, parent_code, head_email`,
with optional `unit_type` supporting branch / department / team):
  1. `GET  /org-unit-imports/format`      — columns, rules, template CSV.
  2. `POST /org-unit-imports`             — start a check job.
  3. `POST /org-unit-imports/{id}/rows`   — check a batch (up to 500 rows); writes nothing to `org_units`.
  4. `POST /org-unit-imports/{id}/run`    — write every checked row in one transaction.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Optional
import uuid

from fastapi import status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import IdentityServiceError
from models.audit import SecurityAuditLog
from models.org_unit import OrgUnit
from models.org_unit_import import OrgUnitImport, OrgUnitImportRow
from models.organization import Organization
from models.user import User
from schemas.org_unit import HeadUserRef
from schemas.org_unit_import import (
    ColumnFormat,
    OrgUnitImportCreate,
    OrgUnitImportFormat,
    OrgUnitImportResponse,
    OrgUnitImportRowInput,
    OrgUnitImportRowResponse,
    OrgUnitImportRowsPage,
    RowProblem,
)
from services.access_control import Actor
from services.org_unit_service import ALLOWED_PARENTS, ROOT_UNIT_TYPES

MAX_FILE_ROWS = 10_000
MAX_BATCH_ROWS = 500
_CODE = re.compile(r"^[A-Za-z0-9\-]+$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UNIT_TYPES = ("branch", "department", "team")
_CODE_LENGTH = 100
_NAME_LENGTH = 255


class OrgUnitImportNotFoundError(IdentityServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ORG_UNIT_IMPORT_NOT_FOUND",
            message=f"Organization unit import '{import_id}' not found",
        )


class OrgUnitImportClosedError(IdentityServiceError):
    def __init__(self, import_status: str) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ORG_UNIT_IMPORT_CLOSED",
            message=f"This import is already {import_status}. Start a new import to bring the file in again.",
            meta={"status": import_status},
        )


class OrgUnitImportTooManyRowsError(IdentityServiceError):
    def __init__(self, total_rows: int) -> None:
        super().__init__(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="ORG_UNIT_IMPORT_TOO_MANY_ROWS",
            message=f"This import was started for {total_rows} rows, and more were sent. Start a new import for the whole file.",
            meta={"total_rows": total_rows},
        )


class OrgUnitImportNotCheckedError(IdentityServiceError):
    def __init__(self, checked: int, total: int) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ORG_UNIT_IMPORT_NOT_CHECKED",
            message=f"Only {checked} of {total} rows are checked. Check the whole file before importing it.",
            meta={"checked": checked, "total": total},
        )


class OrgUnitImportHasErrorsError(IdentityServiceError):
    def __init__(self, error_rows: int) -> None:
        super().__init__(
            status_code=status.HTTP_409_CONFLICT,
            code="ORG_UNIT_IMPORT_HAS_ERRORS",
            message=f"{error_rows} row(s) have errors. Fix them in the file and check it again, or import with those rows skipped.",
            meta={"error_rows": error_rows},
        )


class OrgUnitImportFailedError(IdentityServiceError):
    def __init__(self, import_id: uuid.UUID) -> None:
        super().__init__(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="ORG_UNIT_IMPORT_FAILED",
            message="The import failed and nothing was imported. Try again; if it fails again, tell your administrator.",
            meta={"import_id": str(import_id)},
        )


COLUMNS: list[ColumnFormat] = [
    ColumnFormat(
        key="code", label="Code", required="yes", example="SALES",
        description="Unique unit code (letters, digits, hyphen). Matched case-insensitively.",
    ),
    ColumnFormat(
        key="name", label="Name", required="yes", example="Sales Department",
        description="Display name of the branch, department, or team.",
    ),
    ColumnFormat(
        key="parent_code", label="Parent code", required="no", example="HO",
        description="Code of the parent branch or department. Leave blank for a branch.",
    ),
    ColumnFormat(
        key="head_email", label="Head email", required="no", example="ananya@company.in",
        description="Work email of an active user to set as unit head, if already present.",
    ),
    ColumnFormat(
        key="unit_type", label="Unit type", required="no", allowed=["branch", "department", "team"], example="department",
        description="Optional. Defaults to branch when parent_code is blank, or department otherwise.",
    ),
]

TEMPLATE_ROWS = [
    "code,name,parent_code,head_email,unit_type",
    "HO,Head Office,,ceo@company.in,branch",
    "SALES,Sales Department,HO,saleshead@company.in,department",
    "ENT-SALES,Enterprise Sales,SALES,,team",
]

FORMAT = OrgUnitImportFormat(
    columns=COLUMNS,
    date_formats=[],
    max_rows=MAX_FILE_ROWS,
    max_batch_rows=MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8 (Excel: Save as CSV UTF-8), with column names in the first row.",
        "Column names are matched without regard to case, spaces, - or _; their order does not matter.",
        "One branch, department, or team per row; blank rows are left out. At most 10,000 rows per file.",
        "Each unit needs a code (letters, digits, - only) and a name.",
        "A branch has no parent_code; departments sit under a branch or department; teams sit under a department.",
        "Put parent units before (or in the same batch as) their children.",
        "The whole file is checked first; nothing is imported until every row is checked.",
    ],
    template_csv="\n".join(TEMPLATE_ROWS) + "\n",
)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def check_values(values: dict[str, Optional[str]]) -> CheckedRow:
    """Syntax and field-level checks for one org unit CSV row (no DB lookups)."""
    row = CheckedRow()
    cells = _cells(values)
    data = row.data

    code = cells.get("code")
    if not code:
        row.error("code", "A code is needed.")
    elif len(code) > _CODE_LENGTH:
        row.error("code", f"Code must be at most {_CODE_LENGTH} characters.")
        code = None
    elif not _CODE.match(code):
        row.error("code", f"'{code}' is not a valid code: use letters, digits, and hyphens (-) only.")
        code = None
    data["code"] = code
    data["code_key"] = code.lower() if code else None

    name = cells.get("name")
    if not name:
        row.error("name", "A name is needed.")
    elif len(name) > _NAME_LENGTH:
        row.warn("name", f"Longer than {_NAME_LENGTH} characters; the rest is cut off.")
        name = name[:_NAME_LENGTH]
    data["name"] = name

    parent_code = cells.get("parent_code")
    data["parent_code"] = parent_code
    data["parent_code_key"] = parent_code.lower() if parent_code else None

    raw_type = cells.get("unit_type", "").lower()
    if raw_type:
        if raw_type not in _UNIT_TYPES:
            row.error("unit_type", f"'{cells['unit_type']}' is not a unit_type: use branch, department, or team.")
            unit_type = None
        else:
            unit_type = raw_type
    else:
        unit_type = "branch" if parent_code is None else "department"
    data["unit_type"] = unit_type

    head_email = cells.get("head_email")
    if head_email is not None and not _EMAIL.match(head_email):
        row.error("head_email", f"'{head_email}' is not an email address.")
        head_email = None
    data["head_email"] = head_email.lower() if head_email else None
    data["head_user_id"] = None

    if unit_type in ROOT_UNIT_TYPES and parent_code is not None:
        row.error("parent_code", "A branch sits directly under the organization and cannot have a parent_code.")
    elif unit_type in ("department", "team") and parent_code is None:
        row.error("parent_code", f"A {unit_type} requires a parent_code.")
    elif data["code_key"] and data["parent_code_key"] and data["code_key"] == data["parent_code_key"]:
        row.error("parent_code", "A unit cannot be its own parent.")

    return row


# --- Job lifecycle & reading ---------------------------------------------------------------


async def _import_in_org(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, lock: bool = False
) -> OrgUnitImport:
    query = select(OrgUnitImport).where(OrgUnitImport.id == import_id, OrgUnitImport.organization_id == org_id)
    job = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if job is None:
        raise OrgUnitImportNotFoundError(import_id)
    return job


async def to_response(
    session: AsyncSession, job: OrgUnitImport, started_by_name: Optional[str] = None
) -> OrgUnitImportResponse:
    counts = dict(
        (
            await session.execute(
                select(OrgUnitImportRow.action, func.count())
                .where(OrgUnitImportRow.import_id == job.id)
                .group_by(OrgUnitImportRow.action)
            )
        ).all()
    )
    return OrgUnitImportResponse(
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
        started_by=HeadUserRef(id=job.started_by, name=started_by_name or "Someone"),
        started_at=job.started_at,
        finished_at=job.finished_at,
        version=job.version,
    )


def row_response(row: OrgUnitImportRow) -> OrgUnitImportRowResponse:
    data = row.data or {}
    return OrgUnitImportRowResponse(
        row_no=row.row_no,
        code=data.get("code"),
        name=data.get("name"),
        unit_type=data.get("unit_type"),
        parent_code=data.get("parent_code"),
        action=row.action,
        errors=[RowProblem(**p) for p in row.errors or []],
        warnings=[RowProblem(**p) for p in row.warnings or []],
        outcome=row.outcome,
        org_unit_id=row.org_unit_id,
    )


async def start(session: AsyncSession, actor: Actor, data: OrgUnitImportCreate) -> OrgUnitImport:
    job = OrgUnitImport(
        organization_id=actor.organization_id,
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


async def get(session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID) -> OrgUnitImport:
    return await _import_in_org(session, org_id, import_id)


async def list_imports(session: AsyncSession, org_id: uuid.UUID, limit: int) -> list[OrgUnitImport]:
    query = (
        select(OrgUnitImport)
        .where(OrgUnitImport.organization_id == org_id)
        .order_by(OrgUnitImport.started_at.desc())
        .limit(limit)
    )
    return list((await session.execute(query)).scalars())


async def list_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, problems_only: bool, after_row: int, limit: int
) -> OrgUnitImportRowsPage:
    await _import_in_org(session, org_id, import_id)
    query = (
        select(OrgUnitImportRow)
        .where(OrgUnitImportRow.import_id == import_id, OrgUnitImportRow.row_no > after_row)
        .order_by(OrgUnitImportRow.row_no)
    )
    page: list[OrgUnitImportRow] = []
    for row in (await session.execute(query)).scalars():
        if problems_only and not (row.errors or row.warnings):
            continue
        page.append(row)
        if len(page) > limit:
            break
    has_more = len(page) > limit
    page = page[:limit]
    return OrgUnitImportRowsPage(data=[row_response(r) for r in page], next_after_row=page[-1].row_no if has_more else None)


# --- Checking ------------------------------------------------------------------------------


async def _existing_units_by_code(session: AsyncSession, org_id: uuid.UUID) -> dict[str, OrgUnit]:
    rows = await session.execute(select(OrgUnit).where(OrgUnit.organization_id == org_id))
    return {unit.code.lower(): unit for unit in rows.scalars()}


async def _active_users_by_email(session: AsyncSession, org_id: uuid.UUID, emails: set[str]) -> dict[str, uuid.UUID]:
    if not emails:
        return {}
    rows = await session.execute(
        select(User.id, User.email).where(
            User.organization_id == org_id,
            User.status == "active",
            func.lower(User.email).in_(emails),
        )
    )
    return {email.lower(): uid for uid, email in rows.all()}


async def _prior_checked_rows(
    session: AsyncSession, import_id: uuid.UUID, excluding_rows: set[int]
) -> dict[str, tuple[int, Optional[str], bool]]:
    """Earlier/other checked rows in the file: code_key -> (row_no, unit_type, has_errors)."""
    rows = await session.execute(
        select(OrgUnitImportRow)
        .where(OrgUnitImportRow.import_id == import_id, OrgUnitImportRow.row_no.not_in(excluding_rows))
        .order_by(OrgUnitImportRow.row_no)
    )
    found: dict[str, tuple[int, Optional[str], bool]] = {}
    for row in rows.scalars():
        if row.external_ref:
            found.setdefault(
                row.external_ref,
                (row.row_no, (row.data or {}).get("unit_type"), bool(row.errors)),
            )
    return found


def _has_file_cycle(start_key: str, batch_parents: dict[str, Optional[str]]) -> bool:
    seen = {start_key}
    cur = batch_parents.get(start_key)
    while cur:
        if cur in seen:
            return True
        seen.add(cur)
        cur = batch_parents.get(cur)
    return False


async def check_rows(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, rows: list[OrgUnitImportRowInput]
) -> tuple[OrgUnitImport, list[OrgUnitImportRow]]:
    """Validate a batch of CSV rows against existing org units, earlier file rows, and active users."""
    job = await _import_in_org(session, org_id, import_id, lock=True)
    if job.status != "checking":
        raise OrgUnitImportClosedError(job.status)

    by_row_no = {row.row_no: row for row in rows}
    row_nos = set(by_row_no)
    others = (
        await session.execute(
            select(func.count()).where(OrgUnitImportRow.import_id == job.id, OrgUnitImportRow.row_no.not_in(row_nos))
        )
    ).scalar_one()
    if others + len(by_row_no) > job.total_rows:
        raise OrgUnitImportTooManyRowsError(job.total_rows)

    checked = {row_no: check_values(row.values) for row_no, row in by_row_no.items()}
    emails = {c.data["head_email"] for c in checked.values() if c.data["head_email"]}
    users_by_email = await _active_users_by_email(session, org_id, emails)
    existing_by_code = await _existing_units_by_code(session, org_id)
    existing_by_id = {u.id: u for u in existing_by_code.values()}
    prior_rows = await _prior_checked_rows(session, job.id, row_nos)

    # First occurrence index for intra-batch duplicate codes and parent resolution within this batch.
    batch_units: dict[str, tuple[int, Optional[str], bool]] = {}
    batch_parents: dict[str, Optional[str]] = {}
    for row_no in sorted(checked):
        c = checked[row_no]
        ckey = c.data["code_key"]
        if ckey and ckey not in batch_units:
            batch_units[ckey] = (row_no, c.data["unit_type"], bool(c.errors))
            batch_parents[ckey] = c.data["parent_code_key"]

    first_row_of_code: dict[str, int] = {}
    kept: list[OrgUnitImportRow] = []
    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        email = data["head_email"]
        if email:
            uid = users_by_email.get(email)
            if uid is not None:
                data["head_user_id"] = str(uid)
            else:
                row.warn("head_email", f"No active user has the email {email}: left without a head.")

        ckey = data["code_key"]
        action = "create"
        if ckey:
            other_row = (prior_rows.get(ckey) or (None,))[0] or first_row_of_code.get(ckey)
            if other_row is not None:
                row.error("code", f"Row {other_row} has the same code '{data['code']}'; each unit needs its own.")
            first_row_of_code.setdefault(ckey, row_no)

            existing = existing_by_code.get(ckey)
            if existing is not None:
                action = "update" if job.update_existing else "skip"
                verb = "updated (name and head)" if job.update_existing else "skipped"
                row.warn("code", f"Already exists as {existing.code} ({existing.name}): it will be {verb}.")
                if job.update_existing:
                    if data["unit_type"] and existing.unit_type and data["unit_type"] != existing.unit_type:
                        row.error(
                            "unit_type",
                            f"Existing unit {existing.code} is a {existing.unit_type}, not a {data['unit_type']}.",
                        )
                    existing_parent = existing_by_id.get(existing.parent_id) if existing.parent_id else None
                    existing_pcode = existing_parent.code.lower() if existing_parent else None
                    if data["parent_code_key"] != existing_pcode:
                        row.warn("parent_code", "Parent is not changed when updating an existing unit.")
            else:
                _check_parent(row, data, existing_by_code, prior_rows, batch_units, batch_parents)

        kept.append(
            OrgUnitImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=ckey,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else action,
            )
        )

    await session.execute(
        delete(OrgUnitImportRow).where(OrgUnitImportRow.import_id == job.id, OrgUnitImportRow.row_no.in_(row_nos))
    )
    session.add_all(kept)
    job.version += 1
    await session.flush()
    return job, kept


def _check_parent(
    row: CheckedRow,
    data: dict,
    existing_by_code: dict[str, OrgUnit],
    prior_rows: dict[str, tuple[int, Optional[str], bool]],
    batch_units: dict[str, tuple[int, Optional[str], bool]],
    batch_parents: dict[str, Optional[str]],
) -> None:
    unit_type = data["unit_type"]
    pkey = data["parent_code_key"]
    ckey = data["code_key"]
    if not unit_type or unit_type in ROOT_UNIT_TYPES or not pkey:
        return
    if ckey and _has_file_cycle(ckey, batch_parents):
        row.error("parent_code", f"Hierarchy cycle detected involving '{data['code']}'.")
        return

    parent_type: Optional[str] = None
    if pkey in existing_by_code:
        parent_type = existing_by_code[pkey].unit_type
    else:
        in_file = prior_rows.get(pkey) or batch_units.get(pkey)
        if in_file is None:
            row.error(
                "parent_code",
                f"Parent unit '{data['parent_code']}' was not found; put branches/parent departments before children.",
            )
            return
        prow_no, ptype, phad_err = in_file
        if phad_err:
            row.error("parent_code", f"Parent '{data['parent_code']}' on row {prow_no} has errors.")
            return
        parent_type = ptype

    allowed = ALLOWED_PARENTS.get(unit_type, [])
    if parent_type and parent_type not in allowed:
        row.error(
            "parent_code",
            f"A {unit_type} cannot be placed under a {parent_type}. Allowed parent types: {', '.join(allowed)}.",
        )


# --- Importing -----------------------------------------------------------------------------


async def run(session: AsyncSession, actor: Actor, import_id: uuid.UUID, skip_errors: bool) -> OrgUnitImport:
    """Import every checked org unit row in one transaction; nothing commits if any write fails."""
    job = await _import_in_org(session, actor.organization_id, import_id, lock=True)
    if job.status != "checking":
        raise OrgUnitImportClosedError(job.status)
    summary = await to_response(session, job)
    if summary.checked_rows < job.total_rows:
        raise OrgUnitImportNotCheckedError(summary.checked_rows, job.total_rows)
    if summary.error_rows and not skip_errors:
        raise OrgUnitImportHasErrorsError(summary.error_rows)

    try:
        async with session.begin_nested():
            created, updated, skipped = await _write_rows(session, actor, job)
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


async def _write_rows(session: AsyncSession, actor: Actor, job: OrgUnitImport) -> tuple[int, int, int]:
    org = await session.get(Organization, actor.organization_id)
    org_calendar_id = org.calendar_id if org else None
    existing_by_code = await _existing_units_by_code(session, actor.organization_id)

    rows = list(
        (
            await session.execute(
                select(OrgUnitImportRow).where(OrgUnitImportRow.import_id == job.id).order_by(OrgUnitImportRow.row_no)
            )
        ).scalars()
    )

    created = updated = skipped = 0
    pending_creates: list[OrgUnitImportRow] = []

    for row in rows:
        if row.action in ("skip", "error"):
            row.outcome = "skipped"
            skipped += 1
        elif row.action == "update":
            existing = existing_by_code.get(row.data["code_key"])
            if existing is None:
                row.outcome = "skipped"
                skipped += 1
                continue
            existing.name = row.data["name"]
            if row.data.get("head_user_id"):
                existing.head_user_id = uuid.UUID(row.data["head_user_id"])
            existing.version += 1
            row.org_unit_id = existing.id
            row.outcome = "updated"
            updated += 1
            session.add(
                SecurityAuditLog(
                    organization_id=actor.organization_id,
                    user_id=actor.user_id,
                    category="org_unit",
                    event_type="identity.org_unit.imported",
                    action="updated",
                    status="success",
                    details={"import_id": str(job.id), "file": job.file_name, "row": row.row_no, "unit_id": str(existing.id), "code": existing.code},
                )
            )
        elif row.action == "create":
            pending_creates.append(row)

    # Topological passes guarantee every parent unit gets its id, path, and calendar before its children.
    remaining = pending_creates
    while remaining:
        next_remaining: list[OrgUnitImportRow] = []
        progressed = False
        for row in remaining:
            data = row.data
            pkey = data.get("parent_code_key")
            parent: Optional[OrgUnit] = None
            if pkey:
                parent = existing_by_code.get(pkey)
                if parent is None:
                    next_remaining.append(row)
                    continue
            unit_id = uuid.uuid4()
            path = f"{parent.path}{unit_id}/" if parent is not None else f"/{unit_id}/"
            calendar_id = parent.calendar_id if parent is not None else org_calendar_id
            head_uid = uuid.UUID(data["head_user_id"]) if data.get("head_user_id") else None
            unit = OrgUnit(
                id=unit_id,
                organization_id=actor.organization_id,
                code=data["code"],
                name=data["name"],
                unit_type=data["unit_type"],
                parent_id=parent.id if parent is not None else None,
                path=path,
                head_user_id=head_uid,
                calendar_id=calendar_id,
                status="active",
                version=1,
            )
            session.add(unit)
            existing_by_code[data["code_key"]] = unit
            row.org_unit_id = unit_id
            row.outcome = "created"
            created += 1
            progressed = True
            session.add(
                SecurityAuditLog(
                    organization_id=actor.organization_id,
                    user_id=actor.user_id,
                    category="org_unit",
                    event_type="identity.org_unit.imported",
                    action="created",
                    status="success",
                    details={"import_id": str(job.id), "file": job.file_name, "row": row.row_no, "unit_id": str(unit_id), "code": unit.code},
                )
            )
        if not progressed:
            # Occurs only if skip_errors=True left out a parent whose child wasn't itself flagged.
            for row in next_remaining:
                row.outcome = "skipped"
                skipped += 1
            break
        remaining = next_remaining

    await session.flush()
    return created, updated, skipped
