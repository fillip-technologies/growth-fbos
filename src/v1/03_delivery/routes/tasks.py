import uuid
from datetime import date, datetime
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status

import permissions
import services.performance as performance
import services.task_activity as task_activity
import services.stats as stats
import services.time_limit_stats as time_limit_stats
import services.task_deletion as task_deletion
import services.tasks as service
import services.template_deletion as template_deletion
from services.project_categories import prefetch_category_context
from services.stage_board import stage_board
from services.views import task_view
from dependencies import (
    CLIENT_ADMIN,
    CurrentActor,
    DatabaseSession,
    NameUsers,
    OrgId,
    People,
    PeopleHr,
    Revenue,
    SubjectCleanup,
    UserId,
    require_any_permission,
    require_permission,
)
from exceptions import ValidationFailedError
from schemas.common import PageMeta, PageResponse
from schemas.deletion import DeletionImpact
from schemas.performance import TaskPerformance, TeamAverage
from schemas.task_activity import ActivityItem
from schemas.stats import TaskStats, TimeLimitSummary, TimeSummary
from schemas.tasks import (
    AssignmentResponse,
    BoardResponse,
    ChecklistItemResponse,
    ChecklistItemInput,
    ChecklistItemUpdate,
    CommentCreate,
    CommentResponse,
    DependencyCreate,
    DependencyResponse,
    HandoverAccept,
    HandoverCancel,
    HandoverCreate,
    HandoverReject,
    HandoverResponse,
    HandoverResultReject,
    HandoverVerify,
    QueueResponse,
    RecurringRuleCreate,
    RecurringRulePreviewRequest,
    RecurringRulePreviewResponse,
    RecurringRuleResponse,
    RecurringRuleUpdate,
    ReviewCreate,
    ReviewResponse,
    TaskAssign,
    TaskBlock,
    TaskHold,
    TaskCancel,
    TaskCreate,
    TaskEditResponse,
    TaskHistoryItemResponse,
    TaskResponse,
    TaskSource,
    TaskStepRequest,
    TaskSubmit,
    TaskTemplateCreate,
    TaskTemplateResponse,
    TaskTemplateUpdate,
    TaskUpdate,
    TimeEntryCreate,
    TimeEntryResponse,
)
from services.tasks import TaskFilters
import services.task_workflows as task_workflows
from schemas.workflows import AvailableTransitionResponse

router = APIRouter(tags=["tasks"])

CAN_READ = Depends(require_permission(permissions.TASK_READ))
CAN_WRITE = Depends(require_permission(permissions.TASK_WRITE))
# Task managers, and anyone keeping personal tasks (services.tasks checks which tasks).
CAN_WRITE_OR_PERSONAL = Depends(require_any_permission(permissions.TASK_WRITE, permissions.TASK_PERSONAL))
CAN_READ_HANDOVERS = Depends(require_permission(permissions.HANDOVER_READ))
CAN_WRITE_HANDOVERS = Depends(require_permission(permissions.HANDOVER_WRITE))
CAN_MANAGE_TEMPLATES = Depends(require_permission(permissions.TEMPLATE_MANAGE))


async def _task_in_view(
    task_id: uuid.UUID, actor: CurrentActor, session: DatabaseSession, people: People, request: Request
) -> None:
    """
    A task outside what someone may see (services/views.py) is "not found" for them. Work that
    only came from their team (it is with another team now) is theirs to read, not to change.
    """
    view = await task_view(session, actor, people=people)
    if view is None:
        return
    if request.method not in ("GET", "HEAD"):
        view = view.for_writing()
    await service.ensure_task_visible(session, actor.organization_id, task_id, view)


# On every /tasks/{task_id} route, after the permission check.
IN_VIEW = Depends(_task_in_view)


# --- Tasks ---------------------------------------------------------------


