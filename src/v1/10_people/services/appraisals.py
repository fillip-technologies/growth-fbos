"""
Appraisals (gaps plan section 2, decisions D-A1 to D-A7).

- A cycle is a named review period. Opening it makes one appraisal per active person in it, with who rates
  them fixed then: their manager (the worker's manager), and second the nearest head of their unit or a unit
  above who is neither the person nor the manager. The lines are copied then too: the duties of the job
  description in force (weighted as it weights them) and, when Management can say, the person's approved KPI
  targets for the period (equal weights).
- Steps, in People (D-A5): self → manager → review → hr → done. Someone without a login starts at the manager
  step; with nobody to review, the review step is skipped. A step can be sent back one step with a reason.
- Ratings are 1 to 5. The score is the weighted average of the manager's ratings: duties by their weights,
  KPIs equally, the two parts sharing it as the cycle says (a part with no lines gives its share to the other).
  HR may calibrate the final rating, with a reason.
- Who sees an appraisal: a full `people.appraisal.read` (HR) or `manage` sees all; anyone else only those they
  are the employee, the manager or the reviewer of (D-A6). Anyone else's answers as not found.
"""

import uuid
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import ConflictError, PeopleServiceError, ValidationFailedError
from models.appraisal import (
    CANCELLED,
    CYCLE_CLOSED,
    CYCLE_DRAFT,
    CYCLE_OPEN,
    DONE,
    DUTY,
    HR,
    KPI,
    MANAGER,
    REVIEW,
    SELF,
    Appraisal,
    AppraisalCycle,
    AppraisalLine,
)
from models.job_description import JobDescription
from models.progression import BonusDisbursement
from models.role_change import RoleChange
from models.worker import Worker
from schemas.appraisal import (
    RATING_LABELS,
    AppraisalCycleCreate,
    AppraisalCycleResponse,
    AppraisalCycleSummary,
    AppraisalCycleUpdate,
    AppraisalGroupSummary,
    AppraisalLineResponse,
    AppraisalResponse,
    PersonRef,
)
from schemas.progression import BonusDisbursementCreate, CompensationRevisionCreate
from services import posts as post_rules
from services import progression_service
from services import role_changes
from services.access_scope import refuse_self_decision, worker_in_scope
from services.identity_client import Actor, IdentityClient
from services.role_change_approvals import RoleChangeApprovals
from services.job_descriptions import published_for
from services.management_client import ManagementClient, PersonTarget

LEFT = "exited"  # workers in every other status are appraised
STAGE_NAMES = (SELF, MANAGER, REVIEW, HR, DONE, CANCELLED)
OPEN_STAGES = (SELF, MANAGER, REVIEW, HR)


# --- Errors ---------------------------------------------------------------------------------------


def _not_found(what: str) -> PeopleServiceError:
    code = "APPRAISAL_CYCLE_NOT_FOUND" if what == "cycle" else "APPRAISAL_NOT_FOUND"
    return PeopleServiceError(404, code, f"Appraisal {what} not found")


def _wrong_state(message: str) -> PeopleServiceError:
    return PeopleServiceError(409, "INVALID_STATE_TRANSITION", message)


# --- Who may do what ------------------------------------------------------------------------------


def sees_all(actor: Actor) -> bool:
    if actor.has(permissions.APPRAISAL_MANAGE):
        return True
    return actor.has(permissions.APPRAISAL_READ) and not actor.only_own(permissions.APPRAISAL_READ)


def takes_part(actor: Actor, appraisal: Appraisal) -> bool:
    return actor.user_id in {appraisal.employee_user_id, appraisal.manager_user_id, appraisal.reviewer_user_id}


def my_part(actor: Actor, appraisal: Appraisal) -> Optional[str]:
    """The step the caller can fill in now, if any. HR can do a step whose person is missing, never their own."""
    stage = appraisal.stage
    if stage not in OPEN_STAGES or actor.user_id == appraisal.employee_user_id and stage != SELF:
        return None
    if stage == SELF:
        return SELF if actor.user_id == appraisal.employee_user_id else None
    hr = actor.has(permissions.APPRAISAL_MANAGE)
    if stage == MANAGER:
        return MANAGER if actor.user_id == appraisal.manager_user_id or (hr and appraisal.manager_user_id is None) else None
    if stage == REVIEW:
        return REVIEW if actor.user_id == appraisal.reviewer_user_id else None
    return HR if hr else None


# --- Cycles ---------------------------------------------------------------------------------------


async def _cycle(session: AsyncSession, organization_id: uuid.UUID, cycle_id: uuid.UUID, lock: bool = False) -> AppraisalCycle:
    query = select(AppraisalCycle).where(AppraisalCycle.id == cycle_id, AppraisalCycle.organization_id == organization_id)
    if lock:
        query = query.with_for_update()
    cycle = (await session.execute(query)).scalar_one_or_none()
    if cycle is None:
        raise _not_found("cycle")
    return cycle


