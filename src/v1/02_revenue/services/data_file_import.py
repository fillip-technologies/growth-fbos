"""
The record of one uploaded file that holds several kinds of data (customers, projects, payments, team cost, other
costs). The website splits the file by kind and gives each kind to the import of the service that owns it; this record
only keeps which import is which part, so an import can be picked up after the browser was closed.

What state the file is in is never taken from the browser: each time the record is read, the owning services are asked
about the imports it names (Revenue for customers, Delivery for projects and team, Money for payments and costs; counts
and state only). The one thing the browser tells us is "I am running the parts now", and it counts only for
IMPORTING_WINDOW; after that the facts decide.

Nobody learns about a part they may not use: parts are listed, and the status worked out, from the kinds the caller's
permissions allow only. Rows and amounts are never stored here.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientImportNotFoundError,
    DataFileImportNotFoundError,
    DataFilePartAlreadyAttachedError,
    DataFilePartMismatchError,
    DataFilePartNotFoundError,
    PermissionDeniedError,
)
from models.data_file_import import DataFileImport, DataFileImportPart
from permissions import CLIENT_IMPORT, DELIVERY_WORK_UNIT_IMPORT, FINANCE_EXPENSE_IMPORT, FINANCE_PAYMENT_IMPORT
from schemas.data_file_import import (
    DataFileImportCreate,
    DataFileImportResponse,
    DataFilePartAttach,
    DataFilePartResponse,
)
from schemas.opportunity import UserRef
from services import client_import, finance_client
from services.delivery_client import DeliveryClient
from services.identity_client import Actor
from services.import_status import ImportFacts
from services.lead_service import now_utc

IMPORTING_WINDOW = timedelta(minutes=15)
# The order the website runs the parts in.
KIND_ORDER = ("customers", "projects", "payments", "team", "costs")
PERMISSION_OF = {
    "customers": CLIENT_IMPORT,
    "projects": DELIVERY_WORK_UNIT_IMPORT,
    "team": DELIVERY_WORK_UNIT_IMPORT,
    "payments": FINANCE_PAYMENT_IMPORT,
    "costs": FINANCE_EXPENSE_IMPORT,
}
ANY_IMPORT_PERMISSION = tuple(dict.fromkeys(PERMISSION_OF.values()))
# The kind an owning service has to report for the import (Delivery has two).
DELIVERY_KINDS = {"projects": "projects", "team": "team"}


@dataclass(frozen=True)
class PartView:
    """A part as the owning service reports it right now."""

    kind: str
    row_count: int
    import_id: uuid.UUID
    status: str  # checking | imported | failed | missing
    total_rows: int
    checked_rows: int
    error_rows: int
    created: int
    updated: int
    skipped: int
    failure: Optional[str]


def derive_status(parts: list[PartView], importing_since: Optional[datetime], now: datetime) -> str:
    """
    From facts: no parts or a part not fully checked yet is `checking`; every part checked is `ready`; every part
    imported is `imported`; some imported and some not is `partly imported` (the way to carry on after the browser
    closed); none imported and one failed is `failed`. `importing` is the browser's word, trusted for IMPORTING_WINDOW
    only and never over a failure.
    """
    if not parts:
        return "checking"
    statuses = [p.status for p in parts]
    if all(s == "imported" for s in statuses):
        return "imported"
    failed = any(s in ("failed", "missing") for s in statuses)
    running = importing_since is not None and now - importing_since < IMPORTING_WINDOW and not failed
    if any(s == "imported" for s in statuses):
        return "importing" if running else "partly imported"
    if failed:
        return "failed"
    if all(p.checked_rows >= p.total_rows for p in parts):
        return "importing" if running else "ready"
    return "checking"


def can_use(actor: Actor, kind: str) -> bool:
    return actor.has(PERMISSION_OF[kind])


async def _file_in_org(session: AsyncSession, org_id: uuid.UUID, file_id: uuid.UUID, lock: bool = False) -> DataFileImport:
    query = select(DataFileImport).where(DataFileImport.id == file_id, DataFileImport.organization_id == org_id)
    record = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if record is None:
        raise DataFileImportNotFoundError(file_id)
    return record


async def _parts_of(session: AsyncSession, file_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[DataFileImportPart]]:
    by_file: dict[uuid.UUID, list[DataFileImportPart]] = {fid: [] for fid in file_ids}
    if file_ids:
        for part in (
            await session.execute(select(DataFileImportPart).where(DataFileImportPart.file_import_id.in_(file_ids)))
        ).scalars():
            by_file[part.file_import_id].append(part)
    for parts in by_file.values():
        parts.sort(key=lambda p: KIND_ORDER.index(p.kind))
    return by_file


async def create(session: AsyncSession, actor: Actor, data: DataFileImportCreate) -> DataFileImport:
    now = now_utc()
    record = DataFileImport(
        organization_id=actor.organization_id, file_name=data.file_name, total_rows=data.total_rows, status="checking",
        started_by=actor.user_id, started_at=now, updated_at=now, version=1,
    )
    session.add(record)
    await session.flush()
    return record


async def _facts(
    session: AsyncSession, delivery: DeliveryClient, org_id: uuid.UUID, parts: list[DataFileImportPart]
) -> dict[tuple[str, uuid.UUID], ImportFacts]:
    """The owning services' answers for these parts, one call per service."""
    found: dict[tuple[str, uuid.UUID], ImportFacts] = {}
    ids_of = {kind: [p.import_id for p in parts if p.kind == kind] for kind in KIND_ORDER}
    for part in (p for p in parts if p.kind == "customers"):
        try:
            job = await client_import.get(session, org_id, part.import_id)
        except ClientImportNotFoundError:
            continue
        summary = await client_import.to_response(session, job)
        found[("customers", part.import_id)] = ImportFacts(
            id=job.id, kind="customers", status=summary.status, total_rows=summary.total_rows, checked_rows=summary.checked_rows,
            error_rows=summary.error_rows, created=summary.created, updated=summary.updated, skipped=summary.skipped,
            failure=summary.failure,
        )
    delivery_ids = ids_of["projects"] + ids_of["team"]
    if delivery_ids:
        for facts in (await delivery.project_import_statuses(org_id, delivery_ids)).values():
            found[(facts.kind or "projects", facts.id)] = facts
    for kind in ("payments", "costs"):
        if ids_of[kind]:
            for facts in (await finance_client.current().import_statuses(kind, org_id, ids_of[kind])).values():
                found[(kind, facts.id)] = facts
    return found


