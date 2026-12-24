from datetime import date
from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select

from dependencies import CurrentActor, DatabaseSession, People, PeopleHr, Revenue, SubjectCleanup, verify_internal_caller
from exceptions import SubjectNotFoundError, ValidationFailedError
from models.financial import CostEntry
from models.task_tracking import TimeEntry
from models.team_cost import WorkUnitTeamCost
from models.work_unit import WorkUnit, WorkUnitMember
from schemas.activity_tasks import ActivityTaskComplete, ActivityTaskCreate, ActivityTaskResult
from schemas.cost_feed import CostEntryFeedResponse, CostEntryFeedRow
from schemas.effort_feed import EffortListResponse, EffortRow
from schemas.linked_tasks import (
    LinkedTaskCloseRequest,
    LinkedTaskCloseResult,
    LinkedTaskResult,
    LinkedTaskUpsertRequest,
)
from schemas.report_rows import ReportRowsResponse, WorkUnitNameRef, WorkUnitNamesResponse
from schemas.deletion import InternalSubjectImpact
from schemas.project_import import (
    ProjectImportResolveResponse,
    ProjectImportStatus,
    ProjectImportStatusResponse,
    ResolvedProjectCode,
)
from schemas.subject_access import SubjectAccessResponse
from services import activity_tasks, project_import, project_import_resolve, subject_cleanup
from services.assignee_rules import reassign_tasks_for_holder_change
from services.linked_tasks import close_linked_task, upsert_linked_task
from services.contract_end import ContractWorkEnd, ContractWorkEnded, end_contract_work
from services.settings import initialize_new_organization
from services.subject_recurring import (
    SubjectRecurringSyncRequest,
    SubjectRecurringSyncResponse,
    sync_subject_recurring_rules,
)
from services.report_rows import DateField, list_task_report_rows
from services.subject_access_service import check_subject_access

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.get(
    "/subject-access/{subject_type}/{subject_id}",
    response_model=SubjectAccessResponse,
    summary="May the caller see / attach documents to this record? (internal)",
    description=(
        "Asked by the documents service with the user's forwarded credentials. 200 when allowed; "
        "404 for an unknown or other-organization record, 403 without the permission, "
        "409 SUBJECT_LOCKED when the record is closed to new files."
    ),
)
async def get_subject_access(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    action: Literal["read", "attach"] = Query("read"),
) -> SubjectAccessResponse:
    return await check_subject_access(session, actor, subject_type, subject_id, action)


@router.get(
    "/effort",
    response_model=EffortListResponse,
    summary="Logged effort by person, day and billable flag (internal)",
    description=(
        "Read by the management service's capacity ledger. Minutes are summed per user, work date "
        "and billable flag over the window. Every time entry is task work, so all of it is productive."
    ),
)
async def list_effort(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
) -> EffortListResponse:
    if to_date < from_date:
        raise ValidationFailedError("to", "'to' must not be before 'from'.")
    rows = (
        await session.execute(
            select(TimeEntry.user_id, TimeEntry.work_date, TimeEntry.billable, func.sum(TimeEntry.minutes))
            .where(
                TimeEntry.organization_id == organization_id,
                TimeEntry.work_date >= from_date,
                TimeEntry.work_date <= to_date,
            )
            .group_by(TimeEntry.user_id, TimeEntry.work_date, TimeEntry.billable)
            .order_by(TimeEntry.work_date, TimeEntry.user_id)
        )
    ).all()
    return EffortListResponse(
        data=[
            EffortRow(user_id=user_id, day=day, minutes=int(minutes), billable=billable, productive=True)
            for user_id, day, billable, minutes in rows
        ]
    )


