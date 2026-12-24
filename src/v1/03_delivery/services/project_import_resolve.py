"""
What a projects import makes of a project code, for the parts of the same file that come after it: the team rows here
and Money's payment and cost rows (asked through /internal/project-imports/{id}/resolve), before and after the projects
import ran. Codes are compared as the database does (capitals and surrounding spaces do not matter), and a project is
found by its code or by the external reference its row gave it. Only the import's own rows are read; a project that is
not in the file is "unknown" and the caller looks it up itself.
"""
from dataclasses import dataclass
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.project_import import ProjectImport, ProjectImportRow
from models.work_unit import WorkUnit
from services import project_import

MAX_CODES = 200


def key_of(text: Optional[str]) -> Optional[str]:
    key = (text or "").strip().lower()
    return key or None


@dataclass(frozen=True)
class ResolvedProject:
    code: str  # as asked
    status: str  # will_be_added | exists | has_errors | unknown
    row_no: Optional[int] = None
    work_unit_id: Optional[uuid.UUID] = None
    project_code: Optional[str] = None
    project_name: Optional[str] = None
    currency: Optional[str] = None
    # exists: the project's customer. will_be_added: the customer the row resolved to, when it is already known.
    client_id: Optional[uuid.UUID] = None
    # will_be_added: the customer is only in the customer import of the same file (client_id is empty until it ran).
    customer_pending: bool = False
    message: Optional[str] = None


@dataclass(frozen=True)
class ProjectImportResolution:
    job: ProjectImport
    checked_rows: int
    answers: list[ResolvedProject]


@dataclass
class _Row:
    row_no: int
    external_ref: Optional[str]
    data: dict
    action: str
    outcome: Optional[str]
    work_unit_id: Optional[uuid.UUID]
    errors: list


def _uuid(raw) -> Optional[uuid.UUID]:
    return uuid.UUID(str(raw)) if raw else None


async def resolve(
    session: AsyncSession, org_id: uuid.UUID, import_id: uuid.UUID, codes: list[str]
) -> ProjectImportResolution:
    job = await project_import.get(session, org_id, import_id)  # 404 for another company's import
    if job.kind != "projects":
        raise project_import.ProjectImportNotFoundError(import_id)  # a team or milestone import has no projects to name
    checked = (
        await session.execute(select(func.count()).where(ProjectImportRow.import_id == job.id))
    ).scalar_one()
    wanted = {k for k in (key_of(c) for c in codes) if k}

    by_key: dict[str, list[_Row]] = {}
    if wanted:
        stored = await session.execute(
            select(
                ProjectImportRow.row_no, ProjectImportRow.external_ref, ProjectImportRow.data, ProjectImportRow.action,
                ProjectImportRow.outcome, ProjectImportRow.work_unit_id, ProjectImportRow.errors,
            ).where(ProjectImportRow.import_id == job.id).order_by(ProjectImportRow.row_no)
        )
        for row_no, external_ref, data, action, outcome, work_unit_id, errors in stored.all():
            row = _Row(row_no, external_ref, data or {}, action, outcome, work_unit_id, errors or [])
            for key in {key_of(external_ref), key_of(row.data.get("code"))} - {None}:
                if key in wanted:
                    by_key.setdefault(key, []).append(row)

    # The projects that exist: the ones rows carry (skipped ones, and every row once it ran), by id or by reference.
    ids = {r.work_unit_id for rows in by_key.values() for r in rows if r.work_unit_id}
    refs = {key_of(r.external_ref) for rows in by_key.values() for r in rows if not r.work_unit_id and r.action in ("skip", "update")} - {None}
    units: dict[uuid.UUID, WorkUnit] = {}
    units_by_ref: dict[str, WorkUnit] = {}
    if ids:
        for unit in (await session.execute(select(WorkUnit).where(WorkUnit.organization_id == org_id, WorkUnit.id.in_(ids)))).scalars():
            units[unit.id] = unit
    if refs:
        for unit in (
            await session.execute(
                select(WorkUnit).where(WorkUnit.organization_id == org_id, func.lower(func.trim(WorkUnit.external_ref)).in_(refs))
            )
        ).scalars():
            units_by_ref[key_of(unit.external_ref)] = unit

    answers = [_answer(code, by_key.get(key_of(code) or "", []), job, units, units_by_ref) for code in codes]
    return ProjectImportResolution(job, checked, answers)


def _answer(
    code: str, rows: list[_Row], job: ProjectImport, units: dict[uuid.UUID, WorkUnit], units_by_ref: dict[str, WorkUnit]
) -> ResolvedProject:
    if not rows:
        return ResolvedProject(code=code, status="unknown")
    if len(rows) > 1:
        numbers = " and ".join(str(r.row_no) for r in rows)
        return ResolvedProject(
            code=code, status="has_errors", row_no=rows[0].row_no,
            message=f"Rows {numbers} of the projects are different projects, and '{code}' names both.",
        )
    row = rows[0]
    if row.action == "error":
        first = (row.errors[0].get("message") if row.errors else None) or "It has an error."
        return ResolvedProject(
            code=code, status="has_errors", row_no=row.row_no,
            message=f"The project on row {row.row_no} has an error: {first}",
        )
    if job.status == "failed":
        return ResolvedProject(code=code, status="has_errors", row_no=row.row_no, message="The projects of this file could not be imported.")
    data = row.data
    if job.status == "imported" or row.action in ("skip", "update"):
        unit = units.get(row.work_unit_id) if row.work_unit_id else units_by_ref.get(key_of(row.external_ref) or "")
        if job.status == "imported" and (row.outcome not in ("created", "updated", "skipped") or unit is None and row.work_unit_id is None):
            return ResolvedProject(code=code, status="has_errors", row_no=row.row_no, message=f"The project on row {row.row_no} was left out of the import.")
        if unit is None:
            return ResolvedProject(
                code=code, status="unknown", row_no=row.row_no, message=f"The project on row {row.row_no} is no longer there.",
            )
        return ResolvedProject(
            code=code, status="exists", row_no=row.row_no, work_unit_id=unit.id, project_code=unit.code, project_name=unit.name,
            currency=unit.currency, client_id=unit.client_id,
        )
    return ResolvedProject(
        code=code, status="will_be_added", row_no=row.row_no, project_code=data.get("code"), project_name=data.get("name"),
        currency=data.get("currency"), client_id=_uuid(data.get("client_id")), customer_pending=bool(data.get("customer_pending")),
    )
