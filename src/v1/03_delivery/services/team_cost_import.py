"""
Project team cost file import (data import plan, C1): who worked on a project, from when to when, and what share of
their time. The cost itself is worked out from the person's salary records when it is read; a row may give an amount
instead, which is used as it is.

Rules:
- A row is matched on project + employee + from date. One already recorded is skipped, or updated when the job says so.
- Whole-file checks run across batches: the same project + employee + from date twice, and two periods of one person on
  one project that overlap, are errors; a person on more than 100% of their time on some day is a warning.
- A row without an amount needs a salary for every day of its period (People answers); a missing one is an error that
  names the days, never a figure. If People cannot answer, nothing is checked or saved (503).
- Pay never leaves: no amount or salary in a row response, error, warning or log. An amount from the file is kept on the
  stored row only because the cost needs it.
- Gives the person no access to the project and adds nobody to its Team tab: it writes work_unit_team_costs only.
"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from models.project_import import ProjectImport, ProjectImportRow
from models.team_cost import WorkUnitTeamCost
from models.work_unit import WorkUnit
from schemas.project_import import ColumnFormat, ProjectImportFormat, ProjectImportRowInput
from services import project_import as base
from services.identity_client import Actor
from services.people_cost_client import CostAnswer, CostQuery, PeopleCostClient, WorkerRef
from services import project_import_resolve
from services.project_import_resolve import ResolvedProject
from exceptions import DeliveryServiceError, PeopleCostUnavailableError

TEAM_COLUMNS: list[ColumnFormat] = [
    ColumnFormat(key="project_code", label="Project code", required="yes", example="PRJ-2024-0007",
                 description="The project the person worked on (its code, or the external reference it was imported with)."),
    ColumnFormat(key="employee_code", label="Employee code", required="yes", example="EMP-2022-0014",
                 description="The employee's code. People without a login and people who have left are fine."),
    ColumnFormat(key="from", label="From", required="yes", example="2024-04-01",
                 description="First day on the project (YYYY-MM-DD or DD/MM/YYYY), not in the future."),
    ColumnFormat(key="to", label="To", required="no", example="2024-09-30",
                 description="Last day on the project. Blank means still on it (counted up to today)."),
    ColumnFormat(key="share_pct", label="Share of their time (%)", required="yes", example="50",
                 description="How much of their working time went to this project: more than 0, at most 100."),
    ColumnFormat(key="amount", label="Amount", required="no", example="1,20,000",
                 description="The cost of this row for the whole period, in the project's currency, instead of working it "
                             "out from the salary. Blank: worked out from the salary records."),
]
TEAM_KNOWN_COLUMNS = {c.key for c in TEAM_COLUMNS}

TEAM_FORMAT = ProjectImportFormat(
    kind="team",
    columns=TEAM_COLUMNS,
    date_formats=base.DATE_FORMATS,
    max_rows=base.MAX_FILE_ROWS,
    max_batch_rows=base.MAX_BATCH_ROWS,
    rules=[
        "A CSV file in UTF-8, with the column names in the first row. Import the projects first.",
        "One row is one person on one project for one period. A row is matched on project + employee + from date: one "
        "already recorded is left out, or updated when you tick the update box.",
        "The cost is worked out from the person's salary records: yearly CTC / 12 x their share, month by month, a part "
        "month by days. The salary in force on each day is used, so a raise is counted from its date.",
        "Every day of the period needs a salary on record unless the row gives an amount. A row with days that have none "
        "is an error that names those days.",
        "The same person on the same project twice from one date is an error, and so are two overlapping periods of one "
        "person on one project. More than 100% of one person's time on some day, over all projects, is a warning.",
        "These rows give nobody access to a project and do not appear in its Team tab. Only someone who may see project "
        "profit can import them.",
    ],
    template_csv="project_code,employee_code,from,to,share_pct,amount\nPRJ-2024-0007,EMP-2022-0014,2024-04-01,2024-09-30,50,\n",
)

TEAM_PERMISSION_MESSAGE = "Only someone who may see project profit can import project team cost."
_NEEDS_AMOUNT_OR_SALARY = " Give an amount on the row, or record the salary first."


class TeamImportStoppedError(DeliveryServiceError):
    """409: the run stopped because something changed since the check; nothing was imported."""

    def __init__(self, import_id: uuid.UUID, reason: str) -> None:
        super().__init__(
            409, "PROJECT_IMPORT_FAILED", f"The import stopped and nothing was imported. {reason}",
            meta={"import_id": str(import_id)},
        )


Stop = base.Stop  # a change since the file was checked that makes the whole import unsafe (never carries pay)

def india_today() -> date:
    """The date in India: the same "today" People uses when it costs a period with no end."""
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _day(value: date) -> str:
    return f"{value.day} {value:%b} {value.year}"


def _span(start: date, end: date) -> str:
    return _day(start) if start == end else f"{_day(start)} to {_day(end)}"


def _spans(ranges: list[tuple[date, date]]) -> str:
    return ", ".join(_span(s, e) for s, e in ranges)


def cost_problems(answer: CostAnswer, currency: str) -> list[str]:
    """What stops a row without an amount from being costed: days with no salary or one in another currency."""
    problems = []
    if answer.no_salary:
        problems.append(f"No salary is recorded for {_spans(answer.no_salary)}.{_NEEDS_AMOUNT_OR_SALARY}")
    if answer.other_currency:
        problems.append(
            f"The salary for {_spans(answer.other_currency)} is not in {currency}, the project's currency.{_NEEDS_AMOUNT_OR_SALARY}"
        )
    return problems


def _share(row: base.CheckedRow, cells: dict[str, str]) -> Optional[str]:
    raw = cells.get("share_pct")
    if raw is None:
        row.error("share_pct", "The share of their time (%) is needed.")
        return None
    text = raw.replace(",", "")
    if not base._MONEY_TEXT.match(text) or len(text.replace(".", "")) > 5:
        row.error("share_pct", "The share of their time is not a number: write it like 50 or 33.5.")
        return None
    value = Decimal(text)
    if value <= 0 or value > 100:
        row.error("share_pct", "The share of their time must be more than 0 and at most 100.")
        return None
    return f"{value:.2f}"


def _amount(row: base.CheckedRow, cells: dict[str, str]) -> Optional[str]:
    """The amount as text, or None. A wrong amount is pay too: its text is never put in a message."""
    raw = cells.get("amount")
    if raw is None:
        return None
    text = raw.replace(",", "")
    if not base._MONEY_TEXT.match(text) or len(text.replace(".", "")) > 15:
        row.error("amount", "The amount is not valid: use digits with at most two decimals, like 1,50,000 or 1500.50.")
        return None
    value = Decimal(text)
    if value <= 0:
        row.error("amount", "The amount must be more than zero, or left blank to work it out from the salary.")
        return None
    return f"{value:.2f}"


def check_team_values(values: dict[str, Optional[str]], today: date) -> base.CheckedRow:
    row = base.CheckedRow()
    cells = base._cells(values)
    data = row.data

    data["project_code"] = base._text(row, cells, "project_code", 100)
    if not data["project_code"]:
        row.error("project_code", "A project code is needed.")
    data["employee_code"] = base._text(row, cells, "employee_code", 50)
    if not data["employee_code"]:
        row.error("employee_code", "An employee code is needed.")

    start = base._date(row, cells, "from")
    end = base._date(row, cells, "to")
    if "from" not in cells:
        row.error("from", "A from date is needed.")
    elif start is not None and start > today:
        row.error("from", "The from date is in the future.")
        start = None
    if start and end and end < start:
        row.error("to", "The to date is before the from date.")
        end = None
    data["starts_on"] = start.isoformat() if start else None
    data["ends_on"] = end.isoformat() if end else None

    data["share_pct"] = _share(row, cells)
    data["amount"] = _amount(row, cells)  # pay: kept for the write, never returned
    return row


def _end_of(ends_on: Optional[str], today: date) -> date:
    return date.fromisoformat(ends_on) if ends_on else today


def _overlap(a_start: date, a_end: date, b_start: date, b_end: date) -> bool:
    return a_start <= b_end and b_start <= a_end


@dataclass(frozen=True)
class Period:
    """Somebody's recorded or checked period on a project, from the database or an earlier row of the file."""

    row_no: Optional[int]
    project_id: str
    worker_id: str
    start: date
    end: date
    share: Decimal
    open_ended: bool = False

    @property
    def key(self) -> tuple[str, str, date]:
        return (self.project_id, self.worker_id, self.start)