@router.get(
    "/cost-entries",
    response_model=CostEntryFeedResponse,
    summary="Project cost entries for Management budget actuals (internal, C7)",
    description=(
        "Read by Management to mirror Delivery cost entries into project BudgetActual rows. "
        "Every entry's `id` (or `source_event_id`) is stable for idempotent mirroring."
    ),
)
async def list_cost_entries(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
    project_id: Optional[uuid.UUID] = Query(None),
    work_unit_id: Optional[uuid.UUID] = Query(None),
) -> CostEntryFeedResponse:
    if to_date < from_date:
        raise ValidationFailedError("to", "'to' must not be before 'from'.")
    if project_id is not None and work_unit_id is not None and project_id != work_unit_id:
        raise ValidationFailedError("project_id", "project_id and work_unit_id must match when both are provided.")
    resolved_project_id = project_id if project_id is not None else work_unit_id
    query = (
        select(CostEntry)
        .join(WorkUnit, WorkUnit.id == CostEntry.work_unit_id)
        .where(
            WorkUnit.organization_id == organization_id,
            CostEntry.occurred_on >= from_date,
            CostEntry.occurred_on <= to_date,
        )
        .order_by(CostEntry.occurred_on, CostEntry.id)
    )
    if resolved_project_id is not None:
        query = query.where(CostEntry.work_unit_id == resolved_project_id)
    entries = (await session.execute(query)).scalars().all()
    return CostEntryFeedResponse(
        data=[
            CostEntryFeedRow(
                id=entry.id,
                project_id=entry.work_unit_id,
                work_unit_id=entry.work_unit_id,
                category=entry.category,
                amount=float(entry.amount),
                currency=entry.currency,
                occurred_on=entry.occurred_on,
                source_type=entry.source_type,
                source_ref=entry.source_ref,
                source_event_id=entry.source_event_id,
            )
            for entry in entries
        ]
    )


@router.post(
    "/tasks",
    response_model=ActivityTaskResult,
    status_code=status.HTTP_201_CREATED,
    summary="A personal task for an activity on a revenue record (internal)",
    description=(
        "Asked by revenue with the user's forwarded credentials when they log a call: a task about the "
        "record for the caller, under their home team (a personal task); done at once with `completion` (and its follow-up "
        "scheduled when asked). Needs delivery.task.write or delivery.task.personal."
    ),
)
async def create_activity_task(
    payload: ActivityTaskCreate, session: DatabaseSession, actor: CurrentActor, people: People
) -> ActivityTaskResult:
    result = await activity_tasks.record_task(session, actor, payload, people)
    await session.commit()
    return result


@router.post(
    "/tasks/{task_id}/completion",
    response_model=ActivityTaskResult,
    summary="Finish the caller's own task with an activity (internal)",
    description=(
        "Asked by revenue with the user's forwarded credentials: one of the caller's open tasks about "
        "the record is finished with the call. 403 NOT_ASSIGNEE for someone else's task, 422 "
        "TASK_NOT_ABOUT_RECORD for a task about another record, 409 TASK_NEEDS_REVIEW for one that "
        "goes for review."
    ),
)
async def complete_activity_task(
    task_id: uuid.UUID, payload: ActivityTaskComplete, session: DatabaseSession, actor: CurrentActor, people: People
) -> ActivityTaskResult:
    result = await activity_tasks.complete_task(session, actor, task_id, payload, people)
    await session.commit()
    return result


@router.get(
    "/work-units/names",
    response_model=WorkUnitNamesResponse,
    summary="Readable project names for work unit IDs (internal)",
)
async def list_work_unit_names(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    id: list[uuid.UUID] = Query(...),
) -> WorkUnitNamesResponse:
    wanted = list(dict.fromkeys(id))[:200]
    if not wanted:
        return WorkUnitNamesResponse(data=[])
    rows = (
        await session.execute(
            select(WorkUnit.id, WorkUnit.name).where(
                WorkUnit.organization_id == organization_id,
                WorkUnit.id.in_(wanted),
            )
        )
    ).all()
    return WorkUnitNamesResponse(data=[WorkUnitNameRef(id=wu_id, name=wu_name) for wu_id, wu_name in rows])


class WorkUnitRef(BaseModel):
    id: uuid.UUID
    name: str
    client_id: Optional[uuid.UUID] = None


class WorkUnitRefsResponse(BaseModel):
    data: list[WorkUnitRef]


class WorkUnitMembershipsResponse(BaseModel):
    data: list[uuid.UUID]


@router.get(
    "/work-units/refs",
    response_model=WorkUnitRefsResponse,
    summary="Project names and customer IDs for work unit IDs, or for a contract's projects (internal)",
    description="Revenue asks with `contract_id` for the projects made from a contract (ad spend billed on it, B4).",
)
async def list_work_unit_refs(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    id: Optional[list[uuid.UUID]] = Query(None),
    contract_id: Optional[uuid.UUID] = Query(None),
) -> WorkUnitRefsResponse:
    wanted = list(dict.fromkeys(id or []))[:200]
    if not wanted and contract_id is None:
        return WorkUnitRefsResponse(data=[])
    query = select(WorkUnit.id, WorkUnit.name, WorkUnit.client_id).where(WorkUnit.organization_id == organization_id)
    if wanted:
        query = query.where(WorkUnit.id.in_(wanted))
    if contract_id is not None:
        query = query.where(WorkUnit.contract_id == contract_id)
    rows = (await session.execute(query)).all()
    return WorkUnitRefsResponse(
        data=[WorkUnitRef(id=wu_id, name=wu_name, client_id=client_id) for wu_id, wu_name, client_id in rows]
    )