async def _stage_counts(session: AsyncSession, cycle_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, dict[str, int]]:
    ids = list(cycle_ids)
    counts: dict[uuid.UUID, dict[str, int]] = {cid: {stage: 0 for stage in STAGE_NAMES} for cid in ids}
    if not ids:
        return counts
    rows = await session.execute(
        select(Appraisal.cycle_id, Appraisal.stage, func.count()).where(Appraisal.cycle_id.in_(ids)).group_by(Appraisal.cycle_id, Appraisal.stage)
    )
    for cycle_id, stage, count in rows:
        counts[cycle_id][stage] = count
    return counts


def cycle_response(cycle: AppraisalCycle, counts: dict[str, int]) -> AppraisalCycleResponse:
    return AppraisalCycleResponse(
        id=cycle.id, name=cycle.name, period_start=cycle.period_start, period_end=cycle.period_end,
        self_due=cycle.self_due, manager_due=cycle.manager_due, review_due=cycle.review_due, final_due=cycle.final_due,
        duties_weight_pct=float(cycle.duties_weight_pct), unit_ids=[uuid.UUID(str(u)) for u in cycle.unit_ids or []],
        status=cycle.status, opened_at=cycle.opened_at, closed_at=cycle.closed_at, version=cycle.version, counts=counts,
    )


async def list_cycles(session: AsyncSession, actor: Actor) -> list[AppraisalCycleResponse]:
    """Every cycle for HR; for anyone else, the cycles they take part in (open or closed, never drafts)."""
    query = select(AppraisalCycle).where(AppraisalCycle.organization_id == actor.organization_id)
    if not sees_all(actor):
        mine = select(Appraisal.cycle_id).where(
            Appraisal.organization_id == actor.organization_id,
            or_(Appraisal.employee_user_id == actor.user_id, Appraisal.manager_user_id == actor.user_id, Appraisal.reviewer_user_id == actor.user_id),
        )
        query = query.where(AppraisalCycle.id.in_(mine))
    cycles = (await session.execute(query.order_by(AppraisalCycle.period_start.desc(), AppraisalCycle.name))).scalars().all()
    counts = await _stage_counts(session, [c.id for c in cycles])
    return [cycle_response(c, counts[c.id]) for c in cycles]


async def get_cycle(session: AsyncSession, actor: Actor, cycle_id: uuid.UUID) -> AppraisalCycleResponse:
    cycle = await _cycle(session, actor.organization_id, cycle_id)
    if not sees_all(actor):
        mine = await session.execute(
            select(Appraisal.id).where(
                Appraisal.cycle_id == cycle.id,
                or_(Appraisal.employee_user_id == actor.user_id, Appraisal.manager_user_id == actor.user_id, Appraisal.reviewer_user_id == actor.user_id),
            ).limit(1)
        )
        if mine.first() is None:
            raise _not_found("cycle")
    return cycle_response(cycle, (await _stage_counts(session, [cycle.id]))[cycle.id])


def _check_due_dates(values: dict) -> None:
    order = ("self_due", "manager_due", "review_due", "final_due")
    given = [(name, values[name]) for name in order if values.get(name) is not None]
    for (earlier, first), (later, second) in zip(given, given[1:]):
        if second < first:
            raise ValidationFailedError(later, f"must be on or after {earlier}")


async def create_cycle(session: AsyncSession, actor: Actor, data: AppraisalCycleCreate) -> AppraisalCycleResponse:
    values = data.model_dump()
    _check_due_dates(values)
    cycle = AppraisalCycle(
        organization_id=actor.organization_id, created_by=actor.user_id, status=CYCLE_DRAFT, version=1,
        **{**values, "duties_weight_pct": Decimal(str(data.duties_weight_pct)), "unit_ids": [str(u) for u in data.unit_ids]},
    )
    session.add(cycle)
    await session.flush()
    return cycle_response(cycle, {stage: 0 for stage in STAGE_NAMES})


OPEN_CYCLE_FIELDS = {"name", "self_due", "manager_due", "review_due", "final_due"}