def _max_load(mine: Period, others: list[Period]) -> Decimal:
    """The most share of one person's time any day of `mine` carries, mine included."""
    marks = {mine.start}
    for other in others:
        if _overlap(mine.start, mine.end, other.start, other.end):
            marks.add(max(other.start, mine.start))
            if other.end < mine.end:
                marks.add(date.fromordinal(other.end.toordinal() + 1))
    peak = Decimal(0)
    for day in marks:
        load = mine.share + sum((o.share for o in others if o.start <= day <= o.end), Decimal(0))
        peak = max(peak, load)
    return peak


async def _projects_by_ref(session: AsyncSession, org_id: uuid.UUID, codes: set[str]) -> dict[str, WorkUnit]:
    """
    Projects named by code or by the reference they were imported with, keyed by the text the file used (lower case,
    no surrounding spaces; capitals and spaces never matter, as for every code in an import). A code beats a reference.
    """
    wanted = {c.strip().lower() for c in codes if c.strip()}
    if not wanted:
        return {}
    units = (
        await session.execute(
            select(WorkUnit).where(
                WorkUnit.organization_id == org_id,
                or_(func.lower(func.trim(WorkUnit.code)).in_(wanted), func.lower(func.trim(WorkUnit.external_ref)).in_(wanted)),
            )
        )
    ).scalars().all()
    found: dict[str, WorkUnit] = {}
    for unit in units:
        ref = (unit.external_ref or "").strip().lower()
        if ref in wanted:
            found.setdefault(ref, unit)
    for unit in units:  # a code beats a reference
        code = unit.code.strip().lower()
        if code in wanted:
            found[code] = unit
    return found