class WorkUnitCodeRef(WorkUnitRef):
    code: str


class WorkUnitCodeRefsResponse(BaseModel):
    data: list[WorkUnitCodeRef]


@router.get(
    "/work-units/by-code",
    response_model=WorkUnitCodeRefsResponse,
    summary="Projects by their code, with name and customer (internal)",
    description=(
        "Money reads a payment file's project column with it. `code` is a project code (any capitals), repeated for "
        "several (at most 200); codes no project has are left out."
    ),
)
async def list_work_units_by_code(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    code: list[str] = Query(...),
) -> WorkUnitCodeRefsResponse:
    wanted = list(dict.fromkeys(c.strip().lower() for c in code if c.strip()))[:200]
    if not wanted:
        return WorkUnitCodeRefsResponse(data=[])
    rows = (
        await session.execute(
            select(WorkUnit.id, WorkUnit.name, WorkUnit.client_id, WorkUnit.code).where(
                WorkUnit.organization_id == organization_id, func.lower(WorkUnit.code).in_(wanted)
            )
        )
    ).all()
    return WorkUnitCodeRefsResponse(
        data=[WorkUnitCodeRef(id=wu_id, name=name, client_id=client_id, code=wu_code) for wu_id, name, client_id, wu_code in rows]
    )


@router.get(
    "/project-imports/status",
    response_model=ProjectImportStatusResponse,
    summary="State and counts of project and team imports (internal)",
    description=(
        "Revenue reads it to say how a file that holds several kinds of data is going. `id` is an import id, repeated for "
        "several (at most 200); an id that is not this organization's is left out, as is one that does not exist. "
        "Counts and state only: no rows, no amounts."
    ),
)
async def list_project_import_status(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    id: list[uuid.UUID] = Query(..., max_length=200),
) -> ProjectImportStatusResponse:
    data: list[ProjectImportStatus] = []
    for import_id in dict.fromkeys(id):
        try:
            job = await project_import.get(session, organization_id, import_id)
        except project_import.ProjectImportNotFoundError:
            continue
        summary = await project_import.to_response(session, job)
        data.append(
            ProjectImportStatus(
                id=job.id, kind=job.kind, status=job.status, total_rows=job.total_rows, checked_rows=summary.checked_rows,
                error_rows=summary.error_rows, created=job.created, updated=job.updated, skipped=job.skipped, failure=job.failure,
            )
        )
    return ProjectImportStatusResponse(data=data)


@router.get(
    "/project-imports/{import_id}/resolve",
    response_model=ProjectImportResolveResponse,
    summary="What a projects import makes of project codes (internal)",
    description=(
        "Money reads a payment or cost file's project column with it while the projects of the same file are only checked, "
        "and again once they are imported. `code` is a project code or the external reference its row gave it (any "
        "capitals), repeated for several, at most 200 a call (more is a 422). Each answer is one of: will_be_added (the "
        "import adds that project; client_id is its customer when already known, customer_pending says the customer is "
        "only in the file), exists (work_unit_id is the project: one already there that the row matches, or the one the "
        "import made), has_errors (its row has an error, or two rows claim the code) or unknown (not in the import: the "
        "caller looks the code up itself). row_no is the line in the original file. 404 when the import is not this "
        "organization's, or is not a projects import."
    ),
)
async def resolve_project_import_codes(
    import_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    code: list[str] = Query(default=[], max_length=project_import_resolve.MAX_CODES),
) -> ProjectImportResolveResponse:
    resolution = await project_import_resolve.resolve(session, organization_id, import_id, code)
    return ProjectImportResolveResponse(
        import_id=resolution.job.id,
        import_status=resolution.job.status,
        total_rows=resolution.job.total_rows,
        checked_rows=resolution.checked_rows,
        data=[
            ResolvedProjectCode(
                code=a.code, status=a.status, row_no=a.row_no, work_unit_id=a.work_unit_id, project_code=a.project_code,
                project_name=a.project_name, currency=a.currency, client_id=a.client_id, customer_pending=a.customer_pending,
                message=a.message,
            )
            for a in resolution.answers
        ],
    )