async def update_cycle(session: AsyncSession, actor: Actor, cycle_id: uuid.UUID, data: AppraisalCycleUpdate) -> AppraisalCycleResponse:
    cycle = await _cycle(session, actor.organization_id, cycle_id, lock=True)
    changes = data.model_dump(exclude_unset=True)
    if cycle.status == CYCLE_CLOSED:
        raise _wrong_state("A closed cycle no longer changes.")
    if cycle.status == CYCLE_OPEN and set(changes) - OPEN_CYCLE_FIELDS:
        names = ", ".join(sorted(set(changes) - OPEN_CYCLE_FIELDS))
        raise _wrong_state(f"An open cycle changes only its name and due dates, not: {names}.")
    if "name" in changes and changes["name"] is None:
        raise ValidationFailedError("name", "cannot be empty")
    merged = {name: changes.get(name, getattr(cycle, name)) for name in ("self_due", "manager_due", "review_due", "final_due")}
    _check_due_dates(merged)
    start, end = changes.get("period_start") or cycle.period_start, changes.get("period_end") or cycle.period_end
    if end < start:
        raise ValidationFailedError("period_end", "must be on or after period_start")
    for name, value in changes.items():
        if name in ("period_start", "period_end") and value is None:
            continue
        if name == "duties_weight_pct" and value is not None:
            value = Decimal(str(value))
        if name == "unit_ids":
            value = [str(u) for u in value or []]
        setattr(cycle, name, value)
    cycle.version += 1
    await session.flush()
    return cycle_response(cycle, (await _stage_counts(session, [cycle.id]))[cycle.id])


async def _participants(session: AsyncSession, cycle: AppraisalCycle) -> list[Worker]:
    query = select(Worker).where(Worker.organization_id == cycle.organization_id, Worker.status != LEFT)
    unit_ids = [uuid.UUID(str(u)) for u in cycle.unit_ids or []]
    if unit_ids:
        query = query.where(Worker.unit_id.in_(unit_ids))
    return list((await session.execute(query.order_by(Worker.first_name, Worker.last_name))).scalars().all())


async def _job_description(session: AsyncSession, worker: Worker) -> tuple[Optional[str], Optional[JobDescription]]:
    """The person's main job title and the job description in force for it (none when not linked)."""
    live = await post_rules.live_posts(session, worker)
    primary = live[0] if live else None
    title = primary.title if primary else worker.designation
    if primary is None or primary.job_profile_id is None:
        return title, None
    jd = await published_for(session, worker.organization_id, primary.job_profile_id)
    if jd is None and primary.job_description_id is not None:
        jd = await session.get(JobDescription, primary.job_description_id)
    return title, jd


def duty_lines(jd: Optional[JobDescription]) -> list[dict]:
    """A line per duty of the job description, weighted as it weights them (unweighted duties count 1 each)."""
    if jd is None:
        return []
    duties = [d for d in jd.responsibilities or [] if (d.get("text") or "").strip()]
    weighted = any(d.get("weight_pct") for d in duties)
    lines = []
    for position, duty in enumerate(duties):
        weight = Decimal(str(duty.get("weight_pct") or 0)) if weighted else Decimal(1)
        if weighted and weight <= 0:
            continue  # a job description that weights its duties gives the unweighted ones no share
        lines.append({
            "kind": DUTY, "source_ref": str(duty.get("id")) if duty.get("id") is not None else None,
            "area": duty.get("area"), "title": duty["text"].strip(), "measure": duty.get("measure"),
            "target": duty.get("target"), "weight": weight, "position": position,
        })
    return lines


def _number(value: float) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def _target_text(target: PersonTarget) -> str:
    text = _number(target.target_value)
    return f"{text} (stretch {_number(target.stretch_value)})" if target.stretch_value is not None else text


def kpi_lines(targets: list[PersonTarget]) -> list[dict]:
    """
    A line per KPI the person has approved targets for, equally weighted (D-A4). A KPI with a target in
    several periods of the cycle (say monthly) is still one line, listing each period's target, so it
    weighs no more than a KPI set once.
    """
    by_kpi: dict[str, list[PersonTarget]] = {}
    for target in sorted(targets, key=lambda t: (t.period_start, t.kpi_code)):
        by_kpi.setdefault(target.kpi_code, []).append(target)
    lines = []
    for code, rows in by_kpi.items():
        latest = rows[-1]
        if len(rows) == 1:
            target = f"{_target_text(latest)} in {latest.period_name}"
        else:
            target = "; ".join(f"{row.period_name}: {_target_text(row)}" for row in rows)
        better = "lower is better" if latest.direction == "lower_is_better" else "higher is better"
        lines.append({
            "kind": KPI, "source_ref": code, "kpi_target_id": latest.id, "area": "KPI", "title": latest.kpi_name,
            "measure": f"{latest.kpi_unit}, {better}", "target": target, "weight": Decimal(1),
        })
    return lines


async def _manager_user_id(session: AsyncSession, worker: Worker) -> Optional[uuid.UUID]:
    if worker.manager_id is None:
        return None
    manager = await session.get(Worker, worker.manager_id)
    return manager.user_id if manager is not None and manager.status != LEFT else None


async def _reviewer_user_id(
    identity: IdentityClient, worker: Worker, employee: Optional[uuid.UUID], manager: Optional[uuid.UUID]
) -> Optional[uuid.UUID]:
    """The nearest head of the person's unit, or of a unit above it, who is neither them nor their manager."""
    if worker.unit_id is None:
        return None
    for unit in await identity.unit_heads(worker.organization_id, worker.unit_id):
        if unit.head_user_id is not None and unit.head_user_id not in {employee, manager}:
            return unit.head_user_id
    return None