async def _stored_costs(session: AsyncSession, org_id: uuid.UUID, worker_ids: set[uuid.UUID]) -> list[WorkUnitTeamCost]:
    if not worker_ids:
        return []
    return list(
        (
            await session.execute(
                select(WorkUnitTeamCost).where(
                    WorkUnitTeamCost.organization_id == org_id, WorkUnitTeamCost.worker_id.in_(worker_ids)
                )
            )
        ).scalars()
    )


def _period_of(cost: WorkUnitTeamCost, today: date) -> Period:
    return Period(
        None, str(cost.work_unit_id), str(cost.worker_id), cost.valid_from, cost.valid_to or today,
        Decimal(str(cost.share_pct)), cost.valid_to is None,
    )


def _period_of_row(row: ProjectImportRow, today: date) -> Optional[Period]:
    data = row.data or {}
    project = data.get("project_id") or data.get("project_key")  # a project only in the file has a key until it is made
    if not (project and data.get("worker_id") and data.get("starts_on") and data.get("share_pct")):
        return None
    return Period(
        row.row_no, project, data["worker_id"], date.fromisoformat(data["starts_on"]),
        _end_of(data.get("ends_on"), today), Decimal(data["share_pct"]),
    )


async def check_rows(
    session: AsyncSession,
    people: Optional[PeopleCostClient],
    org_id: uuid.UUID,
    job: ProjectImport,
    by_row_no: dict[int, ProjectImportRowInput],
    row_nos: set[int],
) -> list[ProjectImportRow]:
    """
    Whole-file checks across batches. With the update box ticked, a row that updates a recorded period replaces it in
    every overlap and share check, whichever row or batch comes first. A row from a later batch cannot be seen yet, so a
    new row that overlaps a recorded period nothing in the file has updated so far only gets a warning; the run checks
    the whole file again and stops, writing nothing, if the period is still there. A row with errors, or one skipped
    because it is already recorded, replaces nothing.
    """
    if people is None:
        raise PeopleCostUnavailableError()
    today = india_today()
    checked = {row_no: check_team_values(r.values, today) for row_no, r in by_row_no.items()}

    codes = {c.data["project_code"] for c in checked.values() if c.data["project_code"]}
    projects = await _projects_by_ref(session, org_id, codes)
    in_file: dict[str, ResolvedProject] = {}
    file_units: dict[uuid.UUID, WorkUnit] = {}
    if job.project_import_id is not None and codes:
        resolution = await project_import_resolve.resolve(session, org_id, job.project_import_id, sorted(codes))
        in_file = {project_import_resolve.key_of(a.code): a for a in resolution.answers if a.status != "unknown"}
        file_units = {
            u.id: u
            for u in (
                await session.execute(
                    select(WorkUnit).where(
                        WorkUnit.organization_id == org_id, WorkUnit.id.in_({a.work_unit_id for a in in_file.values() if a.work_unit_id})
                    )
                )
            ).scalars()
        }
    workers = await people.workers_by_code(
        org_id, [c.data["employee_code"] for c in checked.values() if c.data["employee_code"]]
    )
    worker_ids = {w.worker_id for w in workers.values()}
    stored = await _stored_costs(session, org_id, worker_ids)
    stored_by_key = {(str(c.work_unit_id), str(c.worker_id), c.valid_from): c for c in stored}

    prior = list(
        (
            await session.execute(
                select(ProjectImportRow)
                .where(ProjectImportRow.import_id == job.id, ProjectImportRow.row_no.not_in(row_nos))
                .order_by(ProjectImportRow.row_no)
            )
        ).scalars()
    )
    prior_keys: dict[tuple, int] = {}
    file_periods: list[Period] = []  # what the file will record, once each
    replaced: set[tuple] = set()  # recorded periods the file updates
    for pr in prior:
        period = _period_of_row(pr, today)
        if period is None:
            continue
        prior_keys.setdefault(period.key, pr.row_no)
        if pr.action in ("create", "update"):
            file_periods.append(period)
        if pr.action == "update":
            replaced.add(period.key)

    # First pass: who and which project, so a later row of this batch that updates a recorded period is known.
    minds: dict[int, Period] = {}
    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        token = (data["project_code"] or "").strip().lower()
        unit = projects.get(token) if data["project_code"] else None
        data["project_key"] = None
        data["project_in_file_row"] = None
        pending = False
        answer = in_file.get(token) if token else None
        if answer is not None:
            data["project_in_file_row"] = answer.row_no
            if answer.status == "has_errors":
                row.error("project_code", f"The project '{data['project_code']}' cannot be used: {answer.message}")
                unit = None
            elif answer.status == "exists":
                file_unit = file_units.get(answer.work_unit_id)
                if file_unit is None or (unit is not None and unit.id != file_unit.id):
                    row.error("project_code", f"'{data['project_code']}' names two different projects: the one in the projects of this file (row {answer.row_no}) and another that is already there.")
                    unit = None
                else:
                    unit = file_unit
            else:  # will_be_added
                if unit is not None:
                    row.error("project_code", f"'{data['project_code']}' is already a project ({unit.code}), and the projects of this file add another one under that name (row {answer.row_no}).")
                    unit = None
                else:
                    pending = True
        elif data["project_code"] and unit is None:
            suffix = "" if job.project_import_id is None else ", and the projects of this file do not add one"
            row.error("project_code", f"No project has the code '{data['project_code']}': import projects first{suffix}.")
        if pending:
            data["project_id"] = None
            data["project_key"] = f"pending:{answer.row_no}"
            data["project_name"] = answer.project_name
            data["currency"] = answer.currency
            data["pending_project"] = {"code": data["project_code"], "row_no": answer.row_no}
            if answer.project_code:
                data["project_code"] = answer.project_code
        else:
            data["pending_project"] = None
            data["project_id"] = str(unit.id) if unit else None
            data["project_name"] = unit.name if unit else None
            if unit is not None:
                data["project_code"] = unit.code
            data["currency"] = unit.currency if unit else None

        worker: Optional[WorkerRef] = workers.get((data["employee_code"] or "").strip().lower()) if data["employee_code"] else None
        if data["employee_code"] and worker is None:
            row.error("employee_code", f"No employee has the code '{data['employee_code']}'.")
        data["worker_id"] = str(worker.worker_id) if worker else None
        data["employee_name"] = worker.name if worker else None
        if worker is not None:
            data["employee_code"] = worker.code

        data["existing_id"] = None
        if (unit or pending) and worker and data["starts_on"] and data["share_pct"]:
            minds[row_no] = Period(
                row_no, data["project_id"] or data["project_key"], data["worker_id"], date.fromisoformat(data["starts_on"]),
                _end_of(data["ends_on"], today), Decimal(data["share_pct"]),
            )
            data["key"] = "|".join(str(p) for p in minds[row_no].key)
            if worker.last_working_date is not None and (data["ends_on"] is None or date.fromisoformat(data["ends_on"]) > worker.last_working_date):
                row.warn("to", f"This employee's last working day was {_day(worker.last_working_date)}: days after it cost nothing.")
            if job.update_existing and not row.errors and minds[row_no].key in stored_by_key:
                replaced.add(minds[row_no].key)

    def recorded_periods(worker_id: str) -> list[Period]:
        return [_period_of(c, today) for c in stored if str(c.worker_id) == worker_id]

    batch_keys: dict[tuple, int] = {}
    actions: dict[int, str] = {}
    to_cost: dict[int, CostQuery] = {}

    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        action = "create"
        mine = minds.get(row_no)
        if mine is not None:
            start = mine.start
            other_row = prior_keys.get(mine.key) or batch_keys.get(mine.key)
            if other_row is not None:
                row.error("from", f"Row {other_row} already has this employee on this project from this date.")
            batch_keys.setdefault(mine.key, row_no)

            existing = stored_by_key.get(mine.key)
            if existing is not None:
                action = "update" if job.update_existing else "skip"
                verb = "updated" if job.update_existing else "skipped"
                row.warn("from", f"This employee is already recorded on this project from this date: the row will be {verb}.")
                data["existing_id"] = str(existing.id)

            if action != "skip":
                same_project = [p for p in file_periods if (p.project_id, p.worker_id) == (mine.project_id, mine.worker_id) and p.key != mine.key]
                recorded = [p for p in recorded_periods(mine.worker_id) if p.project_id == mine.project_id and p.key != mine.key]
                clash = next((p for p in same_project if _overlap(mine.start, mine.end, p.start, p.end)), None)
                still_recorded = next(
                    (p for p in recorded if p.key not in replaced and _overlap(mine.start, mine.end, p.start, p.end)), None
                )
                if clash is not None:
                    row.error("from", f"This overlaps another period of this employee on this project (row {clash.row_no}): "
                                      f"{_span(clash.start, clash.end)}.")
                elif still_recorded is not None and not job.update_existing:
                    row.error("from", f"This overlaps another period of this employee on this project (a period already recorded): "
                                      f"{_span(still_recorded.start, still_recorded.end)}.")
                elif still_recorded is not None:
                    row.warn("from", f"This overlaps a period already recorded ({_span(still_recorded.start, still_recorded.end)}). "
                                     "That is fine only if a later row of this file updates it: the import checks the whole "
                                     "file again when it runs, and stops if the period is still there.")

            if not row.errors and action != "skip":
                everyone = [p for p in file_periods if p.worker_id == mine.worker_id and p.key != mine.key]
                everyone += [p for p in recorded_periods(mine.worker_id) if p.key not in replaced and p.key != mine.key]
                if _max_load(mine, everyone) > 100:
                    row.warn("share_pct", "Together with this employee's other projects, more than 100% of their time falls on some days.")
                if data["amount"] is None:
                    to_cost[row_no] = CostQuery(str(row_no), uuid.UUID(data["worker_id"]), start, date.fromisoformat(data["ends_on"]) if data["ends_on"] else None,
                                               Decimal(data["share_pct"]), data["currency"])
            if not row.errors and action != "skip":  # a row that will not be imported takes no one's days
                file_periods.append(mine)
        actions[row_no] = action

    if to_cost:
        answers = await people.team_costs(org_id, list(to_cost.values()))
        for row_no, query in to_cost.items():
            answer = answers.get(query.key)
            if answer is None:
                raise PeopleCostUnavailableError()
            for message in cost_problems(answer, query.currency):
                checked[row_no].error("from", message)

    kept = []
    for row_no in sorted(checked):
        row = checked[row_no]
        data = row.data
        kept.append(
            ProjectImportRow(
                import_id=job.id,
                row_no=row_no,
                external_ref=None,
                data=data,
                errors=[p.model_dump() for p in row.errors],
                warnings=[p.model_dump() for p in row.warnings],
                action="error" if row.errors else actions[row_no],
                work_unit_id=uuid.UUID(data["project_id"]) if data.get("project_id") else None,
            )
        )
    return kept