class TeamCostInput(BaseModel):
    id: uuid.UUID
    work_unit_id: uuid.UUID
    worker_id: uuid.UUID
    valid_from: date
    valid_to: Optional[date] = None
    share_pct: str
    # Pay: a cost given instead of the calculation, "0.00" with two places; null when the cost is worked out from salary.
    amount: Optional[str] = None
    currency: str


class TeamCostInputsResponse(BaseModel):
    data: list[TeamCostInput]


@router.get(
    "/work-units/team-costs",
    response_model=TeamCostInputsResponse,
    summary="Team cost inputs of projects (internal)",
    description=(
        "The money view of a project reads who was on it, when, their share and any amount given, and asks People for "
        "the cost. `work_unit_id` is repeated for several projects (at most 200). These rows are not project members: "
        "they give no access and are not the Team tab. The answer is pay: only the internal token reaches it."
    ),
)
async def list_team_cost_inputs(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    work_unit_id: list[uuid.UUID] = Query(...),
) -> TeamCostInputsResponse:
    wanted = list(dict.fromkeys(work_unit_id))
    if len(wanted) > 200:
        raise ValidationFailedError("work_unit_id", "Ask for at most 200 projects at a time.")
    rows = (
        await session.execute(
            select(WorkUnitTeamCost)
            .where(WorkUnitTeamCost.organization_id == organization_id, WorkUnitTeamCost.work_unit_id.in_(wanted))
            .order_by(WorkUnitTeamCost.work_unit_id, WorkUnitTeamCost.valid_from, WorkUnitTeamCost.id)
        )
    ).scalars()
    return TeamCostInputsResponse(
        data=[
            TeamCostInput(
                id=r.id, work_unit_id=r.work_unit_id, worker_id=r.worker_id, valid_from=r.valid_from, valid_to=r.valid_to,
                share_pct=f"{r.share_pct:.2f}", amount=f"{r.amount:.2f}" if r.amount is not None else None, currency=r.currency,
            )
            for r in rows
        ]
    )


MAX_WORKSTREAMS_PER_PROJECT = 50
MAX_WORKSTREAM_DEPTH = 10


class WorkstreamFact(BaseModel):
    id: uuid.UUID
    contract_id: Optional[uuid.UUID] = None
    has_price: bool = False


class ProjectWorkstreams(BaseModel):
    work_unit_id: uuid.UUID
    workstreams: list[WorkstreamFact]
    too_many: bool = False


class ProjectWorkstreamsResponse(BaseModel):
    data: list[ProjectWorkstreams]


@router.get(
    "/work-units/workstreams",
    response_model=ProjectWorkstreamsResponse,
    summary="The workstreams of projects, at every depth (internal, project money view)",
    description=(
        "A project's money includes its workstreams', whoever may see them, so the money view needs all of them. "
        "`work_unit_id` is repeated for several projects (at most 200). Each workstream is answered with its contract and "
        "whether it has its own agreed price (never the price itself, never its name). A project with more than "
        f"{MAX_WORKSTREAMS_PER_PROJECT} workstreams is answered `too_many` with none listed: nothing is cut silently."
    ),
)
async def list_project_workstreams(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    work_unit_id: list[uuid.UUID] = Query(...),
) -> ProjectWorkstreamsResponse:
    wanted = list(dict.fromkeys(work_unit_id))
    if len(wanted) > 200:
        raise ValidationFailedError("work_unit_id", "Ask for at most 200 projects at a time.")
    found: dict[uuid.UUID, list[WorkstreamFact]] = {w: [] for w in wanted}
    root_of: dict[uuid.UUID, uuid.UUID] = {w: w for w in wanted}
    level = list(wanted)
    for _ in range(MAX_WORKSTREAM_DEPTH):  # one query per level of depth, whatever the number of projects
        if not level:
            break
        rows = (
            await session.execute(
                select(WorkUnit.id, WorkUnit.parent_work_unit_id, WorkUnit.contract_id, WorkUnit.agreed_price)
                .where(WorkUnit.organization_id == organization_id, WorkUnit.parent_work_unit_id.in_(level))
            )
        ).all()
        level = []
        for unit_id, parent_id, contract_id, price in rows:
            root = root_of[parent_id]
            root_of[unit_id] = root
            found[root].append(WorkstreamFact(id=unit_id, contract_id=contract_id, has_price=price is not None))
            level.append(unit_id)
    too_deep = {root_of[unit] for unit in level}  # still had children after the deepest level read
    data = []
    for work_unit in wanted:
        facts = found[work_unit]
        if len(facts) > MAX_WORKSTREAMS_PER_PROJECT or work_unit in too_deep:
            data.append(ProjectWorkstreams(work_unit_id=work_unit, workstreams=[], too_many=True))
        else:
            data.append(ProjectWorkstreams(work_unit_id=work_unit, workstreams=facts))
    return ProjectWorkstreamsResponse(data=data)