async def open_cycle(
    session: AsyncSession, actor: Actor, identity: IdentityClient, management: ManagementClient, cycle_id: uuid.UUID
) -> dict:
    """
    Make one appraisal per person in the cycle and open it. When Management can't say which KPI targets
    people have, the cycle opens with duties only and `kpis_available` is false.
    """
    cycle = await _cycle(session, actor.organization_id, cycle_id, lock=True)
    if cycle.status != CYCLE_DRAFT:
        raise _wrong_state("Only a draft cycle can be opened.")
    workers = await _participants(session, cycle)
    if not workers:
        raise PeopleServiceError(422, "APPRAISAL_CYCLE_EMPTY", "Nobody is in this cycle: no active person works in the units chosen.")
    targets = await management.person_targets(cycle.organization_id, cycle.period_start, cycle.period_end)
    without_manager: list[uuid.UUID] = []
    without_lines: list[uuid.UUID] = []
    for worker in workers:
        title, jd = await _job_description(session, worker)
        manager = await _manager_user_id(session, worker)
        reviewer = await _reviewer_user_id(identity, worker, worker.user_id, manager)
        lines = duty_lines(jd)
        if targets is not None and worker.user_id is not None:
            found = kpi_lines(targets.get(worker.user_id, []))
            lines += [{**line, "position": len(lines) + i} for i, line in enumerate(found)]
        appraisal = Appraisal(
            organization_id=cycle.organization_id, cycle_id=cycle.id, worker_id=worker.id, employee_user_id=worker.user_id,
            unit_id=worker.unit_id, job_title=title, job_description_id=jd.id if jd else None,
            manager_user_id=manager, reviewer_user_id=reviewer, stage=SELF if worker.user_id else MANAGER, version=1,
        )
        session.add(appraisal)
        await session.flush()
        for line in lines:
            session.add(AppraisalLine(appraisal_id=appraisal.id, **line))
        if manager is None:
            without_manager.append(worker.id)
        if not lines:
            without_lines.append(worker.id)
    cycle.status = CYCLE_OPEN
    cycle.opened_at = datetime.now(timezone.utc)
    cycle.version += 1
    await session.flush()
    return {
        "cycle": cycle_response(cycle, (await _stage_counts(session, [cycle.id]))[cycle.id]),
        "created": len(workers), "without_manager": without_manager, "without_lines": without_lines,
        "kpis_available": targets is not None,
    }


async def close_cycle(session: AsyncSession, actor: Actor, cycle_id: uuid.UUID) -> AppraisalCycleResponse:
    cycle = await _cycle(session, actor.organization_id, cycle_id, lock=True)
    if cycle.status != CYCLE_OPEN:
        raise _wrong_state("Only an open cycle can be closed.")
    unfinished = (
        await session.execute(select(func.count()).where(Appraisal.cycle_id == cycle.id, Appraisal.stage.in_(OPEN_STAGES)))
    ).scalar_one()
    if unfinished:
        raise ConflictError(f"{unfinished} appraisal(s) are not finished: finish or cancel them first.", code="APPRAISALS_UNFINISHED")
    cycle.status = CYCLE_CLOSED
    cycle.closed_at = datetime.now(timezone.utc)
    cycle.version += 1
    await session.flush()
    return cycle_response(cycle, (await _stage_counts(session, [cycle.id]))[cycle.id])


# --- Appraisals: reading --------------------------------------------------------------------------


def _name(worker: Worker) -> str:
    return f"{worker.first_name} {worker.last_name}".strip() or worker.work_email or worker.worker_code or "Employee"


def rating_label(appraisal: Appraisal) -> Optional[str]:
    rating = appraisal.final_rating or appraisal.computed_rating
    return RATING_LABELS.get(rating) if rating else None


def _line_response(line: AppraisalLine) -> AppraisalLineResponse:
    return AppraisalLineResponse(
        id=line.id, kind=line.kind, source_ref=line.source_ref, kpi_target_id=line.kpi_target_id, area=line.area,
        title=line.title, measure=line.measure, target=line.target, weight=float(line.weight),
        self_rating=line.self_rating, self_comment=line.self_comment,
        manager_rating=line.manager_rating, manager_comment=line.manager_comment,
    )