async def run(
    session: AsyncSession, people: Optional[PeopleCostClient], actor: Actor, job: ProjectImport
) -> ProjectImport:
    """Check again that nothing changed, then write every row in one transaction (or nothing)."""
    if people is None:
        raise PeopleCostUnavailableError()
    rows = list(
        (
            await session.execute(
                select(ProjectImportRow).where(ProjectImportRow.import_id == job.id).order_by(ProjectImportRow.row_no)
            )
        ).scalars()
    )
    try:
        if job.project_import_id is not None:
            await _resolve_pending_projects(session, actor.organization_id, job, rows)
        writable = await _recheck(session, people, actor.organization_id, [r for r in rows if r.action in ("create", "update")])
        async with session.begin_nested():
            created, updated = await _write(session, actor, job, writable)
    except Stop as stop:
        for row in rows:
            row.outcome = None
        job.status = "failed"
        job.failure = f"The import stopped and nothing was imported. {stop}"
        job.finished_at = base._now()
        job.version += 1
        return job
    except SQLAlchemyError as exc:
        for row in rows:
            row.outcome = None
        job.status = "failed"
        job.failure = f"The import stopped and nothing was imported. Something went wrong saving ({type(exc).__name__})."
        job.finished_at = base._now()
        job.version += 1
        return job

    for row in rows:
        if row.outcome is None:
            row.outcome = "skipped"
    job.status = "imported"
    job.created, job.updated = created, updated
    job.skipped = sum(1 for r in rows if r.outcome == "skipped")
    job.finished_at = base._now()
    job.version += 1
    return job