class ContractProjectCount(BaseModel):
    contract_id: uuid.UUID
    projects: int


class ContractProjectCountsResponse(BaseModel):
    data: list[ContractProjectCount]


@router.get(
    "/contracts/project-counts",
    response_model=ContractProjectCountsResponse,
    summary="How many projects were made from each contract (internal, project money view)",
    description=(
        "A contract's billing is shared equally between the projects made from it, whoever may see them, so the "
        "money view needs the count of all of them. `contract_id` is repeated for several contracts (at most 200); "
        "a contract with no project is answered with 0. Workstreams are not counted: they copy their project's contract."
    ),
)
async def list_contract_project_counts(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    contract_id: list[uuid.UUID] = Query(...),
) -> ContractProjectCountsResponse:
    wanted = list(dict.fromkeys(contract_id))
    if len(wanted) > 200:
        raise ValidationFailedError("contract_id", "Ask for at most 200 contracts at a time.")
    rows = (
        await session.execute(
            select(WorkUnit.contract_id, func.count())
            .where(
                WorkUnit.organization_id == organization_id, WorkUnit.contract_id.in_(wanted),
                WorkUnit.parent_work_unit_id.is_(None),  # workstreams copy their project's contract; they are not projects
            )
            .group_by(WorkUnit.contract_id)
        )
    ).all()
    counted = {cid: int(count) for cid, count in rows}
    return ContractProjectCountsResponse(data=[ContractProjectCount(contract_id=c, projects=counted.get(c, 0)) for c in wanted])


@router.put(
    "/contracts/{contract_id}/work-end",
    response_model=ContractWorkEnded,
    summary="A retainer ends: its projects and their repeating work stop on that day (internal, B7)",
)
async def put_contract_work_end(
    contract_id: uuid.UUID, payload: ContractWorkEnd, session: DatabaseSession
) -> ContractWorkEnded:
    result = await end_contract_work(session, contract_id, payload)
    await session.commit()
    return result


@router.get(
    "/work-unit-memberships",
    response_model=WorkUnitMembershipsResponse,
    summary="Work unit IDs where the user is an active team member or manager (internal)",
)
async def list_work_unit_memberships(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    user_id: uuid.UUID = Query(...),
) -> WorkUnitMembershipsResponse:
    today = date.today()
    on_the_team = select(WorkUnitMember.work_unit_id).where(
        WorkUnitMember.user_id == user_id,
        or_(WorkUnitMember.valid_to.is_(None), WorkUnitMember.valid_to >= today),
    )
    rows = (
        await session.execute(
            select(WorkUnit.id).where(
                WorkUnit.organization_id == organization_id,
                or_(WorkUnit.manager_user_id == user_id, WorkUnit.id.in_(on_the_team)),
            )
        )
    ).scalars().all()
    return WorkUnitMembershipsResponse(data=list(rows))


@router.get(
    "/report-rows/{source}",
    response_model=ReportRowsResponse,
    summary="Task report rows with list-screen visibility rules applied (internal, RB-4b)",
)
async def list_report_rows(
    source: str,
    session: DatabaseSession,
    people: People,
    organization_id: uuid.UUID = Query(...),
    user_id: uuid.UUID = Query(...),
    date_field: DateField = Query("due"),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    team: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    assignee: Optional[str] = Query(None),
    after: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=1000),
) -> ReportRowsResponse:
    if source != "tasks":
        raise SubjectNotFoundError()
    actor = await people.resolve_user_grants(user_id, organization_id)
    rows, next_after = await list_task_report_rows(
        session,
        organization_id,
        actor,
        identity=people,
        date_field=date_field,
        from_date=from_date,
        to_date=to_date,
        team=team,
        status=status,
        assignee=assignee,
        after=after,
        limit=limit,
    )
    return ReportRowsResponse(rows=rows, next_after=next_after)