async def task_filters(
    actor: CurrentActor,
    session: DatabaseSession,
    people: People,
    assignee: Optional[str] = Query(None, description="'me' or a user id"),
    unassigned: bool = Query(False, description="Only tasks nobody has taken yet (a team's queue)"),
    my_team: bool = Query(False, description="Only tasks of everyone reporting to the caller (any depth)"),
    my_teams: bool = Query(False, description="Only tasks of the teams the caller belongs to (with unassigned: their teams' queue)"),
    owning_unit_id: Optional[uuid.UUID] = Query(None),
    include_sub_units: bool = Query(False, description="Also include sub-units under owning_unit_id"),
    personal: bool = Query(False, description="Only personal tasks: no team, kept by the person who created them"),
    status_: Optional[list[str]] = Query(None, alias="status"),
    priority: Optional[str] = Query(None),
    subject_type: Optional[str] = Query(None),
    subject_id: Optional[uuid.UUID] = Query(None),
    work_unit_id: Optional[uuid.UUID] = Query(None),
    project_id: Optional[uuid.UUID] = Query(None, description="Alias for work_unit_id"),
    include_workstreams: bool = Query(False, description="Also include tasks in child workstreams of the project"),
    task_type: Optional[list[str]] = Query(None, description="Task type codes"),
    discipline: Optional[str] = Query(None, description="general, software, sales, creative, operations, ..."),
    due_before: Optional[datetime] = Query(None),
    due_from: Optional[date] = Query(None, description="Due on or after this day (UTC)"),
    due_to: Optional[date] = Query(None, description="Due on or before this day (UTC)"),
    overdue: Optional[bool] = Query(None),
    q: Optional[str] = Query(None),
    created_by: Optional[str] = Query(None, description="'me' or a user id: the tasks someone gave"),
    reviewer: Optional[str] = Query(None, description="'me' or a user id: the tasks someone checks"),
    source: Optional[list[TaskSource]] = Query(None, description="How the tasks came about: request, manual, recurring, workflow, ..."),
    template_code: Optional[str] = Query(None, description="Only tasks made from this task template"),
    origin_unit_id: Optional[uuid.UUID] = Query(None, description="Only work that came from this team"),
    owning_unit_not: Optional[uuid.UUID] = Query(
        None, description="Only work this team doesn't hold now (with origin_unit_id: what it waits on others for)"
    ),
) -> TaskFilters:
    """The filters the task list, board and queue share; only what the caller may see (services/views.py)."""
    if due_from is not None and due_to is not None and due_from > due_to:
        raise ValidationFailedError("due_from", "due_from is after due_to")
    if project_id is not None and work_unit_id is not None and project_id != work_unit_id:
        raise ValidationFailedError("project_id", "project_id and work_unit_id must match when both are provided")
    resolved_project_id = project_id if project_id is not None else work_unit_id
    owning_unit_scope_path = (
        await service.resolve_scope_path(people, actor.organization_id, owning_unit_id)
        if include_sub_units and owning_unit_id is not None
        else None
    )
    reporting_ids = (
        await service.reporting_line_user_ids(people, actor.organization_id, actor.user_id)
        if my_team
        else None
    )
    return TaskFilters(
        assignee=assignee,
        unassigned=unassigned,
        my_team=my_team,
        reporting_user_ids=reporting_ids,
        owning_unit_ids=actor.member_unit_ids if my_teams else None,
        owning_unit_id=owning_unit_id,
        include_sub_units=include_sub_units,
        owning_unit_scope_path=owning_unit_scope_path,
        personal=personal,
        statuses=status_,
        priority=priority,
        subject_type=subject_type,
        subject_id=subject_id,
        work_unit_id=resolved_project_id,
        include_workstreams=include_workstreams,
        task_types=task_type,
        discipline=discipline,
        due_before=due_before,
        due_from=due_from,
        due_to=due_to,
        overdue=overdue,
        q=q,
        created_by=created_by,
        reviewer=reviewer,
        sources=list(source) if source else None,
        template_code=template_code,
        origin_unit_id=origin_unit_id,
        owning_unit_not=owning_unit_not,
        view=await task_view(session, actor, people=people, reporting_ids=reporting_ids),
    )


Filters = Annotated[TaskFilters, Depends(task_filters)]


@router.get("/tasks", response_model=PageResponse[TaskResponse], dependencies=[CAN_READ])
async def list_tasks(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    filters: Filters,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
    sort: Optional[str] = Query(None),
) -> PageResponse[TaskResponse]:
    """List tasks, newest first."""
    return await names(await service.list_tasks(session, org_id, caller_user_id, filters, limit, cursor, page=page))