def appraisal_response(
    actor: Actor, appraisal: Appraisal, worker: Worker, cycle_name: str, lines: Optional[list[AppraisalLine]] = None
) -> AppraisalResponse:
    # The employee sees their manager's ratings only once the manager has handed them in.
    hide_manager = actor.user_id == appraisal.employee_user_id and appraisal.manager_submitted_at is None and not sees_all(actor)
    shown = []
    for line in lines or []:
        item = _line_response(line)
        if hide_manager:
            item.manager_rating, item.manager_comment = None, None
        shown.append(item)
    return AppraisalResponse(
        id=appraisal.id, cycle_id=appraisal.cycle_id, cycle_name=cycle_name,
        employee=PersonRef(worker_id=worker.id, name=_name(worker), worker_code=worker.worker_code),
        employee_user_id=appraisal.employee_user_id, unit_id=appraisal.unit_id, job_title=appraisal.job_title,
        manager_user_id=appraisal.manager_user_id, reviewer_user_id=appraisal.reviewer_user_id,
        stage=appraisal.stage, my_part=my_part(actor, appraisal),
        self_comment=appraisal.self_comment, manager_comment=None if hide_manager else appraisal.manager_comment,
        review_comment=appraisal.review_comment, hr_comment=appraisal.hr_comment,
        self_submitted_at=appraisal.self_submitted_at, manager_submitted_at=appraisal.manager_submitted_at,
        reviewed_at=appraisal.reviewed_at, finished_at=appraisal.finished_at,
        score=None if hide_manager or appraisal.score is None else float(appraisal.score),
        computed_rating=None if hide_manager else appraisal.computed_rating,
        final_rating=appraisal.final_rating, rating_label=None if hide_manager else rating_label(appraisal),
        calibration_reason=appraisal.calibration_reason,
        salary_change_id=appraisal.compensation_revision_id, bonus_id=appraisal.bonus_id,
        version=appraisal.version, lines=shown if lines is not None else None,
    )


async def _appraisal(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, lock: bool = False) -> Appraisal:
    query = select(Appraisal).where(Appraisal.id == appraisal_id, Appraisal.organization_id == actor.organization_id)
    if lock:
        query = query.with_for_update()
    appraisal = (await session.execute(query)).scalar_one_or_none()
    if appraisal is None or not (sees_all(actor) or takes_part(actor, appraisal)):
        raise _not_found("record")
    return appraisal


async def _lines(session: AsyncSession, appraisal_id: uuid.UUID) -> list[AppraisalLine]:
    return list(
        (await session.execute(select(AppraisalLine).where(AppraisalLine.appraisal_id == appraisal_id).order_by(AppraisalLine.position))).scalars()
    )


async def full_response(session: AsyncSession, actor: Actor, appraisal: Appraisal) -> AppraisalResponse:
    worker = await session.get(Worker, appraisal.worker_id)
    cycle = await session.get(AppraisalCycle, appraisal.cycle_id)
    response = appraisal_response(actor, appraisal, worker, cycle.name, await _lines(session, appraisal.id))
    change, bonus = await _pay_links(session, appraisal)
    response.salary_change_status = change.status if change else None
    response.bonus_status = bonus.status if bonus else None
    return response


async def get_appraisal(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID) -> AppraisalResponse:
    return await full_response(session, actor, await _appraisal(session, actor, appraisal_id))


ROLES = ("employee", "manager", "reviewer", "to_act")


async def list_appraisals(
    session: AsyncSession,
    actor: Actor,
    *,
    cycle_id: Optional[uuid.UUID] = None,
    stage: Optional[str] = None,
    unit_id: Optional[uuid.UUID] = None,
    worker_id: Optional[uuid.UUID] = None,
    role: Optional[str] = None,
) -> list[AppraisalResponse]:
    """Appraisals in view; `role` narrows to those the caller is the employee, manager or reviewer of, or must act on."""
    query = (
        select(Appraisal, Worker, AppraisalCycle.name)
        .join(Worker, Worker.id == Appraisal.worker_id)
        .join(AppraisalCycle, AppraisalCycle.id == Appraisal.cycle_id)
        .where(Appraisal.organization_id == actor.organization_id)
    )
    mine = or_(Appraisal.employee_user_id == actor.user_id, Appraisal.manager_user_id == actor.user_id, Appraisal.reviewer_user_id == actor.user_id)
    if not sees_all(actor):
        query = query.where(mine)
    if cycle_id is not None:
        query = query.where(Appraisal.cycle_id == cycle_id)
    if stage is not None:
        query = query.where(Appraisal.stage == stage)
    if unit_id is not None:
        query = query.where(Appraisal.unit_id == unit_id)
    if worker_id is not None:
        query = query.where(Appraisal.worker_id == worker_id)
    if role == "employee":
        query = query.where(Appraisal.employee_user_id == actor.user_id)
    elif role == "manager":
        query = query.where(Appraisal.manager_user_id == actor.user_id)
    elif role == "reviewer":
        query = query.where(Appraisal.reviewer_user_id == actor.user_id)
    elif role == "to_act":
        query = query.where(Appraisal.stage.in_(OPEN_STAGES))
    rows = (await session.execute(query.order_by(Worker.first_name, Worker.last_name, Appraisal.id))).all()
    shown = [appraisal_response(actor, a, w, name) for a, w, name in rows]
    if role == "to_act":
        shown = [row for row in shown if row.my_part is not None]
    return shown