class PlaceHolderChangedRequest(BaseModel):
    organization_id: uuid.UUID
    place_type: Literal["unit_head", "position", "manager_of", "record_owner"]
    unit_id: Optional[uuid.UUID] = None
    position_id: Optional[uuid.UUID] = None
    subject_user_id: Optional[uuid.UUID] = None
    subject_type: Optional[str] = None
    subject_id: Optional[uuid.UUID] = None
    new_holder_user_id: Optional[uuid.UUID] = None
    actor_user_id: Optional[uuid.UUID] = None


class PlaceHolderChangedResponse(BaseModel):
    moved_task_ids: list[uuid.UUID]
    queued_task_ids: list[uuid.UUID]


@router.post(
    "/place-holders/changed",
    response_model=PlaceHolderChangedResponse,
    summary="Reassign open role-based tasks when a holder changes (internal, S6-5)",
)
async def handle_place_holder_changed(
    payload: PlaceHolderChangedRequest,
    session: DatabaseSession,
    people: People,
    people_hr: PeopleHr,
    revenue: Revenue,
) -> PlaceHolderChangedResponse:
    if payload.place_type == "unit_head" and payload.unit_id is None:
        raise ValidationFailedError("unit_id", "unit_id is required when place_type is unit_head.")
    if payload.place_type == "position" and payload.position_id is None:
        raise ValidationFailedError("position_id", "position_id is required when place_type is position.")
    if payload.place_type == "record_owner" and payload.subject_id is None:
        raise ValidationFailedError("subject_id", "subject_id is required when place_type is record_owner.")
    result = await reassign_tasks_for_holder_change(
        session,
        people,
        payload.organization_id,
        place_type=payload.place_type,
        unit_id=payload.unit_id,
        position_id=payload.position_id,
        subject_user_id=payload.subject_user_id,
        subject_type=payload.subject_type,
        subject_id=payload.subject_id,
        holder_specified="new_holder_user_id" in payload.model_fields_set,
        new_holder_user_id=payload.new_holder_user_id,
        actor_user_id=payload.actor_user_id,
        revenue=revenue,
        people_hr=people_hr,
    )
    await session.commit()
    return PlaceHolderChangedResponse(**result)


@router.post(
    "/linked-tasks",
    response_model=LinkedTaskResult,
    summary="Idempotently create a linked task from an automatic domain event (internal, T5-1)",
)
async def create_or_get_linked_task(
    payload: LinkedTaskUpsertRequest,
    session: DatabaseSession,
    people: People,
    people_hr: PeopleHr,
    revenue: Revenue,
) -> LinkedTaskResult:
    result = await upsert_linked_task(
        session,
        payload,
        people=people,
        revenue=revenue,
        people_hr=people_hr,
    )
    await session.commit()
    return result


@router.post(
    "/linked-tasks/close",
    response_model=LinkedTaskCloseResult,
    summary="Idempotently close an open linked task when its trigger completes (internal, T5-1)",
)
async def close_linked_task_endpoint(
    payload: LinkedTaskCloseRequest,
    session: DatabaseSession,
) -> LinkedTaskCloseResult:
    result = await close_linked_task(session, payload)
    await session.commit()
    return result


class OrgInitRequest(BaseModel):
    organization_id: uuid.UUID


class OrgInitResponse(BaseModel):
    organization_id: uuid.UUID
    revenue_activities: bool
    version: int


@router.post(
    "/organizations/initialize",
    response_model=OrgInitResponse,
    summary="Initialize defaults for a newly created organization (internal, W-T3)",
)
async def initialize_organization_endpoint(
    payload: OrgInitRequest,
    session: DatabaseSession,
) -> OrgInitResponse:
    res = await initialize_new_organization(session, payload.organization_id)
    await session.commit()
    return OrgInitResponse(
        organization_id=payload.organization_id,
        revenue_activities=res.revenue_activities,
        version=res.version,
    )


@router.post(
    "/recurring-task-rules/sync",
    response_model=SubjectRecurringSyncResponse,
    summary="Idempotently create, pause, or end recurring rules for a domain subject (internal, AD-5)",
)
async def sync_subject_recurring_rules_endpoint(
    payload: SubjectRecurringSyncRequest,
    session: DatabaseSession,
) -> SubjectRecurringSyncResponse:
    res = await sync_subject_recurring_rules(session, payload)
    await session.commit()
    return res


@router.get("/subjects/{subject_type}/{subject_id}/impact", response_model=InternalSubjectImpact)
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    cleanup: SubjectCleanup,
    organization_id: uuid.UUID = Query(...),
) -> InternalSubjectImpact:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id, cleanup)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_records(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    cleanup: SubjectCleanup,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id, cleanup)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