@router.get("/tasks/board", response_model=BoardResponse, dependencies=[CAN_READ])
async def get_task_board(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    filters: Filters,
    actor: CurrentActor,
    group_by: Literal["status", "assignee", "priority", "task_type", "stage"] = Query("status"),
    workflow: Optional[str] = Query(None, description="group_by=stage: the workflow whose stages are the columns"),
    column: Optional[str] = Query(None, description="group_by=stage: only this stage's column (to page it)"),
    cursor: Optional[str] = Query(None, description="group_by=stage: a column's next_cursor (send with column)"),
    per_column: int = Query(50, ge=1, le=100),
    done_within_days: int = Query(14, ge=1, le=365, description="Done tasks finished this recently (status and stage boards)"),
) -> BoardResponse:
    """
    The tasks as board columns, each with its count and most urgent tasks first. group_by=stage
    (with workflow): one column per stage of that workflow, in order; move a card with
    POST /tasks/{id}/transitions.
    """
    if group_by == "stage":
        return await names(await stage_board(
            session, org_id, actor, filters, workflow, per_column, done_within_days, column, cursor
        ))
    return await names(await service.get_board(session, org_id, caller_user_id, filters, group_by, per_column, done_within_days))


@router.get("/tasks/queue", response_model=QueueResponse, dependencies=[CAN_READ])
async def get_task_queue(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    filters: Filters,
    limit: int = Query(25, ge=1, le=100),
) -> QueueResponse:
    """What to work next, nearest due first: your actionable tasks, or a team's unassigned ones (`unassigned=true`)."""
    return await names(await service.get_queue(session, org_id, caller_user_id, filters, limit))


