from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import case, exists, func, or_, select

from dependencies import CurrentActor, DatabaseSession, get_identity_client, verify_internal_caller
from exceptions import PeopleServiceError, PermissionDeniedError, ValidationFailedError, WorkerNotFoundError
from models import LeaveRequest, Worker
from models.worker_post import WorkerPost
import permissions
from schemas.absence_feed import AbsenceListResponse, AbsenceRow
from schemas.report_rows import ReportRowsResponse
from schemas.subject_access import SubjectAccessResponse
from schemas.team_cost import (
    DateRange,
    TeamCostItemOut,
    TeamCostRequest,
    TeamCostResponse,
    WorkerCodeRef,
    WorkerNameRef,
    WorkerNamesResponse,
    WorkersByCodeRequest,
    WorkersByCodeResponse,
)
from services import team_cost
from services.access_scope import worker_in_scope
from services.identity_client import IdentityClient
from services.leave_service import is_half_day_request
from services.report_rows import list_leave_report_rows

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])

EMPLOYEE_SUBJECT = "people.employee"


@router.get(
    "/subject-access/{subject_type}/{subject_id}",
    response_model=SubjectAccessResponse,
    summary="May the caller see / attach documents to this employee? (internal)",
    description=(
        "Asked by the documents service with the user's forwarded credentials. 200 when allowed; "
        "404 for an unknown or other-organization employee, 403 without the permission."
    ),
)
async def get_subject_access(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    action: Literal["read", "attach"] = Query("read"),
) -> SubjectAccessResponse:
    if subject_type != EMPLOYEE_SUBJECT:
        raise WorkerNotFoundError()
    if action == "attach":
        if not (actor.has(permissions.EMPLOYEE_MANAGE) or actor.has(permissions.TRAINING_MANAGE)):
            raise PermissionDeniedError(permissions.EMPLOYEE_MANAGE)
        worker = await worker_in_scope(
            session, actor, subject_id, permissions.EMPLOYEE_MANAGE, permissions.TRAINING_MANAGE
        )
    else:
        if not actor.has(permissions.EMPLOYEE_READ):
            raise PermissionDeniedError(permissions.EMPLOYEE_READ)
        worker = await worker_in_scope(session, actor, subject_id, permissions.EMPLOYEE_READ)  # 404 outside the caller's reach
    return SubjectAccessResponse(
        type=subject_type,
        id=worker.id,
        organization_id=worker.organization_id,
        label=f"{worker.first_name} {worker.last_name}".strip(),
    )


@router.get(
    "/absences",
    response_model=AbsenceListResponse,
    summary="Approved absences overlapping a window (internal)",
    description=(
        "Read by the management service's capacity ledger. Only approved leave of workers with a "
        "login (user_id) is returned, since that is how management identifies a person. "
        "A one-day request of half a day is flagged half_day."
    ),
)
async def list_absences(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
) -> AbsenceListResponse:
    if to_date < from_date:
        raise ValidationFailedError("to", "'to' must not be before 'from'.")
    rows = (
        await session.execute(
            select(
                Worker.user_id,
                LeaveRequest.start_date,
                LeaveRequest.end_date,
                LeaveRequest.days_count,
                LeaveRequest.day_part,
                LeaveRequest.minutes,
            )
            .join(Worker, Worker.id == LeaveRequest.worker_id)
            .where(
                LeaveRequest.organization_id == organization_id,
                LeaveRequest.status == "approved",
                LeaveRequest.start_date <= to_date,
                LeaveRequest.end_date >= from_date,
                Worker.user_id.is_not(None),
            )
            .order_by(LeaveRequest.start_date, Worker.user_id)
        )
    ).all()
    return AbsenceListResponse(
        data=[
            AbsenceRow(
                user_id=user_id,
                starts_on=start,
                ends_on=end,
                half_day=is_half_day_request(day_part or "full_day", start, end, days),
                minutes=minutes if day_part == "short_leave" else None,
            )
            for user_id, start, end, days, day_part, minutes in rows
        ]
    )


@router.get(
    "/report-rows/{source}",
    response_model=ReportRowsResponse,
    summary="Leave report rows scoped by the caller's list-screen visibility (internal, RB-4c)",
)
async def list_report_rows(
    source: str,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    user_id: uuid.UUID = Query(...),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    leave_type: Optional[str] = Query(None),
    after: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
    identity: IdentityClient = Depends(get_identity_client),
) -> ReportRowsResponse:
    if source != "leave":
        raise PeopleServiceError(404, "NOT_FOUND", f"No such report source '{source}'")
    actor = await identity.resolve_user_grants(user_id, organization_id)
    rows, next_after = await list_leave_report_rows(
        session,
        organization_id,
        actor,
        identity=identity,
        from_date=from_date,
        to_date=to_date,
        status=status,
        department=department,
        leave_type=leave_type,
        after=after,
        limit=limit,
    )
    return ReportRowsResponse(rows=rows, next_after=next_after)


class PositionHolderRef(BaseModel):
    worker_id: uuid.UUID
    user_id: uuid.UUID
    unit_id: Optional[uuid.UUID] = None
    post_type: str


class PositionHoldersResponse(BaseModel):
    position_id: uuid.UUID
    data: list[PositionHolderRef]