# --- Appraisals: the steps ------------------------------------------------------------------------


def _require_part(actor: Actor, appraisal: Appraisal) -> str:
    part = my_part(actor, appraisal)
    if part is None:
        if appraisal.stage not in OPEN_STAGES:
            raise _wrong_state("This appraisal is finished.")
        raise PeopleServiceError(403, "NOT_YOUR_APPRAISAL_STEP", f"This appraisal is waiting for the {appraisal.stage} step, which is not yours.")
    return part


async def save_part(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, data) -> AppraisalResponse:
    """Save the caller's ratings and comments for the step they are at, without handing it in."""
    appraisal = await _appraisal(session, actor, appraisal_id, lock=True)
    part = _require_part(actor, appraisal)
    lines = {line.id: line for line in await _lines(session, appraisal.id)}
    if data.lines and part not in (SELF, MANAGER):
        raise ValidationFailedError("lines", "only the employee and the manager rate the lines")
    for item in data.lines:
        line = lines.get(item.id)
        if line is None:
            raise ValidationFailedError("lines", f"line {item.id} is not on this appraisal")
        prefix = "self" if part == SELF else "manager"
        if "rating" in item.model_fields_set:
            setattr(line, f"{prefix}_rating", item.rating)
        if "comment" in item.model_fields_set:
            setattr(line, f"{prefix}_comment", (item.comment or "").strip() or None)
    if "comment" in data.model_fields_set:
        field = {SELF: "self_comment", MANAGER: "manager_comment", REVIEW: "review_comment", HR: "hr_comment"}[part]
        setattr(appraisal, field, (data.comment or "").strip() or None)
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)


def score(lines: list[AppraisalLine], duties_weight_pct: Decimal) -> Optional[Decimal]:
    """The weighted average of the manager's ratings (D-A4); None when no line is rated."""
    parts = []
    for kind in (DUTY, KPI):
        rated = [(Decimal(line.weight), Decimal(line.manager_rating)) for line in lines if line.kind == kind and line.manager_rating]
        total = sum((w for w, _ in rated), Decimal(0))
        if total > 0:
            share = Decimal(duties_weight_pct) if kind == DUTY else Decimal(100) - Decimal(duties_weight_pct)
            parts.append((share, sum((w * r for w, r in rated), Decimal(0)) / total))
    shares = sum((share for share, _ in parts), Decimal(0))
    if not parts:
        return None
    if shares == 0:  # every part has a zero share: weigh them alike
        return (sum((avg for _, avg in parts), Decimal(0)) / len(parts)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return (sum((share * avg for share, avg in parts), Decimal(0)) / shares).quantize(Decimal("0.01"), ROUND_HALF_UP)


def rating_of(value: Optional[Decimal]) -> Optional[int]:
    if value is None:
        return None
    return int(value.quantize(Decimal(1), ROUND_HALF_UP))


def _unrated(lines: list[AppraisalLine], field: str) -> int:
    return sum(1 for line in lines if getattr(line, field) is None)


async def submit_part(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, data) -> AppraisalResponse:
    """Hand in the caller's step: the appraisal moves to the next one."""
    appraisal = await _appraisal(session, actor, appraisal_id, lock=True)
    part = _require_part(actor, appraisal)
    lines = await _lines(session, appraisal.id)
    now = datetime.now(timezone.utc)
    if part == SELF:
        missing = _unrated(lines, "self_rating")
        if missing:
            raise PeopleServiceError(422, "APPRAISAL_LINES_UNRATED", f"Rate every line first: {missing} left.")
        appraisal.self_submitted_at = now
        appraisal.stage = MANAGER
    elif part == MANAGER:
        missing = _unrated(lines, "manager_rating")
        if missing:
            raise PeopleServiceError(422, "APPRAISAL_LINES_UNRATED", f"Rate every line first: {missing} left.")
        cycle = await session.get(AppraisalCycle, appraisal.cycle_id)
        appraisal.score = score(lines, cycle.duties_weight_pct)
        appraisal.computed_rating = rating_of(appraisal.score)
        appraisal.manager_submitted_at = now
        appraisal.stage = REVIEW if appraisal.reviewer_user_id else HR
    elif part == REVIEW:
        appraisal.reviewed_at, appraisal.reviewed_by = now, actor.user_id
        appraisal.stage = HR
    else:
        final = data.final_rating
        if final is not None and final != appraisal.computed_rating:
            if not (data.calibration_reason or "").strip():
                raise ValidationFailedError("calibration_reason", "say why the final rating differs from the computed one")
            appraisal.final_rating, appraisal.calibration_reason = final, data.calibration_reason.strip()
        else:
            appraisal.final_rating, appraisal.calibration_reason = appraisal.computed_rating, None
        appraisal.finished_at, appraisal.finished_by = now, actor.user_id
        appraisal.stage = DONE
    if data.comment is not None:
        field = {SELF: "self_comment", MANAGER: "manager_comment", REVIEW: "review_comment", HR: "hr_comment"}[part]
        setattr(appraisal, field, data.comment.strip() or None)
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)