async def _resolve_pending_projects(session: AsyncSession, org_id: uuid.UUID, job: ProjectImport, rows: list[ProjectImportRow]) -> None:
    """
    The projects of the same file must be imported first (409, the job stays open). Then each project that was only in
    the file when the team was checked is asked for again and becomes the real project the projects import made or
    matched; anything missing, failed or no longer the row it was stops the run (Stop), nothing written.
    """
    pending = [r for r in rows if (r.data or {}).get("pending_project") and r.action in ("create", "update")]
    wanted = sorted({r.data["pending_project"]["code"] for r in pending if r.data["pending_project"]["code"]})
    resolution = await project_import_resolve.resolve(session, org_id, job.project_import_id, wanted)
    if resolution.job.status != "imported":
        raise base.ProjectImportNotRunError(resolution.job.status)
    answers = {project_import_resolve.key_of(a.code): a for a in resolution.answers}
    resolved: list[tuple[ProjectImportRow, dict]] = []
    for row in pending:
        pend = row.data["pending_project"]
        label = f"Row {row.row_no}: "
        answer = answers.get(project_import_resolve.key_of(pend["code"]))
        if answer is None or answer.status in ("unknown", "has_errors") or answer.work_unit_id is None:
            raise Stop(f"{label}the project '{pend['code']}' is no longer there. Check the file again.")
        if answer.row_no != pend["row_no"]:
            raise Stop(f"{label}the projects of the file have changed since the team was checked. Check the file again.")
        resolved.append((row, {
            **row.data, "project_id": str(answer.work_unit_id), "project_key": None, "pending_project": None,
            "project_code": answer.project_code or pend["code"], "project_name": answer.project_name,
        }))
    for row, data in resolved:  # nothing is touched unless every project is there
        row.data = data
        row.work_unit_id = uuid.UUID(data["project_id"])