@router.post("/tasks", response_model=TaskResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE_OR_PERSONAL])
async def create_task(
    names: NameUsers,
    payload: TaskCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    revenue: Revenue,
    people_hr: PeopleHr,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> TaskResponse:
    """Create a task. With no `owning_unit_id` it is a personal task: the creator's own, assigned to them."""
    payload = await service.personal_task_rules(actor, payload, people)
    task = await service.create_task(session, org_id, actor.user_id, payload, people, revenue=revenue, people_hr=people_hr)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.get("/tasks/summary")
async def get_tasks_summary(
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    people: People,
    owning_unit_id: Optional[uuid.UUID] = Query(None, description="Only the tasks this team owns"),
    include_sub_units: bool = Query(False, description="Also include sub-units under owning_unit_id"),
) -> dict:
    """The caller's own counts: open, due today, overdue, waiting for their review, and given by them still in progress."""
    scope_path = (
        await service.resolve_scope_path(people, org_id, owning_unit_id)
        if include_sub_units and owning_unit_id is not None
        else None
    )
    return await service.get_tasks_summary(
        session,
        org_id,
        caller_user_id,
        owning_unit_id,
        include_sub_units=include_sub_units,
        owning_unit_scope_path=scope_path,
    )


@router.get("/tasks/stats", response_model=TaskStats, dependencies=[CAN_READ])
async def get_task_stats(
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    filters: Filters,
    done_within_days: int = Query(30, ge=1, le=365, description="Count done tasks finished this recently"),
    weeks: int = Query(8, ge=1, le=26, description="How many weeks the created / completed series covers"),
    compare: Literal["previous_period", "none"] = Query("none", description="previous_period: add `previous`"),
) -> TaskStats:
    """
    Counts over the tasks the caller may see: per board column, per person (with their task in
    progress), per priority, per workflow stage and per week; with compare=previous_period, the
    window just before in `previous`.
    """
    return await stats.task_stats(
        session, org_id, caller_user_id, filters, done_within_days, weeks, compare=compare == "previous_period"
    )


@router.get("/tasks/time-limits/summary", response_model=TimeLimitSummary, dependencies=[CAN_READ])
async def get_task_time_limit_summary(
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
    filters: Filters,
    date_from: date = Query(..., alias="from", description="First day of the period (UTC)"),
    date_to: date = Query(..., alias="to", description="Last day of the period (UTC), at most 366 days after `from`"),
) -> TimeLimitSummary:
    """
    Time-limit (SLA) counts over open tasks now and tasks finished in the period: overall, per
    owning team, per task type, and the most breached open tasks.
    """
    return await time_limit_stats.time_limit_summary(session, org_id, caller_user_id, filters, date_from, date_to)


@router.get("/tasks/performance", response_model=TaskPerformance, dependencies=[CAN_READ])
async def get_task_performance(
    session: DatabaseSession,
    actor: CurrentActor,
    people: People,
    date_from: date = Query(..., alias="from", description="First day of the period (UTC)"),
    date_to: date = Query(..., alias="to", description="Last day of the period (UTC), at most 366 days after `from`"),
    assignee: Optional[str] = Query(None, description="'me' or a user id; with neither this nor owning_unit_id: 'me'"),
    owning_unit_id: Optional[uuid.UUID] = Query(None, description="A team's figures instead of one person's"),
    include_sub_units: bool = Query(False, description="Also include sub-units under owning_unit_id"),
    compare: Literal["previous_period", "none"] = Query("previous_period"),
) -> TaskPerformance:
    """
    What one person or one team finished in the period: on time (by the due date then and by the
    first one given), time taken, rework and review ratings, with the period just before in
    `previous`. Your own figures need nothing more; anyone else's need delivery.performance.read.
    """
    return await performance.task_performance(
        session,
        actor,
        assignee,
        owning_unit_id,
        date_from,
        date_to,
        compare == "previous_period",
        include_sub_units=include_sub_units,
        people=people,
    )


@router.get("/tasks/performance/team-average", response_model=TeamAverage, dependencies=[CAN_READ])
async def get_team_average(
    session: DatabaseSession,
    actor: CurrentActor,
    owning_unit_id: uuid.UUID = Query(..., description="A team the caller belongs to"),
    date_from: date = Query(..., alias="from"),
    date_to: date = Query(..., alias="to"),
    compare: Literal["previous_period", "none"] = Query("previous_period"),
) -> TeamAverage:
    """
    Your team's figures per person who finished work, to compare your own with: averages only,
    never a task or a person, and nothing at all (`reason: too_few_people`) under 3 people.
    """
    return await performance.team_average(session, actor, owning_unit_id, date_from, date_to, compare == "previous_period")


@router.get("/tasks/activity", response_model=PageResponse[ActivityItem], dependencies=[CAN_READ])
async def get_task_activity(
    names: NameUsers,
    session: DatabaseSession,
    actor: CurrentActor,
    people: People,
    assignee: Optional[str] = Query(None, description="'me' or a user id: events on the tasks credited to that person"),
    owning_unit_id: Optional[uuid.UUID] = Query(None, description="Events on this team's tasks"),
    actor_user_id: Optional[uuid.UUID] = Query(None, description="Only what this person did"),
    limit: int = Query(20, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ActivityItem]:
    """
    Who did what on the tasks the caller may see, newest first: created, assigned, started,
    submitted, completed, sent back, cancelled, other status changes and comments. Someone
    else's or a team's activity also needs delivery.performance.read.
    """
    filters = TaskFilters(view=await task_view(session, actor, people=people))
    return await names(await task_activity.activity(
        session, actor, filters, assignee, owning_unit_id, actor_user_id, limit, cursor
    ))


@router.get("/tasks/{task_id}", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def get_task(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> TaskResponse:
    """Get a task."""
    task = await service.get_task(session, org_id, task_id)
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.get("/tasks/{task_id}/deletion-impact", response_model=DeletionImpact, dependencies=[CLIENT_ADMIN])
async def get_task_deletion_impact(
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    cleanup: SubjectCleanup,
) -> DeletionImpact:
    """Preview everything deleted or unlinked if this task is permanently deleted (client admin only)."""
    return await task_deletion.task_deletion_impact(session, org_id, task_id, cleanup)


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CLIENT_ADMIN])
async def delete_task(
    task_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    cleanup: SubjectCleanup,
) -> Response:
    """Permanently delete a task and its sub-tasks, review tasks and linked records (client admin only)."""
    await task_deletion.delete_task(session, actor, task_id, cleanup)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# CAN_READ: the assignee may fill in their own task; services.tasks.update_task checks the rest.
@router.patch("/tasks/{task_id}", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def update_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Update a task (a task manager; its assignee may fill in its fields and progress)."""
    task = await service.update_task(session, org_id, actor, task_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/assign", response_model=TaskResponse, dependencies=[CAN_WRITE, IN_VIEW])
async def assign_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskAssign,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    people: People,
    revenue: Revenue,
    people_hr: PeopleHr,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Assign or reassign a task."""
    task = await service.assign_task(
        session, org_id, user_id, task_id, payload, if_match, people, revenue=revenue, people_hr=people_hr
    )
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/claim", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def claim_task(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    people: People,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Take an unassigned task from the team's queue."""
    task = await service.claim_task(session, org_id, user_id, task_id, if_match, people)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/start", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def start_task(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Start working on a task."""
    task = await service.start_task(session, org_id, user_id, task_id, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.get("/tasks/{task_id}/transitions", response_model=PageResponse[AvailableTransitionResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_task_steps(
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> PageResponse[AvailableTransitionResponse]:
    """The steps of the workflow the task follows, from its stage, and whether you may take each."""
    steps = await task_workflows.task_steps(session, org_id, actor, task_id)
    return PageResponse(data=steps, page=PageMeta(next_cursor=None, has_more=False, limit=len(steps)))


@router.post("/tasks/{task_id}/transitions", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def take_task_step(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskStepRequest,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Move the task on by a step of its workflow (its assignee or a task manager; out of review, its reviewer)."""
    task = await task_workflows.take_task_step(session, org_id, actor, people, task_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/block", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def block_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskBlock,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Mark a task as blocked (its assignee, or a task manager)."""
    task = await service.block_task(session, org_id, actor, task_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/unblock", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def unblock_task(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Resume a blocked task (its assignee, or a task manager)."""
    task = await service.unblock_task(session, org_id, actor, task_id, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/hold", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def hold_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskHold,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Put a task on hold, at any open stage, with a reason (anyone who can see the task)."""
    task = await service.hold_task(session, org_id, actor, task_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/resume", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def resume_task(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Take a task off hold (whoever held it, its assignee, or a task manager)."""
    task = await service.resume_task(session, org_id, actor, task_id, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/submit", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def submit_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskSubmit,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    people: People,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Submit a task."""
    task = await service.submit_task(session, org_id, user_id, task_id, payload, if_match, people)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/reviews", response_model=ReviewResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_READ, IN_VIEW])
async def review_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: ReviewCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ReviewResponse:
    """Review a submitted task (its named reviewer, or anyone allowed to review tasks)."""
    review = await service.review_task(session, org_id, actor, task_id, payload, people=people)
    await session.commit()
    return await names(review)


@router.get("/tasks/{task_id}/reviews", response_model=PageResponse[ReviewResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_reviews(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[ReviewResponse]:
    """Every review round, oldest first."""
    return await names(await service.list_reviews(session, org_id, task_id, limit, cursor))


@router.get("/tasks/{task_id}/assignments", response_model=PageResponse[AssignmentResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_assignments(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[AssignmentResponse]:
    """Everyone the task was given to (assignees, reviewers), until when and why it ended."""
    return await names(await service.list_assignments(session, org_id, task_id, limit, cursor))


@router.post("/tasks/{task_id}/cancel", response_model=TaskResponse, dependencies=[CAN_WRITE_OR_PERSONAL, IN_VIEW])
async def cancel_task(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TaskCancel,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """Cancel a task (a task manager; anyone, their own personal task)."""
    task = await service.cancel_task(session, org_id, actor, task_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.post("/tasks/{task_id}/checklist", response_model=TaskResponse, dependencies=[CAN_READ, IN_VIEW])
async def add_checklist_item(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: ChecklistItemInput,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskResponse:
    """
    Add one checklist item `{text, mandatory}` to an open task: a task manager, or anyone on their own
    personal task. Returns the task with its new version; If-Match is checked when sent.
    """
    task = await service.add_checklist_item(session, org_id, actor, task_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{task.version}"'
    return await names(task)


@router.patch("/tasks/{task_id}/checklist/{item_id}", response_model=ChecklistItemResponse, dependencies=[CAN_READ, IN_VIEW])
async def update_checklist_item(
    names: NameUsers,
    task_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: ChecklistItemUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> ChecklistItemResponse:
    """Tick or untick a checklist item (the task's assignee, or a task manager)."""
    item = await service.update_checklist_item(session, org_id, actor, task_id, item_id, payload)
    await session.commit()
    return await names(item)


@router.get("/tasks/{task_id}/history", response_model=PageResponse[TaskHistoryItemResponse], dependencies=[CAN_READ, IN_VIEW])
async def get_task_history(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[TaskHistoryItemResponse]:
    """Get the status history."""
    return await names(await service.get_task_history(session, org_id, task_id, limit, cursor))


@router.get("/tasks/{task_id}/edits", response_model=PageResponse[TaskEditResponse], dependencies=[CAN_READ, IN_VIEW])
async def get_task_edits(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[TaskEditResponse]:
    """Get the edit log: who changed the task's details, when, and each field's old and new value."""
    return await names(await service.list_task_edits(session, org_id, task_id, limit, cursor))


# --- Time entries ------------------------------------------------------


@router.get("/tasks/{task_id}/time-entries", response_model=PageResponse[TimeEntryResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_task_time_entries(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[TimeEntryResponse]:
    """List time entries for a task (only your own without access to everyone's time)."""
    return await names(await service.list_task_time_entries(session, org_id, actor, task_id, limit, cursor))


@router.post(
    "/tasks/{task_id}/time-entries", response_model=TimeEntryResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_READ, IN_VIEW]
)
async def log_time(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: TimeEntryCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> TimeEntryResponse:
    """Log time on a task."""
    entry = await service.log_time(session, org_id, user_id, task_id, payload)
    await session.commit()
    return await names(entry)


@router.get("/time-entries", response_model=PageResponse[TimeEntryResponse], dependencies=[CAN_READ])
async def list_time_entries(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    date_from: date = Query(...),
    date_to: date = Query(...),
    user_id: Optional[str] = Query(None, alias="user_id", description="'me' or a user id"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[TimeEntryResponse]:
    """List time entries (timesheet). Another user's time needs access to everyone's time."""
    return await names(await service.list_time_entries(session, org_id, actor, user_id, date_from, date_to, limit, cursor))


@router.get(
    "/time-entries/summary",
    response_model=TimeSummary,
    dependencies=[Depends(require_permission(permissions.TIME_ENTRY_READ))],
)
async def get_time_summary(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    date_from: date = Query(...),
    date_to: date = Query(...),
    user_id: Optional[uuid.UUID] = Query(None, description="Only this person's time"),
    unit_id: Optional[uuid.UUID] = Query(None, description="Only time on tasks this team owns"),
    work_unit_id: Optional[uuid.UUID] = Query(None, description="Only time on this project's tasks"),
    project_id: Optional[uuid.UUID] = Query(None, description="Alias for work_unit_id"),
) -> TimeSummary:
    """Minutes recorded between two days: per person, per team owning the tasks, and per week. Someone who
    may read only their own time gets just theirs."""
    if date_to < date_from or (date_to - date_from).days > 366:
        raise ValidationFailedError("date_to", "Pick a range of at most a year, ending after it starts")
    if project_id is not None and work_unit_id is not None and project_id != work_unit_id:
        raise ValidationFailedError("project_id", "project_id and work_unit_id must match when both are provided")
    resolved_project_id = project_id if project_id is not None else work_unit_id
    own_only = actor.user_id if actor.only_own(permissions.TIME_ENTRY_READ) else None
    return await stats.time_summary(
        session, org_id, date_from, date_to, only_user_id=own_only, user_id=user_id, unit_id=unit_id, work_unit_id=resolved_project_id
    )


@router.delete("/time-entries/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_READ])
async def remove_time_entry(entry_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId) -> Response:
    """Remove time you logged yourself."""
    await service.remove_time_entry(session, org_id, user_id, entry_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Comments & dependencies -------------------------------------------------


@router.get("/tasks/{task_id}/comments", response_model=PageResponse[CommentResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_comments(
    names: NameUsers,
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[CommentResponse]:
    """List comments."""
    return await names(await service.list_comments(session, org_id, task_id, limit, cursor))


@router.post("/tasks/{task_id}/comments", response_model=CommentResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_READ, IN_VIEW])
async def add_comment(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: CommentCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> CommentResponse:
    """Add a comment."""
    comment = await service.add_comment(session, org_id, user_id, task_id, payload)
    await session.commit()
    return await names(comment)


@router.post("/tasks/{task_id}/dependencies", response_model=TaskResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE, IN_VIEW])
async def add_dependency(
    names: NameUsers,
    task_id: uuid.UUID,
    payload: DependencyCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> TaskResponse:
    """Add a dependency."""
    task = await service.add_dependency(session, org_id, task_id, payload)
    await session.commit()
    return await names(task)


@router.get("/tasks/{task_id}/dependencies", response_model=PageResponse[DependencyResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_dependencies(
    task_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    direction: Literal["waits_for", "blocks"] = Query("waits_for"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[DependencyResponse]:
    """The tasks this one waits for, or (`direction=blocks`) the ones waiting for it."""
    return await service.list_dependencies(session, org_id, task_id, direction, limit, cursor)


@router.delete(
    "/tasks/{task_id}/dependencies/{depends_on_task_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE, IN_VIEW]
)
async def remove_dependency(
    task_id: uuid.UUID, depends_on_task_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> Response:
    """Stop waiting for a task."""
    await service.remove_dependency(session, org_id, task_id, depends_on_task_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Handovers -----------------------------------------------------------


@router.get("/handovers", response_model=PageResponse[HandoverResponse], dependencies=[CAN_READ_HANDOVERS])
async def list_handovers(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    to_unit_id: Optional[uuid.UUID] = Query(None),
    from_unit_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[list[str]] = Query(None, alias="status"),
    subject_type: Optional[str] = Query(None),
    subject_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
    sort: Optional[str] = Query(None),
) -> PageResponse[HandoverResponse]:
    """List handovers: to a team (incoming), from a team (outgoing), or about one piece of work."""
    return await names(await service.list_handovers(
        session, org_id, to_unit_id, from_unit_id, status_, subject_type, subject_id, limit, cursor, page=page
    ))


@router.get("/handovers/{handover_id}", response_model=HandoverResponse, dependencies=[CAN_READ_HANDOVERS])
async def get_handover(names: NameUsers, handover_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> HandoverResponse:
    """Get a handover."""
    return await names(await service.get_handover(session, org_id, handover_id))


@router.post("/handovers", response_model=HandoverResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE_HANDOVERS])
async def request_handover(
    names: NameUsers,
    payload: HandoverCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> HandoverResponse:
    """Request a team-to-team handover."""
    handover = await service.request_handover(session, org_id, user_id, payload)
    await session.commit()
    return await names(handover)


@router.post("/handovers/{handover_id}/accept", response_model=HandoverResponse, dependencies=[CAN_WRITE_HANDOVERS])
async def accept_handover(
    names: NameUsers,
    handover_id: uuid.UUID,
    payload: HandoverAccept,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    people: People,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> HandoverResponse:
    """Accept a handover."""
    category_ctx = await prefetch_category_context(people, org_id)
    handover = await service.accept_handover(
        session, org_id, user_id, handover_id, payload, if_match, people, category_ctx=category_ctx
    )
    await session.commit()
    return await names(handover)


@router.post("/handovers/{handover_id}/reject", response_model=HandoverResponse, dependencies=[CAN_WRITE_HANDOVERS])
async def reject_handover(
    names: NameUsers,
    handover_id: uuid.UUID,
    payload: HandoverReject,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> HandoverResponse:
    """Reject a handover."""
    handover = await service.reject_handover(session, org_id, user_id, handover_id, payload, if_match)
    await session.commit()
    return await names(handover)


@router.post("/handovers/{handover_id}/verify", response_model=HandoverResponse, dependencies=[CAN_WRITE_HANDOVERS])
async def verify_handover(
    names: NameUsers,
    handover_id: uuid.UUID,
    payload: HandoverVerify,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> HandoverResponse:
    """A linked handover's sender accepts the receiving team's finished result; their own task goes on."""
    handover = await service.verify_handover(session, org_id, user_id, handover_id, payload, if_match)
    await session.commit()
    return await names(handover)


@router.post("/handovers/{handover_id}/reject-result", response_model=HandoverResponse, dependencies=[CAN_WRITE_HANDOVERS])
async def reject_handover_result(
    names: NameUsers,
    handover_id: uuid.UUID,
    payload: HandoverResultReject,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> HandoverResponse:
    """A linked handover's sender sends the result back: the receiving team's task reopens for rework, with the note."""
    handover = await service.reject_handover_result(session, org_id, user_id, handover_id, payload, if_match)
    await session.commit()
    return await names(handover)


@router.post("/handovers/{handover_id}/cancel", response_model=HandoverResponse, dependencies=[CAN_WRITE_HANDOVERS])
async def cancel_handover(
    names: NameUsers,
    handover_id: uuid.UUID,
    payload: HandoverCancel,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> HandoverResponse:
    """Withdraw a handover nobody has answered yet."""
    handover = await service.cancel_handover(session, org_id, user_id, handover_id, payload, if_match)
    await session.commit()
    return await names(handover)


# --- Recurring task rules ----------------------------------------------


@router.get("/recurring-task-rules", response_model=PageResponse[RecurringRuleResponse], dependencies=[CAN_READ])
async def list_recurring_rules(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    subject_id: Optional[uuid.UUID] = Query(None),
    mine: bool = Query(False, description="Only rules the caller created, is assigned to, or whose team they belong to."),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[RecurringRuleResponse]:
    """List recurring task rules."""
    return await names(
        await service.list_recurring_rules(
            session,
            org_id,
            subject_id,
            limit,
            cursor,
            mine=mine,
            caller_user_id=actor.user_id,
            caller_unit_ids=actor.member_unit_ids,
        )
    )


@router.post(
    "/recurring-task-rules", response_model=RecurringRuleResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE_OR_PERSONAL]
)
async def create_recurring_rule(
    names: NameUsers,
    payload: RecurringRuleCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> RecurringRuleResponse:
    """Create a recurring task rule, optionally naming who does and who checks each task, when it is due and its labels."""
    rule = await service.create_recurring_rule(session, people, org_id, payload, created_by=actor.user_id, actor=actor)
    await session.commit()
    return await names(rule)


@router.post("/recurring-task-rules/preview", response_model=RecurringRulePreviewResponse, dependencies=[CAN_READ])
async def preview_recurring_rule(
    payload: RecurringRulePreviewRequest,
    org_id: OrgId,
) -> RecurringRulePreviewResponse:
    """Preview the next occurrences and plain-English summary of a repeating rule against working calendars."""
    return await service.preview_recurring_rule(org_id, payload)


@router.get("/recurring-task-rules/{rule_id}", response_model=RecurringRuleResponse, dependencies=[CAN_READ])
async def get_recurring_rule(
    names: NameUsers,
    rule_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> RecurringRuleResponse:
    """One recurring rule by id within the caller's organisation."""
    return await names(await service.get_recurring_rule(session, org_id, rule_id, actor=actor))


@router.patch("/recurring-task-rules/{rule_id}", response_model=RecurringRuleResponse, dependencies=[CAN_WRITE_OR_PERSONAL])
async def update_recurring_rule(
    names: NameUsers,
    rule_id: uuid.UUID,
    payload: RecurringRuleUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> RecurringRuleResponse:
    """
    Pause (`status: paused`), resume (`active`) or end (`ended`, for good) a rule, or change its
    schedule, end date, team, assignee, reviewer, due date or labels. Send its version as If-Match.
    """
    rule = await service.update_recurring_rule(session, people, org_id, rule_id, payload, if_match, actor=actor)
    await session.commit()
    return await names(rule)


# --- Setup: task templates (task types: routes/task_types.py) ---------------------


@router.get("/task-templates", response_model=PageResponse[TaskTemplateResponse], dependencies=[CAN_READ])
async def list_task_templates(
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[TaskTemplateResponse]:
    """Reusable task definitions (recurring tasks and workflow stages create tasks from them)."""
    return await service.list_task_templates(session, org_id, limit, cursor)


@router.post(
    "/task-templates", response_model=TaskTemplateResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_TEMPLATES],
)
async def create_task_template(
    payload: TaskTemplateCreate, session: DatabaseSession, org_id: OrgId
) -> TaskTemplateResponse:
    """Add a task template."""
    template = await service.create_task_template(session, org_id, payload)
    await session.commit()
    return template


@router.patch("/task-templates/{template_id}", response_model=TaskTemplateResponse, dependencies=[CAN_MANAGE_TEMPLATES])
async def update_task_template(
    template_id: uuid.UUID,
    payload: TaskTemplateUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> TaskTemplateResponse:
    """Change a task template; tasks already created from it keep what they were given."""
    template = await service.update_task_template(session, org_id, template_id, payload, if_match)
    await session.commit()
    return template


@router.get("/task-templates/{template_id}/deletion-impact", response_model=DeletionImpact, dependencies=[CLIENT_ADMIN])
async def get_task_template_deletion_impact(
    template_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> DeletionImpact:
    """Preview tasks unlinked and recurring rules deleted if this task template is deleted (client admin only)."""
    return await template_deletion.task_template_deletion_impact(session, org_id, template_id)


@router.delete("/task-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CLIENT_ADMIN])
async def delete_task_template(
    template_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> Response:
    """Permanently delete a task template and its recurring rules; existing tasks stay (client admin only)."""
    await template_deletion.delete_task_template(session, actor, template_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