def _previous_stage(appraisal: Appraisal) -> Optional[str]:
    if appraisal.stage == MANAGER:
        return SELF if appraisal.employee_user_id else None
    if appraisal.stage == REVIEW:
        return MANAGER
    if appraisal.stage == HR:
        return REVIEW if appraisal.reviewer_user_id else MANAGER
    return None


async def send_back(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, reason: str) -> AppraisalResponse:
    """Return the appraisal one step, with the reason in the step's comment, so that person can change it."""
    appraisal = await _appraisal(session, actor, appraisal_id, lock=True)
    _require_part(actor, appraisal)
    back = _previous_stage(appraisal)
    if back is None:
        raise _wrong_state("There is no earlier step to send this back to.")
    note = f"Sent back: {reason.strip()}"
    if appraisal.stage == MANAGER:
        appraisal.self_submitted_at = None
        appraisal.manager_comment = note
    elif appraisal.stage == REVIEW:
        appraisal.manager_submitted_at, appraisal.score, appraisal.computed_rating = None, None, None
        appraisal.review_comment = note
    else:
        if back == MANAGER:
            appraisal.manager_submitted_at, appraisal.score, appraisal.computed_rating = None, None, None
        else:
            appraisal.reviewed_at, appraisal.reviewed_by = None, None
        appraisal.hr_comment = note
    appraisal.stage = back
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)


async def update_people(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, data) -> AppraisalResponse:
    """HR names who rates or reviews an unfinished appraisal (someone left, or nobody was found)."""
    appraisal = await _appraisal(session, actor, appraisal_id, lock=True)
    if appraisal.stage not in OPEN_STAGES:
        raise _wrong_state("This appraisal is finished.")
    changes = data.model_dump(exclude_unset=True)
    for name in ("manager_user_id", "reviewer_user_id"):
        if name in changes and changes[name] is not None and changes[name] == appraisal.employee_user_id:
            raise ValidationFailedError(name, "a person cannot rate or review their own appraisal")
    reviewer_after = changes.get("reviewer_user_id", appraisal.reviewer_user_id)
    if "manager_user_id" in changes and changes["manager_user_id"] is not None and changes["manager_user_id"] == reviewer_after:
        raise ValidationFailedError("manager_user_id", "the manager must be someone other than the reviewer")
    if "manager_user_id" in changes:
        appraisal.manager_user_id = changes["manager_user_id"]
    if "reviewer_user_id" in changes:
        reviewer = changes["reviewer_user_id"]
        if reviewer is not None and reviewer == appraisal.manager_user_id:
            raise ValidationFailedError("reviewer_user_id", "the reviewer must be someone other than the manager")
        appraisal.reviewer_user_id = reviewer
        if reviewer is None and appraisal.stage == REVIEW:
            appraisal.stage = HR
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)


async def cancel(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, reason: str) -> AppraisalResponse:
    appraisal = await _appraisal(session, actor, appraisal_id, lock=True)
    if appraisal.stage not in OPEN_STAGES:
        raise _wrong_state("Only an unfinished appraisal can be cancelled.")
    appraisal.stage = CANCELLED
    appraisal.hr_comment = f"Cancelled: {reason.strip()}"
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)


# --- Department summary (AP4) -------------------------------------------------------------------


def _group(unit_id: Optional[uuid.UUID], rows: list[Appraisal]) -> AppraisalGroupSummary:
    stages = {stage: 0 for stage in STAGE_NAMES}
    ratings = {str(r): 0 for r in RATING_LABELS}
    scores: list[Decimal] = []
    calibrated = 0
    for row in rows:
        stages[row.stage] += 1
        if row.stage == CANCELLED:
            continue
        rating = row.final_rating if row.stage == DONE else row.computed_rating
        if rating:
            ratings[str(rating)] += 1
        if row.score is not None:
            scores.append(Decimal(row.score))
        if row.stage == DONE and row.final_rating is not None and row.final_rating != row.computed_rating:
            calibrated += 1
    average = (sum(scores, Decimal(0)) / len(scores)).quantize(Decimal("0.01"), ROUND_HALF_UP) if scores else None
    return AppraisalGroupSummary(
        unit_id=unit_id, total=len(rows), stages=stages, ratings=ratings, rated=sum(ratings.values()),
        average_score=float(average) if average is not None else None, calibrated=calibrated,
    )