async def _recheck(
    session: AsyncSession, people: PeopleCostClient, org_id: uuid.UUID, rows: list[ProjectImportRow]
) -> list[ProjectImportRow]:
    if not rows:
        return []
    today = india_today()
    unit_ids = {uuid.UUID(r.data["project_id"]) for r in rows}
    units = {
        u.id: u
        for u in (await session.execute(select(WorkUnit).where(WorkUnit.organization_id == org_id, WorkUnit.id.in_(unit_ids)))).scalars()
    }
    workers = await people.workers_by_code(org_id, [r.data["employee_code"] for r in rows])
    stored = await _stored_costs(session, org_id, {uuid.UUID(r.data["worker_id"]) for r in rows})
    # What the project's team cost will be after this import: recorded periods, each replaced by the file's version
    # when a row of the file writes it (an error row or a skipped row writes nothing, so it replaces nothing).
    effective = {p.key: p for p in (_period_of(c, today) for c in stored)}
    for row in rows:
        period = _period_of_row(row, today)
        if period is not None:
            effective[period.key] = period
    to_cost: dict[str, CostQuery] = {}
    for row in rows:
        data = row.data
        label = f"Row {row.row_no}: "
        unit = units.get(uuid.UUID(data["project_id"]))
        worker = workers.get(data["employee_code"].strip().lower())
        if unit is None or unit.currency != data["currency"]:
            raise Stop(f"{label}the project has changed since the file was checked. Check the file again.")
        if worker is None or str(worker.worker_id) != data["worker_id"]:
            raise Stop(f"{label}the employee has changed since the file was checked. Check the file again.")
        start = date.fromisoformat(data["starts_on"])
        end = _end_of(data["ends_on"], today)
        for other in effective.values():
            if (other.project_id, other.worker_id) != (data["project_id"], data["worker_id"]) or other.start == start:
                continue
            if _overlap(start, end, other.start, other.end):
                where = f"row {other.row_no}" if other.row_no else "a period already recorded"
                raise Stop(f"{label}this period overlaps another period of the employee on the project ({where}: "
                           f"{_span(other.start, other.end)}). Check the file again.")
        if data.get("amount") is None:
            to_cost[str(row.row_no)] = CostQuery(
                str(row.row_no), worker.worker_id, start, date.fromisoformat(data["ends_on"]) if data["ends_on"] else None,
                Decimal(data["share_pct"]), unit.currency,
            )
    if to_cost:
        answers = await people.team_costs(org_id, list(to_cost.values()))
        for key, query in to_cost.items():
            answer = answers.get(key)
            if answer is None:
                raise PeopleCostUnavailableError()
            problems = cost_problems(answer, query.currency)
            if problems:
                raise Stop(f"Row {key}: {problems[0]} Check the file again.")
    return rows