@router.get(
    "/positions/{position_id}/holders",
    response_model=PositionHoldersResponse,
    summary="Active login users holding a budgeted position (internal)",
)
async def get_position_holders(
    position_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> PositionHoldersResponse:
    """Delivery asks People who holds position X when assigning tasks by role (`assignee_rule`)."""
    rows = (
        await session.execute(
            select(Worker.id, Worker.user_id, WorkerPost.unit_id, WorkerPost.post_type)
            .join(WorkerPost, WorkerPost.worker_id == Worker.id)
            .where(
                Worker.organization_id == organization_id,
                Worker.status.notin_(("exited", "terminated")),
                Worker.user_id.is_not(None),
                WorkerPost.organization_id == organization_id,
                WorkerPost.position_id == position_id,
                WorkerPost.status == "active",
            )
            .order_by(
                case((WorkerPost.post_type == "primary", 0), else_=1),
                WorkerPost.start_date.asc(),
                Worker.id.asc(),
            )
        )
    ).all()
    return PositionHoldersResponse(
        position_id=position_id,
        data=[
            PositionHolderRef(worker_id=wid, user_id=uid, unit_id=unit_id, post_type=post_type)
            for wid, uid, unit_id, post_type in rows
            if uid is not None
        ],
    )


@router.post(
    "/workers/by-code",
    response_model=WorkersByCodeResponse,
    summary="Employees by employee code (internal)",
    description=(
        "Delivery reads a project team file's employee column with it. Codes match ignoring capitals and spaces; "
        "people without a login and people who have left are included. Codes nobody has are left out."
    ),
)
async def workers_by_code(body: WorkersByCodeRequest, session: DatabaseSession) -> WorkersByCodeResponse:
    wanted = list(dict.fromkeys(c.strip().lower() for c in body.codes if c.strip()))
    if not wanted:
        return WorkersByCodeResponse(data=[])
    rows = (
        await session.execute(
            select(
                Worker.id, Worker.worker_code, Worker.first_name, Worker.last_name, Worker.user_id, Worker.status,
                Worker.last_working_date,
            ).where(
                Worker.organization_id == body.organization_id,
                func.lower(func.trim(Worker.worker_code)).in_(wanted),
            )
        )
    ).all()
    return WorkersByCodeResponse(
        data=[
            WorkerCodeRef(
                code=code, worker_id=wid, name=f"{first} {last}".strip(), has_login=user_id is not None,
                left=status in ("exited", "terminated"), last_working_date=last_day,
            )
            for wid, code, first, last, user_id, status, last_day in rows
        ]
    )


@router.get(
    "/workers/names",
    response_model=WorkerNamesResponse,
    summary="Employees' names and codes by id (internal)",
    description=(
        "The project money view names the people whose cost it lists, only to a caller who may see pay. `worker_id` "
        "is repeated for several (at most 200). No pay is in this answer."
    ),
)
async def workers_names(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    worker_id: list[uuid.UUID] = Query(...),
) -> WorkerNamesResponse:
    wanted = list(dict.fromkeys(worker_id))
    if len(wanted) > 200:
        raise ValidationFailedError("worker_id", "Ask for at most 200 employees at a time.")
    rows = (
        await session.execute(
            select(Worker.id, Worker.worker_code, Worker.first_name, Worker.last_name).where(
                Worker.organization_id == organization_id, Worker.id.in_(wanted)
            )
        )
    ).all()
    return WorkerNamesResponse(
        data=[WorkerNameRef(worker_id=wid, name=f"{first} {last}".strip(), code=code) for wid, code, first, last in rows]
    )


@router.post(
    "/team-costs",
    response_model=TeamCostResponse,
    summary="What people on projects cost over periods (internal)",
    description=(
        "Delivery asks for the cost of each item (worker, period, share of their time): annual CTC / 12 x share, by "
        "calendar month and days, using the salary in force each day. Answers per item: total, and the date ranges "
        "with no salary or a salary in another currency than the item's. At most 500 items; no end date means "
        "up to today in India. The answer is pay: only the internal token reaches it."
    ),
)
async def team_costs(body: TeamCostRequest, session: DatabaseSession) -> TeamCostResponse:
    items = []
    for item in body.items:
        if item.to_date is not None and item.to_date < item.from_date:
            raise ValidationFailedError("to", f"Item '{item.key}': 'to' must not be before 'from'.")
        items.append(team_cost.Item(item.key, item.worker_id, item.from_date, item.to_date, item.share_pct, item.currency))
    if len({i.key for i in items}) != len(items):
        raise ValidationFailedError("items", "Each item needs its own key.")
    answers = await team_cost.costs(session, body.organization_id, items)
    return TeamCostResponse(
        data=[
            TeamCostItemOut(
                key=a.key, total=str(a.total), currency=a.currency, complete=a.complete,
                no_salary=[DateRange(from_date=s, to_date=e) for s, e in a.no_salary],
                other_currency=[DateRange(from_date=s, to_date=e) for s, e in a.other_currency],
            )
            for a in answers
        ]
    )


class WithoutLoginCountResponse(BaseModel):
    count: int


@router.get(
    "/workers/without-login-count",
    response_model=WithoutLoginCountResponse,
    summary="Count active workers without a login (internal)",
    description=(
        "Communication shows how many active employees cannot see an announcement because they have "
        "no login (user_id is null). Exited workers are excluded. When `unit_id` is given, counts "
        "workers whose home unit or an active post is in any of those units."
    ),
)
async def count_workers_without_login(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    unit_id: Optional[list[uuid.UUID]] = Query(None, max_length=500),
) -> WithoutLoginCountResponse:
    conditions = [
        Worker.organization_id == organization_id,
        Worker.status != "exited",
        Worker.user_id.is_(None),
    ]
    if unit_id:
        unique_units = list(dict.fromkeys(unit_id))
        has_post_in_unit = exists().where(
            WorkerPost.worker_id == Worker.id,
            WorkerPost.organization_id == organization_id,
            WorkerPost.status == "active",
            WorkerPost.unit_id.in_(unique_units),
        )
        conditions.append(or_(Worker.unit_id.in_(unique_units), has_post_in_unit))
    count = await session.scalar(select(func.count(Worker.id)).where(*conditions))
    return WithoutLoginCountResponse(count=count or 0)