async def cycle_summary(session: AsyncSession, actor: Actor, cycle_id: uuid.UUID) -> AppraisalCycleSummary:
    """
    Stages, ratings and average score of a cycle, per unit and overall: every appraisal for HR; for a manager
    or reviewer, those they rate or review (never their own, whose manager ratings may still be hidden).
    """
    cycle = await _cycle(session, actor.organization_id, cycle_id)
    query = select(Appraisal).where(Appraisal.cycle_id == cycle.id, Appraisal.organization_id == actor.organization_id)
    complete = sees_all(actor)
    if not complete:
        query = query.where(
            or_(Appraisal.manager_user_id == actor.user_id, Appraisal.reviewer_user_id == actor.user_id),
            or_(Appraisal.employee_user_id.is_(None), Appraisal.employee_user_id != actor.user_id),
        )
    rows = list((await session.execute(query)).scalars())
    if not complete and not rows:
        raise _not_found("cycle")
    by_unit: dict[Optional[uuid.UUID], list[Appraisal]] = {}
    for row in rows:
        by_unit.setdefault(row.unit_id, []).append(row)
    units = [_group(unit_id, members) for unit_id, members in by_unit.items()]
    units.sort(key=lambda group: (group.unit_id is None, str(group.unit_id)))
    return AppraisalCycleSummary(cycle_id=cycle.id, complete=complete, overall=_group(None, rows), units=units)


# --- Link to pay (AP5) ----------------------------------------------------------------------------

# A salary request or bonus in these states still stands, so the appraisal can't ask for another.
STANDING_CHANGES = ("pending", "approved", "applied")
STANDING_BONUSES = ("pending", "approved", "paid")


async def _pay_links(session: AsyncSession, appraisal: Appraisal) -> tuple[Optional[RoleChange], Optional[BonusDisbursement]]:
    change = await session.get(RoleChange, appraisal.compensation_revision_id) if appraisal.compensation_revision_id else None
    bonus = await session.get(BonusDisbursement, appraisal.bonus_id) if appraisal.bonus_id else None
    return change, bonus


async def _finished(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID) -> tuple[Appraisal, str]:
    """The finished appraisal, locked, and the default reason for what it leads to."""
    appraisal = await _appraisal(session, actor, appraisal_id, lock=True)
    if appraisal.stage != DONE:
        raise _wrong_state("Only a finished appraisal leads to a raise or a bonus.")
    cycle = await session.get(AppraisalCycle, appraisal.cycle_id)
    label = rating_label(appraisal)
    return appraisal, f"{cycle.name} appraisal" + (f": {label}" if label else "")


def _already(kind: str, status: str) -> PeopleServiceError:
    return PeopleServiceError(409, "APPRAISAL_PAY_LINKED", f"This appraisal already has a {kind} ({status}).")


async def propose_salary_revision(
    session: AsyncSession, actor: Actor, identity: IdentityClient, approvals: RoleChangeApprovals,
    appraisal_id: uuid.UUID, data,
) -> AppraisalResponse:
    """
    Ask for the raise a finished appraisal leads to, through the usual salary revision (a role change others
    approve). A rejected or cancelled request can be replaced; a standing one can't.
    """
    appraisal, reason = await _finished(session, actor, appraisal_id)
    change, _ = await _pay_links(session, appraisal)
    if change is not None and change.status in STANDING_CHANGES:
        raise _already("salary revision", change.status)
    revision = CompensationRevisionCreate(
        revision_type=data.revision_type, previous_annual_ctc=Decimal(0), increment_pct=data.increment_pct,
        increment_flat_amount=data.increment_flat_amount, new_annual_ctc=data.new_annual_ctc,
        effective_date=data.effective_date, notes=(data.notes or "").strip() or reason,
    )
    change = await role_changes.request_salary_revision(session, actor, identity, appraisal.worker_id, revision, approvals)
    appraisal.compensation_revision_id = change.id
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)


async def award_bonus(session: AsyncSession, actor: Actor, appraisal_id: uuid.UUID, data) -> AppraisalResponse:
    """Award the performance bonus a finished appraisal leads to; someone else approves it, as any bonus."""
    appraisal, reason = await _finished(session, actor, appraisal_id)
    _, bonus = await _pay_links(session, appraisal)
    if bonus is not None and bonus.status in STANDING_BONUSES:
        raise _already("bonus", bonus.status)
    actor.require_permission(permissions.COMPENSATION_MANAGE)
    refuse_self_decision(actor, await worker_in_scope(session, actor, appraisal.worker_id, permissions.COMPENSATION_MANAGE), "bonus")
    bonus = await progression_service.award_bonus(
        session, actor.organization_id, appraisal.worker_id, actor.user_id,
        BonusDisbursementCreate(
            bonus_type="performance", amount=data.amount, currency=data.currency, payout_month=data.payout_month,
            reason=(data.reason or "").strip() or reason,
        ),
    )
    appraisal.bonus_id = bonus.id
    appraisal.version += 1
    await session.flush()
    return await full_response(session, actor, appraisal)