async def _write(session: AsyncSession, actor: Actor, job: ProjectImport, rows: list[ProjectImportRow]) -> tuple[int, int]:
    org_id = actor.organization_id
    stored = {
        (c.work_unit_id, c.worker_id, c.valid_from): c
        for c in await _stored_costs(session, org_id, {uuid.UUID(r.data["worker_id"]) for r in rows})
    }
    created = updated = 0
    for row in rows:
        data = row.data
        unit_id, worker_id, start = uuid.UUID(data["project_id"]), uuid.UUID(data["worker_id"]), date.fromisoformat(data["starts_on"])
        end = date.fromisoformat(data["ends_on"]) if data["ends_on"] else None
        amount = Decimal(data["amount"]) if data.get("amount") is not None else None
        existing = stored.get((unit_id, worker_id, start))
        row.work_unit_id = unit_id
        if existing is not None and not job.update_existing:
            row.outcome = "skipped"
            continue
        if existing is not None:
            existing.valid_to, existing.share_pct, existing.amount = end, Decimal(data["share_pct"]), amount
            existing.currency = data["currency"]
            existing.version += 1
            row.outcome = "updated"
            updated += 1
            continue
        cost = WorkUnitTeamCost(
            organization_id=org_id, work_unit_id=unit_id, worker_id=worker_id, valid_from=start, valid_to=end,
            share_pct=Decimal(data["share_pct"]), amount=amount, currency=data["currency"], created_by=actor.user_id,
        )
        session.add(cost)
        stored[(unit_id, worker_id, start)] = cost
        row.outcome = "created"
        created += 1
    await session.flush()
    return created, updated