def _view(part: DataFileImportPart, facts: dict[tuple[str, uuid.UUID], ImportFacts]) -> PartView:
    answer = facts.get((part.kind, part.import_id))
    if answer is None:
        return PartView(part.kind, part.row_count, part.import_id, "missing", part.row_count, 0, 0, 0, 0, 0, None)
    return PartView(
        part.kind, part.row_count, part.import_id, answer.status, answer.total_rows, answer.checked_rows,
        answer.error_rows, answer.created, answer.updated, answer.skipped, answer.failure,
    )


async def attach(
    session: AsyncSession, delivery: DeliveryClient, actor: Actor, file_id: uuid.UUID, data: DataFilePartAttach
) -> DataFileImport:
    """Name the import that holds one kind of rows of the file. Each kind needs its own import permission."""
    if not can_use(actor, data.kind):
        raise PermissionDeniedError(PERMISSION_OF[data.kind])
    record = await _file_in_org(session, actor.organization_id, file_id, lock=True)

    stub = DataFileImportPart(file_import_id=record.id, kind=data.kind, row_count=data.row_count, import_id=data.import_id)
    answer = (await _facts(session, delivery, actor.organization_id, [stub])).get((data.kind, data.import_id))
    if answer is None:
        raise DataFilePartNotFoundError(data.kind, data.import_id)
    if answer.total_rows != data.row_count:
        raise DataFilePartMismatchError(
            f"The {data.kind} import was started for {answer.total_rows} rows, not {data.row_count}."
        )

    existing = (
        await session.execute(
            select(DataFileImportPart).where(DataFileImportPart.file_import_id == record.id, DataFileImportPart.kind == data.kind)
        )
    ).scalars().first()
    if existing is not None and existing.import_id != data.import_id:
        current = (await _facts(session, delivery, actor.organization_id, [existing])).get((data.kind, existing.import_id))
        if current is not None and current.status == "imported":
            raise DataFilePartAlreadyAttachedError(data.kind)
        existing.import_id, existing.row_count, existing.attached_at = data.import_id, data.row_count, now_utc()
    elif existing is None:
        session.add(stub)
    record.updated_at = now_utc()
    record.version += 1
    await session.flush()
    return record


async def set_importing(session: AsyncSession, org_id: uuid.UUID, file_id: uuid.UUID, importing: bool) -> DataFileImport:
    record = await _file_in_org(session, org_id, file_id, lock=True)
    record.importing_since = now_utc() if importing else None
    record.updated_at = now_utc()
    record.version += 1
    await session.flush()
    return record


async def get(session: AsyncSession, org_id: uuid.UUID, file_id: uuid.UUID) -> DataFileImport:
    return await _file_in_org(session, org_id, file_id)


async def list_files(session: AsyncSession, org_id: uuid.UUID, limit: int) -> list[DataFileImport]:
    query = (
        select(DataFileImport).where(DataFileImport.organization_id == org_id).order_by(DataFileImport.started_at.desc()).limit(limit)
    )
    return list((await session.execute(query)).scalars())


async def to_responses(
    session: AsyncSession,
    delivery: DeliveryClient,
    actor: Actor,
    records: list[DataFileImport],
    names: Optional[dict[uuid.UUID, str]] = None,
) -> list[DataFileImportResponse]:
    """The records with their parts as the caller may see them, state read from the owning services (one call per service)."""
    org_id = actor.organization_id
    parts_by_file = await _parts_of(session, [r.id for r in records])
    visible = {rid: [p for p in parts if can_use(actor, p.kind)] for rid, parts in parts_by_file.items()}
    facts = await _facts(session, delivery, org_id, [p for parts in visible.values() for p in parts])
    now = now_utc()
    responses: list[DataFileImportResponse] = []
    for record in records:
        views = [_view(p, facts) for p in visible[record.id]]
        status = derive_status(views, record.importing_since, now)
        if record.status != status:
            record.status = status  # the last answer, kept for whoever reads the table
        responses.append(
            DataFileImportResponse(
                id=record.id, file_name=record.file_name, total_rows=record.total_rows, status=status,
                started_by=UserRef(id=record.started_by, name=(names or {}).get(record.started_by, "Someone")),
                started_at=record.started_at, updated_at=record.updated_at,
                parts=[
                    DataFilePartResponse(
                        kind=v.kind, row_count=v.row_count, import_id=v.import_id, status=v.status, total_rows=v.total_rows,
                        checked_rows=v.checked_rows, error_rows=v.error_rows, created=v.created, updated=v.updated,
                        skipped=v.skipped, failure=v.failure,
                    )
                    for v in views
                ],
                version=record.version,
            )
        )
    return responses
