"""Business logic for the Tasks module: tasks, checklists, reviews, time
entries, comments, dependencies, handovers and recurring task rules.

Simplification notes:
  * Routes require ``delivery.*`` permissions (see ``permissions.py``), but
    not within a scope: identity reports the codes a user holds in any of
    their scopes, so access is organization-wide. The rules that compare the
    caller to the task live here (``_works_on``, ``_may_review``): the
    assignee may block their own task and tick its checklist, the named
    reviewer may review it (``NOT_ASSIGNEE`` / ``NOT_REVIEWER``).
  * ``TIME_ENTRY_LOCKED`` (a timesheet week approved and locked) has no
    backing "timesheet week" model in this service, so it is defined in
    exceptions.py but never raised.
  * Recurring rules are read as RFC 5545 RRULEs in the rule's time zone
    (``services/rrules.py``): ``next_run_at`` starts at the first occurrence
    from ``starts_at``, and the worker makes each occurrence's task from the
    rule's template (``services/recurring.py``, ``create_recurring_task``).
  * A task's type decides its fields, outcomes and SLA clocks
    (``services/task_profiles.py``). Submitting with an outcome that names a
    follow-up schedules the next touch as a new task (``source='followup'``),
    which is how sales cadences and recurring checks advance.
  * Unit membership lives in identity, so who may claim a task from a team's
    queue isn't checked against the team (as ASSIGNEE_NOT_IN_UNIT isn't).
"""

import logging
import re
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Optional

from sqlalchemy import ColumnElement, and_, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    AssigneeNotInUnitError,
    ChecklistItemNotFoundError,
    DailyMinutesExceededError,
    DependenciesOpenError,
    DependencyCycleError,
    DuplicateCodeError,
    FeedbackRequiredError,
    FieldNotEditableInStatusError,
    HandoverAlreadyOpenError,
    HandoverNotFoundError,
    InvalidStateTransitionError,
    MakerCheckerRequiredError,
    NotHandoverSenderError,
    NotHolderError,
    NotAssigneeError,
    NotReviewerError,
    OrgUnitsUnavailableError,
    PersonalTaskOwnOnlyError,
    PermissionDeniedError,
    PreconditionRequiredError,
    ReviewerNotAllowedError,
    ReviewerRequiredError,
    ReviewTaskClosesItselfError,
    RRuleInvalidError,
    RecurringRuleNotFoundError,
    SameUnitError,
    SubjectNotFoundError,
    TaskAlreadyClaimedError,
    TaskAttributesInvalidError,
    TaskChecklistIncompleteError,
    TaskNotFoundError,
    TaskTemplateNotFoundError,
    TaskTypeArchivedError,
    TaskTypeNotFoundError,
    TeamMembersUnavailableError,
    TimeEntryNotFoundError,
    TimeEntryNotOwnError,
    ValidationFailedError,
    VersionConflictError,
    WorkflowGovernsStatusError,
)
from models.task import ChecklistItem, Task, TaskDependency
from models.task_assignment import Handover, TaskAssignment
from models.task_template import RecurringTaskRule, TaskTemplate, TaskType
from models.task_tracking import TaskComment, TaskEdit, TaskReview, TaskStatusHistory, TimeEntry
from models.task_type_profile import TaskTypeProfile
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
from models.workflow_definition import WorkflowDefinition, WorkflowVersion
from models.workflow_instance import StageRun, WorkflowInstance
from models.workflow_stage import Stage
from services.project_categories import (
    PrefetchedCategoryContext,
    prefetch_category_context,
    sync_project_category_tasks,
)
from schemas.common import PageResponse
from schemas.task_types import TaskField
from schemas.tasks import (
    AssignmentResponse,
    BoardColumn,
    BoardResponse,
    ChecklistItemInput,
    ChecklistItemResponse,
    ChecklistItemUpdate,
    CommentCreate,
    CustomFieldScope,
    CommentResponse,
    GoverningStage,
    GoverningWorkflow,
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
    RecurringBlueprint,
    RecurringPreviewOccurrence,
    RecurringRuleCreate,
    RecurringRulePreviewRequest,
    RecurringRulePreviewResponse,
    RecurringRuleResponse,
    RuleSource,
    RecurringRuleUpdate,
    ReviewCreate,
    ReviewResponse,
    StageChecker,
    TaskAssign,
    TaskBlock,
    TaskHold,
    TaskCancel,
    TaskCreate,
    TaskEditChange,
    TaskEditResponse,
    TaskHistoryItemResponse,
    TaskResponse,
    TaskSla,
    TaskSubmit,
    TaskTemplateCreate,
    TaskTemplateRef,
    TaskTemplateResponse,
    TaskTemplateUpdate,
    TaskTypeRef,
    TaskUpdate,
    TimeEntryCreate,
    TimeEntryResponse,
)
import permissions
from services.assignees import PeopleDirectory, ensure_assignable, keep_if_assignable
from services.assignee_rules import resolve_assignee_rule, rule_kind_of
from services.assignment_policies import pick_assignee
from services.calendars import working_calendars
from services.maker_checker import refuses_self_review, task_review_refusal
from services.rrules import ShortMonthRuleError, describe_rrule, series, validate_short_months
from services.settings import rework_to_previous, team_alerts, working_hours
from services.work_calendar import AdjustedOccurrence, WorkCalendar, adjust_occurrence
import services.notifications as notify
from services.revenue_activities import log_finished_task
from services.identity_client import Actor
from services.codes import next_task_code
from services import review_tasks
from services.pagination import paginate
from services.ongoing import is_ongoing_type
from services.periods import attach_current_period, attach_project_period
from services.ranks import MAX_RANK_LENGTH, rank_between, spread_ranks
from services.refs import unit_ref, user_ref
from services.task_profiles import (
    Profile,
    as_utc,
    carried_attributes,
    clean_attributes,
    clock_add,
    clock_minutes,
    load_profile,
    load_profiles,
    merge_attributes,
    missing_on_submit,
    paused_minutes,
    resolution_due_at,
    resolution_sla,
    response_sla,
    stage_sla,
)

_OPEN_TASK_STATUSES = {"draft", "open", "assigned", "in_progress", "blocked", "on_hold", "submitted", "in_review", "rework"}
# Submitted work waits for its reviewer, not its assignee.
_WAITING_FOR_REVIEW = {"submitted", "in_review"}
# Subject types, as identity's object-type registry names them.
WORK_UNIT_SUBJECT = "work.work_unit"
# A project's repeating rules follow it (retainer plan A3): while it is on hold they make no tasks
# (their dates pass, nothing is made up later); once it has ended they end.
PROJECT_PAUSES_RULES = ("on_hold",)
ONGOING_PAUSES_RULES = ("draft", "planned", "on_hold")
PROJECT_ENDS_RULES = ("completed", "closed", "cancelled")
TASK_SUBJECT = "task.task"
_TERMINAL_TASK_STATUSES = {"done", "cancelled"}
# What can be worked next from a queue: not waiting on someone else (blocked, on hold, in review).
_ACTIONABLE_TASK_STATUSES = ["open", "assigned", "in_progress", "rework"]
_FOLLOW_UP_PREFIX = "Follow up: "
# Board columns when grouped by status; cancelled work isn't shown.
_STATUS_COLUMNS = [
    ("todo", "To do", ["draft", "open", "assigned", "rework"]),
    ("in_progress", "In progress", ["in_progress"]),
    ("in_review", "In review", ["submitted", "in_review"]),
    ("blocked", "Blocked", ["blocked"]),
    ("on_hold", "On hold", ["on_hold"]),
    ("done", "Done", ["done"]),
]
_UNASSIGNED = "unassigned"
_HANDED_OVER = "Handed over to another team"


def _check_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None:
        raise PreconditionRequiredError()
    expected = if_match.strip(' "').replace("W/", "")
    if not expected.isdigit() or int(expected) != current_version:
        raise VersionConflictError(current_version)


def _works_on(actor: Actor, task: Task) -> bool:
    """May move the task along day to day (block, tick its checklist): its assignee, or a task manager."""
    return task.assignee_user_id == actor.user_id or actor.has(permissions.TASK_WRITE)


def is_own_personal(actor: Actor, task: Task) -> bool:
    """The caller's own personal task: made by and assigned to them (it may carry their home team)."""
    return bool(task.personal) and task.created_by == actor.user_id and task.assignee_user_id == actor.user_id


logger = logging.getLogger(__name__)
_UNSET_SCOPE_PATH = object()


async def resolve_scope_path(
    people: Optional[Any],
    org_id: uuid.UUID,
    owning_unit_id: Optional[uuid.UUID],
) -> Optional[str]:
    """Resolve the unit's Identity path (`/.../`) for `tasks.scope_path`; None when personal or unknown."""
    if owning_unit_id is None or people is None or not hasattr(people, "org_units"):
        return None
    try:
        units = await people.org_units(org_id, [owning_unit_id])
    except OrgUnitsUnavailableError:
        logger.warning("Could not resolve scope_path for unit %s", owning_unit_id, exc_info=True)
        return None
    unit = units.get(owning_unit_id)
    if unit is None or not unit.path:
        return None
    return unit.path[:255] if len(unit.path) > 255 else unit.path


def is_personal(task: Task) -> bool:
    """A personal task: made by someone for themselves and still theirs (a workflow's tasks have no creator)."""
    return bool(task.personal) and task.created_by is not None and task.created_by == task.assignee_user_id


async def _home_unit_for(people: Optional[PeopleDirectory], org_id: uuid.UUID, user_id: Optional[uuid.UUID]) -> Optional[uuid.UUID]:
    """The employee's home unit from Identity; None when unset or unavailable."""
    if people is None or user_id is None:
        return None
    try:
        matches = await people.people(org_id, user_id=user_id)
    except TeamMembersUnavailableError:
        return None
    return getattr(matches[0], "home_unit_id", None) if matches else None


async def reporting_line_user_ids(
    people: Optional[PeopleDirectory], org_id: uuid.UUID, manager_user_id: uuid.UUID
) -> frozenset[uuid.UUID]:
    """Every active user reporting directly or indirectly to `manager_user_id` at any depth."""
    if people is None:
        return frozenset()
    everyone = await people.people(org_id)
    children: dict[uuid.UUID, list[uuid.UUID]] = {}
    for person in everyone:
        mgr = getattr(person, "manager_user_id", None)
        if mgr is not None and person.id != mgr:
            children.setdefault(mgr, []).append(person.id)
    subordinates: set[uuid.UUID] = set()
    queue = [manager_user_id]
    visited = {manager_user_id}
    while queue:
        cur = queue.pop(0)
        for child_id in children.get(cur, ()):
            if child_id not in visited:
                visited.add(child_id)
                subordinates.add(child_id)
                queue.append(child_id)
    return frozenset(subordinates)


async def personal_task_rules(actor: Actor, data: TaskCreate, people: PeopleDirectory) -> TaskCreate:
    """
    A task with no team:
    - Without TASK_WRITE (only TASK_PERSONAL), only for themselves, and not under a task or role rule.
      It is kept as personal and still counted under their home team (`_insert_task`).
    - When given by someone else (`TASK_WRITE`), counted under the assignee's home team (`W-S1`);
      if the assignee has no home team (or is unknown), refused as PERSONAL_TASK_OWN_ONLY.
    """
    if not actor.has(permissions.TASK_WRITE) and (
        data.owning_unit_id is not None or data.parent_task_id is not None or data.assignee_rule is not None
    ):
        raise PermissionDeniedError(permissions.TASK_WRITE)
    if data.owning_unit_id is None and data.assignee_rule is None:
        if data.assignee_user_id not in (None, actor.user_id):
            if actor.has(permissions.TASK_WRITE):
                home_unit = await _home_unit_for(people, actor.organization_id, data.assignee_user_id)
                if home_unit is not None:
                    return data.model_copy(update={"owning_unit_id": home_unit})
            raise PersonalTaskOwnOnlyError()
        if data.reviewer_user_id is not None:
            await ensure_reviewer(people, actor.organization_id, actor.user_id, data.reviewer_user_id)
        data = data.model_copy(update={"assignee_user_id": actor.user_id})
    return data


async def ensure_reviewer(people: PeopleDirectory, org_id: uuid.UUID, assignee_id: uuid.UUID, reviewer_id: uuid.UUID) -> None:
    """A personal task's reviewer: someone else, active in the company (REVIEWER_NOT_ALLOWED)."""
    if reviewer_id == assignee_id or not await people.people(org_id, user_id=reviewer_id):
        raise ReviewerNotAllowedError()


async def _refuse_self_review(
    session: AsyncSession, org_id: uuid.UUID, assignee_id: Optional[uuid.UUID], reviewer_id: Optional[uuid.UUID]
) -> None:
    """With review rules on, a team task's reviewer is never its assignee (REVIEWER_NOT_ALLOWED)."""
    if assignee_id is None or assignee_id != reviewer_id:
        return
    if await refuses_self_review(session, org_id):
        raise ReviewerNotAllowedError()


def _may_review(actor: Actor, task: Task) -> bool:
    """The task's named reviewer, or anyone allowed to review tasks in general."""
    return task.reviewer_user_id == actor.user_id or actor.has(permissions.TASK_REVIEW)


@dataclass(frozen=True)
class TaskFilters:
    """The filters the task list, board and queue share."""

    assignee: Optional[str] = None  # 'me' or a user id
    unassigned: bool = False
    # My reporting line (everyone under caller, any depth), their own tasks included.
    my_team: bool = False
    reporting_user_ids: Optional[frozenset[uuid.UUID]] = None
    # Only tasks these units own (`my_teams`: the units the caller belongs to; empty: none).
    owning_unit_ids: Optional[frozenset[uuid.UUID]] = None
    owning_unit_id: Optional[uuid.UUID] = None
    include_sub_units: bool = False
    owning_unit_scope_path: Optional[str] = None
    # Only personal tasks: made by someone for themselves (the `personal` flag; they may carry a team).
    personal: bool = False
    statuses: Optional[list[str]] = None
    priority: Optional[str] = None
    subject_type: Optional[str] = None
    subject_id: Optional[uuid.UUID] = None
    work_unit_id: Optional[uuid.UUID] = None
    include_workstreams: bool = False
    task_types: Optional[list[str]] = None  # codes
    discipline: Optional[str] = None
    due_before: Optional[datetime] = None
    due_from: Optional[date] = None  # due on or after this day (UTC)
    due_to: Optional[date] = None  # due on or before this day (UTC)
    overdue: Optional[bool] = None
    q: Optional[str] = None
    # Set for someone who may not see every task (services/views.py); not a query parameter.
    view: Optional["TaskView"] = None
    # Only the requests this person sent to other teams ("My requests"); not a query parameter.
    requested_by: Optional[uuid.UUID] = None
    created_by: Optional[str] = None  # 'me' or a user id: the tasks someone gave
    reviewer: Optional[str] = None  # 'me' or a user id: the tasks someone checks
    sources: Optional[list[str]] = None  # how the tasks came about (request, manual, recurring, workflow, ...)
    template_code: Optional[str] = None  # only tasks made from this task template (a checklist)
    origin_unit_id: Optional[uuid.UUID] = None  # only work that came from this team (B8)
    owning_unit_not: Optional[uuid.UUID] = None  # only work this team doesn't hold now (with origin: "waiting on others")


# --- Response builders -----------------------------------------------------


def _checklist_item_response(item: ChecklistItem) -> ChecklistItemResponse:
    return ChecklistItemResponse(
        id=item.id,
        seq=item.seq,
        text=item.text,
        mandatory=item.mandatory,
        done=item.done_at is not None,
        done_by=user_ref(item.done_by),
        done_at=item.done_at,
        stage_code=item.stage_code,
    )


async def _task_responses(session: AsyncSession, tasks: list[Task]) -> list[TaskResponse]:
    """Responses for a page of tasks, loading their types, profiles and checklists once for the whole page."""
    if not tasks:
        return []
    type_ids = {t.task_type_id for t in tasks}
    task_types = {t.id: t for t in (await session.execute(select(TaskType).where(TaskType.id.in_(type_ids)))).scalars()}
    profiles = await load_profiles(session, type_ids)
    checklists: dict[uuid.UUID, list[ChecklistItemResponse]] = {t.id: [] for t in tasks}
    items = await session.execute(
        select(ChecklistItem).where(ChecklistItem.task_id.in_(checklists)).order_by(ChecklistItem.seq)
    )
    page_items = list(items.scalars().all())
    # A stage's items show while the task is in that stage run; earlier runs' are history.
    run_ids = {item.stage_run_id for item in page_items if item.stage_run_id}
    open_runs = (
        set((await session.execute(select(StageRun.id).where(StageRun.id.in_(run_ids), StageRun.exited_at.is_(None)))).scalars())
        if run_ids
        else set()
    )
    for item in page_items:
        if item.stage_run_id is None or item.stage_run_id in open_runs:
            checklists[item.task_id].append(_checklist_item_response(item))
    project_verticals = await _project_verticals(session, {t.work_unit_id for t in tasks if t.work_unit_id})
    calendars = await _page_calendars(session, tasks)
    governing = await _governing_workflows(session, [t.id for t in tasks])
    templates = await _template_refs(session, {t.template_id for t in tasks if t.template_id})
    recurring_summaries = await _recurring_summaries(session, {t.recurring_rule_id for t in tasks if t.recurring_rule_id})
    now = datetime.now(timezone.utc)
    for task in tasks:
        workflow = governing.get(task.id)
        if workflow is not None and workflow.stage._clock is not None:
            target, entered_at, paused_base = workflow.stage._clock
            clock = stage_sla(task, target, entered_at, paused_base, now, calendars.get(task.owning_unit_id))
            workflow.stage.sla = TaskSla(**{k: v for k, v in clock.items() if k != "started_at"}) if clock else None
    return [
        _task_response(
            task, task_types[task.task_type_id], profiles[task.task_type_id], checklists[task.id], now,
            _custom_field_scope(task, project_verticals), calendars.get(task.owning_unit_id), governing.get(task.id),
            templates.get(task.template_id) if task.template_id else None,
            recurring_summaries.get(task.recurring_rule_id) if task.recurring_rule_id else None,
        )
        for task in tasks
    ]


def _current_checker(task: Task, governing: Optional[GoverningWorkflow]):
    """Who checks the task now: its review stage's named checker, else its reviewer."""
    checker = governing.stage.checker if governing is not None else None
    if checker is not None and checker.user is not None:
        return checker.user
    return user_ref(task.reviewer_user_id)


def _stage_checker(category: Optional[str], selector: Optional[dict]) -> Optional[StageChecker]:
    if category != "in_review" or not selector:
        return None
    user_id, unit_id = selector.get("user_id"), selector.get("unit_id")
    return StageChecker(
        user=user_ref(uuid.UUID(str(user_id))) if user_id else None,
        unit=unit_ref(uuid.UUID(str(unit_id))) if unit_id else None,
        permission=selector.get("permission") or (permissions.TASK_REVIEW if unit_id else None),
    )


async def _template_refs(session: AsyncSession, template_ids: set[uuid.UUID]) -> dict[uuid.UUID, TaskTemplateRef]:
    """The templates a page of tasks was made from (no query when none was)."""
    if not template_ids:
        return {}
    rows = await session.execute(
        select(TaskTemplate.id, TaskTemplate.code, TaskTemplate.title_template).where(TaskTemplate.id.in_(template_ids))
    )
    return {row.id: TaskTemplateRef(id=row.id, code=row.code, title=row.title_template) for row in rows}


async def _recurring_summaries(session: AsyncSession, rule_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Plain-English repeat summaries for a page of tasks (no query when none come from a rule)."""
    if not rule_ids:
        return {}
    rows = (await session.execute(select(RecurringTaskRule).where(RecurringTaskRule.id.in_(rule_ids)))).scalars().all()
    return {
        rule.id: describe_rrule(
            rule.rrule,
            _parse_rule_rdates(rule),
            rule.timezone or "UTC",
            ends_at=rule.ends_at,
            policy=rule.on_non_working_day or "move_next",
            mode=rule.mode or "schedule",
        )
        for rule in rows
    }


async def _governing_workflows(session: AsyncSession, task_ids: list[uuid.UUID]) -> dict[uuid.UUID, GoverningWorkflow]:
    """The workflow each task of a page follows and the stage it is in (one query when none do)."""
    instances = list(
        (
            await session.execute(
                select(WorkflowInstance).where(
                    WorkflowInstance.subject_type == TASK_SUBJECT,
                    WorkflowInstance.subject_id.in_(task_ids),
                    WorkflowInstance.governs_status.is_(True),
                    WorkflowInstance.status.notin_(_ENDED_INSTANCE),
                )
            )
        ).scalars().all()
    )
    if not instances:
        return {}
    stages = {
        row.instance_id: row
        for row in (
            await session.execute(
                select(
                    StageRun.instance_id, StageRun.entered_at, StageRun.paused_base,
                    Stage.code, Stage.name, Stage.status_category, Stage.reviewer_selector, Stage.sla_minutes,
                )
                .join(Stage, Stage.id == StageRun.stage_id)
                .where(StageRun.instance_id.in_([i.id for i in instances]), StageRun.exited_at.is_(None))
            )
        ).all()
    }
    definitions = dict(
        (
            await session.execute(
                select(WorkflowVersion.id, WorkflowDefinition.code)
                .join(WorkflowDefinition, WorkflowDefinition.id == WorkflowVersion.definition_id)
                .where(WorkflowVersion.id.in_({i.version_id for i in instances}))
            )
        ).all()
    )
    governing = {}
    for instance in instances:
        if instance.id not in stages:
            continue
        row = stages[instance.id]
        stage = GoverningStage(
            code=row.code, name=row.name, status_category=row.status_category,
            checker=_stage_checker(row.status_category, row.reviewer_selector),
        )
        if row.sla_minutes:
            stage._clock = (row.sla_minutes, row.entered_at, row.paused_base)
        governing[instance.subject_id] = GoverningWorkflow(
            instance_id=instance.id,
            definition_code=definitions.get(instance.version_id, ""),
            stage=stage,
            waiting_approval=instance.status == "waiting_approval",
        )
    return governing


async def _calendar_for(session: AsyncSession, org_id: uuid.UUID, unit_id: Optional[uuid.UUID]) -> Optional[WorkCalendar]:
    """The working calendar a team's time limits run on; None: around the clock (or unknown right now)."""
    if not await working_hours(session, org_id):
        return None
    calendars = await working_calendars.of(org_id)
    return calendars.for_unit(unit_id) if calendars else None


async def _page_calendars(session: AsyncSession, tasks: list[Task]) -> dict[Optional[uuid.UUID], Optional[WorkCalendar]]:
    """The calendar of each team on a page of one organization's tasks; empty when it counts every minute."""
    org_id = tasks[0].organization_id
    if not await working_hours(session, org_id):
        return {}
    calendars = await working_calendars.of(org_id)
    if calendars is None:
        return {}
    return {task.owning_unit_id: calendars.for_unit(task.owning_unit_id) for task in tasks}


async def _project_verticals(session: AsyncSession, work_unit_ids: set[uuid.UUID]) -> dict[uuid.UUID, Optional[uuid.UUID]]:
    if not work_unit_ids:
        return {}
    rows = await session.execute(select(WorkUnit.id, WorkUnit.vertical_id).where(WorkUnit.id.in_(work_unit_ids)))
    return {work_unit_id: vertical_id for work_unit_id, vertical_id in rows}


def _custom_field_scope(task: Task, project_verticals: dict[uuid.UUID, Optional[uuid.UUID]]) -> CustomFieldScope:
    """A task in a project takes the project's vertical (none when it has none); any other task, its team."""
    if task.work_unit_id:
        return CustomFieldScope(vertical_id=project_verticals.get(task.work_unit_id))
    return CustomFieldScope(unit_id=task.owning_unit_id)


def _task_response(
    task: Task,
    task_type: TaskType,
    profile: Profile,
    checklist: list[ChecklistItemResponse],
    now: datetime,
    custom_field_scope: CustomFieldScope,
    calendar: Optional[WorkCalendar] = None,
    governing_workflow: Optional[GoverningWorkflow] = None,
    template: Optional[TaskTemplateRef] = None,
    recurring_summary: Optional[str] = None,
) -> TaskResponse:
    attributes = task.attributes or {}
    resolution = resolution_sla(task, profile, now, calendar)
    response = response_sla(task, profile, now, calendar)
    follow_up_task_id = attributes.get("follow_up_task_id")
    return TaskResponse(
        id=task.id,
        code=task.code,
        title=task.title,
        description=task.description,
        status=task.status,
        priority=task.priority,
        task_type=TaskTypeRef(
            id=task_type.id,
            code=task_type.code,
            name=task_type.name,
            discipline=profile.discipline,
            estimation_unit=profile.estimation_unit,
        ),
        subject={"type": task.subject_type, "id": task.subject_id} if task.subject_type and task.subject_id else None,
        work_unit_id=task.work_unit_id,
        milestone_id=task.milestone_id,
        board_column_id=task.board_column_id,
        workflow={"instance_id": str(task.workflow_instance_id), "stage_run_id": str(task.stage_run_id)}
        if task.workflow_instance_id
        else None,
        owning_unit=unit_ref(task.owning_unit_id),
        personal=is_personal(task),
        origin_unit=unit_ref(task.origin_unit_id),
        current_unit=unit_ref(task.owning_unit_id),
        requested_by=user_ref(task.created_by) if task.source == "request" else None,
        current_performer=user_ref(task.assignee_user_id),
        current_checker=_current_checker(task, governing_workflow),
        assignee=user_ref(task.assignee_user_id),
        assignee_rule=task.assignee_rule,
        reviewer=user_ref(task.reviewer_user_id),
        parent_task_id=task.parent_task_id,
        source=task.source,
        link_key=task.link_key,
        recurring_rule_id=task.recurring_rule_id,
        recurring_summary=recurring_summary,
        start_at=task.start_at,
        due_at=task.due_at,
        original_due_at=task.original_due_at,
        completed_at=task.completed_at,
        estimate_minutes=task.estimate_minutes,
        logged_minutes=task.logged_minutes,
        progress_pct=task.progress_pct,
        review_round=task.review_round,
        checklist=checklist,
        labels=attributes.get("labels", []),
        sla=TaskSla(**resolution) if resolution else None,
        response_sla=TaskSla(**response) if response else None,
        outcome=attributes.get("outcome"),
        follow_up_task_id=uuid.UUID(follow_up_task_id) if follow_up_task_id else None,
        cadence_step=attributes.get("cadence_step"),
        attributes={k: v for k, v in attributes.items() if k != "labels"},
        custom_field_scope=custom_field_scope,
        governing_workflow=governing_workflow,
        template=template,
        version=task.version,
        created_by=user_ref(task.created_by),
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


async def _build_task_response(session: AsyncSession, task: Task) -> TaskResponse:
    return (await _task_responses(session, [task]))[0]


def own_tasks(user_id: uuid.UUID) -> ColumnElement[bool]:
    """Someone's own tasks: assigned to them, theirs to review, or created by them."""
    return or_(Task.assignee_user_id == user_id, Task.reviewer_user_id == user_id, Task.created_by == user_id)


@dataclass(frozen=True)
class TaskView:
    """The tasks someone who may not see every task may see (services/views.py builds it)."""

    user_id: uuid.UUID
    # Tasks these units own: a read held within them.
    unit_ids: frozenset[uuid.UUID] = frozenset()
    # Unassigned tasks these units own: the queues of the teams the user belongs to.
    queue_unit_ids: frozenset[uuid.UUID] = frozenset()
    # Tasks that came from these units, wherever they are now (B8): to read only. Writes and
    # workload counts drop them (`for_writing`).
    origin_unit_ids: frozenset[uuid.UUID] = frozenset()
    # Tasks of people reporting to the caller by manager line (S6-4), their own tasks included.
    reporting_user_ids: frozenset[uuid.UUID] = frozenset()
    # Non-superuser company-wide reader: sees all work, people's own tasks included.
    company_wide: bool = False

    def for_writing(self) -> "TaskView":
        return replace(self, origin_unit_ids=frozenset(), reporting_user_ids=frozenset())


def visible_tasks(view: TaskView) -> ColumnElement[bool]:
    """Their own tasks, the tasks of the units their read covers, their reporting team, and queues."""
    conditions = [own_tasks(view.user_id)]
    if view.company_wide:
        return true()
    if view.unit_ids:
        conditions.append(Task.owning_unit_id.in_(view.unit_ids))
    if view.queue_unit_ids:
        conditions.append(and_(Task.assignee_user_id.is_(None), Task.owning_unit_id.in_(view.queue_unit_ids)))
    if view.origin_unit_ids:
        conditions.append(Task.origin_unit_id.in_(view.origin_unit_ids))
    if view.reporting_user_ids:
        conditions.append(Task.assignee_user_id.in_(view.reporting_user_ids))
    return or_(*conditions)


async def ensure_task_visible(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, view: TaskView) -> None:
    """A task outside someone's view is "not found" for them."""
    found = await session.execute(
        select(Task.id).where(Task.id == task_id, Task.organization_id == org_id, visible_tasks(view))
    )
    if found.scalar_one_or_none() is None:
        raise TaskNotFoundError(str(task_id))


async def _get_task(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, lock: bool = False) -> Task:
    query = select(Task).where(Task.id == task_id, Task.organization_id == org_id)
    res = await session.execute(query.with_for_update() if lock else query)
    task = res.scalars().first()
    if not task:
        raise TaskNotFoundError(str(task_id))
    return task


async def _record_status_history(
    session: AsyncSession,
    task: Task,
    from_status: Optional[str],
    to_status: str,
    user_id: Optional[uuid.UUID],
    reason: Optional[str] = None,
    *,
    checker: Optional[uuid.UUID] = None,
) -> None:
    """
    One row of the task's history. Every status change passes here, so the reviewer's review task
    (services/review_tasks.py) follows the task in and out of review from here too. `checker`:
    the named checker of the workflow stage being entered, when the caller knows it.
    """
    session.add(
        TaskStatusHistory(task_id=task.id, from_status=from_status, to_status=to_status, changed_by=user_id, reason=reason)
    )
    if from_status == to_status or review_tasks.is_review_task(task):
        return
    await notify.record_status_change(session, task, from_status, to_status, user_id, reason)
    if to_status in review_tasks.REVIEW_STATUSES and from_status not in review_tasks.REVIEW_STATUSES:
        holder = checker if checker is not None else await _checker_of(session, task)
        await review_tasks.start_review(session, task, holder, user_id)
        return
    # A held task leaves review from where it was held.
    left = (task.attributes or {}).get("held_from_status") if from_status == "on_hold" else from_status
    outcome = review_tasks.outcome_of(left, to_status, handed_over=reason == _HANDED_OVER)
    if outcome is not None:
        await review_tasks.finish_review(session, task, outcome, user_id, reason)


def _review_task_holder(stage: Optional[Stage], task: Task) -> Optional[uuid.UUID]:
    """
    Who gets the review task: the person a review stage names as its checker (B2); nobody when the
    stage is checked by a pool (only the pool may move it on); else the task's reviewer.
    """
    selector = (stage.reviewer_selector or {}) if stage is not None and stage.status_category == "in_review" else {}
    if not selector:
        return task.reviewer_user_id
    value = selector.get("user_id")
    return uuid.UUID(str(value)) if value else None


async def _checker_of(session: AsyncSession, task: Task) -> Optional[uuid.UUID]:
    governed = await governing_stage(session, task.id)
    return _review_task_holder(governed[1] if governed else None, task)


# --- Task templates (task types: services/task_types.py) ---------------------------


def visible_task_types(org_id: uuid.UUID) -> ColumnElement[bool]:
    """The organization's own task types plus the built-in ones every organization shares."""
    return or_(TaskType.organization_id == org_id, TaskType.organization_id.is_(None))


async def _task_template_responses(session: AsyncSession, templates: list[TaskTemplate]) -> list[TaskTemplateResponse]:
    task_types = {}
    if templates:
        task_types = {
            t.id: t
            for t in (
                await session.execute(select(TaskType).where(TaskType.id.in_({t.task_type_id for t in templates})))
            ).scalars()
        }
    return [
        TaskTemplateResponse(
            id=template.id,
            code=template.code,
            task_type=TaskTypeRef.model_validate(task_types[template.task_type_id]),
            title_template=template.title_template,
            description=template.description,
            checklist=template.checklist or [],
            estimate_minutes=template.estimate_minutes,
            default_priority=template.default_priority,
            version=template.version_no,
        )
        for template in templates
    ]


async def list_task_templates(
    session: AsyncSession, org_id: uuid.UUID, limit: int, cursor: Optional[str]
) -> PageResponse[TaskTemplateResponse]:
    query = select(TaskTemplate).where(TaskTemplate.organization_id == org_id)
    rows, page = await paginate(session, query, TaskTemplate, limit, cursor, order_by=TaskTemplate.code)
    return PageResponse(data=await _task_template_responses(session, rows), page=page)


async def create_task_template(session: AsyncSession, org_id: uuid.UUID, data: TaskTemplateCreate) -> TaskTemplateResponse:
    taken = (
        await session.execute(
            select(TaskTemplate.id).where(TaskTemplate.organization_id == org_id, TaskTemplate.code == data.code)
        )
    ).first()
    if taken:
        raise DuplicateCodeError(data.code)
    task_type = await _find_task_type(session, org_id, data.task_type_code)
    template = TaskTemplate(
        organization_id=org_id,
        task_type_id=task_type.id,
        code=data.code,
        title_template=data.title_template,
        description=data.description,
        checklist=[item.model_dump() for item in data.checklist],
        estimate_minutes=data.estimate_minutes,
        default_priority=data.default_priority,
        version_no=1,
    )
    session.add(template)
    await session.flush()
    return (await _task_template_responses(session, [template]))[0]


async def update_task_template(
    session: AsyncSession, org_id: uuid.UUID, template_id: uuid.UUID, data: TaskTemplateUpdate, if_match: Optional[str]
) -> TaskTemplateResponse:
    template = (
        await session.execute(
            select(TaskTemplate).where(TaskTemplate.id == template_id, TaskTemplate.organization_id == org_id)
        )
    ).scalars().first()
    if not template:
        raise TaskTemplateNotFoundError(str(template_id))
    _check_if_match(if_match, template.version_no)

    changes = data.model_dump(exclude_unset=True)
    if changes.get("task_type_code"):
        template.task_type_id = (await _find_task_type(session, org_id, changes.pop("task_type_code"))).id
    if "checklist" in changes:
        template.checklist = [item.model_dump() for item in data.checklist or []]
        changes.pop("checklist")
    for field, value in changes.items():
        if value is not None or field in ("description", "estimate_minutes"):
            setattr(template, field, value)
    template.version_no += 1
    await session.flush()
    return (await _task_template_responses(session, [template]))[0]


# --- Tasks ---------------------------------------------------------------


async def list_tasks(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    filters: TaskFilters,
    limit: int,
    cursor: Optional[str],
    page: Optional[int] = None,
) -> PageResponse[TaskResponse]:
    """Tasks matching the filters, newest first; by number with `page`."""
    query = _filtered_tasks(org_id, caller_user_id, filters)
    rows, meta = await paginate(
        session, query, Task, limit, cursor, order_by=Task.created_at, descending=True, page=page
    )
    return PageResponse(data=await _task_responses(session, rows), page=meta)


def owning_unit_condition(
    owning_unit_id: Optional[uuid.UUID],
    *,
    include_sub_units: bool = False,
    scope_path: Optional[str] = None,
) -> Optional[ColumnElement[bool]]:
    if owning_unit_id is None:
        return None
    if include_sub_units and scope_path:
        return or_(
            Task.owning_unit_id == owning_unit_id,
            Task.scope_path.startswith(scope_path),
        )
    return Task.owning_unit_id == owning_unit_id


def _filtered_tasks(org_id: uuid.UUID, caller_user_id: uuid.UUID, filters: TaskFilters):
    query = select(Task).where(Task.organization_id == org_id)
    if filters.view is not None:
        query = query.where(visible_tasks(filters.view))
    if filters.requested_by is not None:
        query = query.where(Task.source == "request", Task.created_by == filters.requested_by)

    if filters.assignee == "me":
        query = query.where(Task.assignee_user_id == caller_user_id)
    elif filters.assignee:
        query = query.where(Task.assignee_user_id == _user_id_filter("assignee", filters.assignee))
    if filters.my_team:
        if filters.reporting_user_ids:
            query = query.where(Task.assignee_user_id.in_(filters.reporting_user_ids))
        else:
            query = query.where(Task.id.is_(None))
    if filters.unassigned:
        query = query.where(Task.assignee_user_id.is_(None))
    if filters.created_by is not None:
        query = query.where(Task.created_by == _me_or_user_id("created_by", filters.created_by, caller_user_id))
    if filters.reviewer is not None:
        query = query.where(Task.reviewer_user_id == _me_or_user_id("reviewer", filters.reviewer, caller_user_id))
    if filters.sources:
        query = query.where(Task.source.in_(filters.sources))
    if filters.origin_unit_id is not None:
        query = query.where(Task.origin_unit_id == filters.origin_unit_id)
    if filters.owning_unit_not is not None:
        query = query.where(or_(Task.owning_unit_id.is_(None), Task.owning_unit_id != filters.owning_unit_not))
    if filters.template_code is not None:
        templates = select(TaskTemplate.id).where(
            TaskTemplate.organization_id == org_id, TaskTemplate.code == filters.template_code
        )
        query = query.where(Task.template_id.in_(templates))
    if filters.owning_unit_ids is not None:
        query = query.where(Task.owning_unit_id.in_(filters.owning_unit_ids))
    unit_cond = owning_unit_condition(
        filters.owning_unit_id,
        include_sub_units=filters.include_sub_units,
        scope_path=filters.owning_unit_scope_path,
    )
    if unit_cond is not None:
        query = query.where(unit_cond)
    if filters.personal:
        query = query.where(Task.personal.is_(True))
    if filters.statuses:
        query = query.where(Task.status.in_(filters.statuses))
    if filters.priority is not None:
        query = query.where(Task.priority == filters.priority)
    if filters.subject_type is not None:
        query = query.where(Task.subject_type == filters.subject_type)
    if filters.subject_id is not None:
        query = query.where(Task.subject_id == filters.subject_id)
    if filters.work_unit_id is not None:
        workstreams = (
            select(WorkUnit.id).where(
                WorkUnit.organization_id == org_id, WorkUnit.parent_work_unit_id == filters.work_unit_id
            )
            if filters.include_workstreams
            else None
        )
        query = query.where(
            or_(
                _matches_work_unit(Task.work_unit_id, filters.work_unit_id, workstreams),
                and_(
                    Task.subject_type == WORK_UNIT_SUBJECT,
                    _matches_work_unit(Task.subject_id, filters.work_unit_id, workstreams),
                ),
            )
        )
    if filters.task_types:
        type_ids = select(TaskType.id).where(
            or_(TaskType.organization_id == org_id, TaskType.organization_id.is_(None)), TaskType.code.in_(filters.task_types)
        )
        query = query.where(Task.task_type_id.in_(type_ids))
    if filters.discipline:
        query = query.where(_in_discipline(filters.discipline))
    if filters.due_before is not None:
        query = query.where(Task.due_at <= filters.due_before)
    if filters.due_from is not None:
        query = query.where(Task.due_at >= _day_start(filters.due_from))
    if filters.due_to is not None:
        query = query.where(Task.due_at < _day_start(filters.due_to + timedelta(days=1)))
    if filters.overdue:
        query = query.where(Task.due_at < datetime.now(timezone.utc), Task.status.notin_(_TERMINAL_TASK_STATUSES))
    if filters.q:
        term = f"%{filters.q}%"
        query = query.where((Task.title.ilike(term)) | (Task.code.ilike(term)) | (Task.description.ilike(term)))
    return query


def _day_start(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)


def _matches_work_unit(column, work_unit_id: uuid.UUID, workstreams) -> ColumnElement[bool]:
    direct = column == work_unit_id
    return or_(direct, column.in_(workstreams)) if workstreams is not None else direct


def _in_discipline(discipline: str):
    in_profile = Task.task_type_id.in_(select(TaskTypeProfile.task_type_id).where(TaskTypeProfile.discipline == discipline))
    if discipline != "general":
        return in_profile
    # A type without a profile is a plain, general one.
    return or_(in_profile, Task.task_type_id.notin_(select(TaskTypeProfile.task_type_id)))


def _work_order():
    """Most urgent first: priority, then the nearest due date (none last), then the oldest."""
    return (Task.priority.asc(), Task.due_at.is_(None).asc(), Task.due_at.asc(), Task.created_at.asc(), Task.id.asc())


async def get_board(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    filters: TaskFilters,
    group_by: str,
    per_column: int,
    done_within_days: int,
) -> BoardResponse:
    """
    The tasks as board columns: by status (to do, in progress, in review, blocked, on hold,
    recently done), or the open ones by assignee, priority or task type. Each column carries its full
    count and its first `per_column` tasks, most urgent first.
    """
    base = _filtered_tasks(org_id, caller_user_id, filters)
    if group_by == "status":
        recent = datetime.now(timezone.utc) - timedelta(days=done_within_days)
        columns = [
            (key, label, statuses, base.where(Task.status.in_(statuses), *([Task.completed_at >= recent] if key == "done" else [])))
            for key, label, statuses in _STATUS_COLUMNS
        ]
    else:
        columns = await _grouped_columns(session, base.where(Task.status.notin_(_TERMINAL_TASK_STATUSES)), group_by)

    built: list[tuple[str, Optional[str], list[str], int, list[Task]]] = []
    for key, label, statuses, query in columns:
        count = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
        rows = list((await session.execute(query.order_by(*_work_order()).limit(per_column))).scalars().all())
        built.append((key, label, statuses, count, rows))

    responses = iter(await _task_responses(session, [task for *_, rows in built for task in rows]))
    return BoardResponse(
        group_by=group_by,
        columns=[
            BoardColumn(
                key=key,
                label=label,
                statuses=statuses,
                count=count,
                tasks=[next(responses) for _ in rows],
                has_more=count > len(rows),
            )
            for key, label, statuses, count, rows in built
        ],
    )


async def _grouped_columns(session: AsyncSession, open_tasks, group_by: str) -> list:
    """(key, label, statuses, query) per assignee / priority / task type the open tasks have."""
    column = {"assignee": Task.assignee_user_id, "priority": Task.priority, "task_type": Task.task_type_id}[group_by]
    grouped = open_tasks.subquery()
    counts = (
        await session.execute(select(grouped.c[column.key], func.count()).group_by(grouped.c[column.key]))
    ).all()
    keys = [key for key, _ in sorted(counts, key=lambda row: (-row[1], str(row[0])))]
    if group_by == "priority":
        keys = sorted(keys)
    labels: dict = {}
    if group_by == "task_type" and keys:
        labels = dict((await session.execute(select(TaskType.id, TaskType.name).where(TaskType.id.in_(keys)))).all())
    return [
        (
            str(key) if key is not None else _UNASSIGNED,
            labels.get(key),
            [],
            open_tasks.where(column.is_(None) if key is None else column == key),
        )
        for key in keys
    ]


async def get_queue(
    session: AsyncSession, org_id: uuid.UUID, caller_user_id: uuid.UUID, filters: TaskFilters, limit: int
) -> QueueResponse:
    """
    What to work next, one after another: the caller's actionable tasks (or a team's unassigned
    ones, to claim), nearest due first, so SLA clocks and scheduled touches come up in time.
    """
    if not filters.statuses:
        filters = replace(filters, statuses=_ACTIONABLE_TASK_STATUSES)
    query = _filtered_tasks(org_id, caller_user_id, filters)
    total = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    order = (Task.due_at.is_(None).asc(), Task.due_at.asc(), Task.priority.asc(), Task.created_at.asc(), Task.id.asc())
    rows = list((await session.execute(query.order_by(*order).limit(limit))).scalars().all())
    return QueueResponse(data=await _task_responses(session, rows), total=total)


def _me_or_user_id(field: str, value: str, caller_user_id: uuid.UUID) -> uuid.UUID:
    return caller_user_id if value == "me" else _user_id_filter(field, value)


def _user_id_filter(field: str, value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise ValidationFailedError(field, "Must be 'me' or a user id") from None


async def task_type_by_code(session: AsyncSession, org_id: uuid.UUID, code: str) -> tuple[TaskType, Profile]:
    """A task type the organization can use (its own or built-in) with its profile; not found otherwise."""
    task_type = await _find_task_type(session, org_id, code)
    return task_type, await load_profile(session, task_type.id)


async def _find_task_type(session: AsyncSession, org_id: uuid.UUID, code: str) -> TaskType:
    """The organization's own task type with this code, or the built-in one."""
    task_type = (
        await session.execute(
            select(TaskType).where(visible_task_types(org_id), TaskType.code == code)
        )
    ).scalars().first()
    if not task_type:
        raise TaskTypeNotFoundError(code)
    return task_type


async def subject_work_unit(
    session: AsyncSession, org_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID
) -> Optional[WorkUnit]:
    """The work unit a task is about, checked to be the organization's; None for other subjects."""
    if subject_type != WORK_UNIT_SUBJECT:
        return None
    work_unit = (
        await session.execute(select(WorkUnit).where(WorkUnit.id == subject_id, WorkUnit.organization_id == org_id))
    ).scalars().first()
    if not work_unit:
        raise SubjectNotFoundError()
    return work_unit


async def create_task(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    data: TaskCreate,
    people: PeopleDirectory,
    source: str = "manual",
    origin_unit_id: Optional[uuid.UUID] = None,
    *,
    revenue: Any = None,
    people_hr: Any = None,
) -> TaskResponse:
    task_type = await _find_task_type(session, org_id, data.task_type_code)
    profile = await load_profile(session, task_type.id)
    if profile.archived:
        raise TaskTypeArchivedError(task_type.code)
    attributes = clean_attributes(
        profile.fields,
        data.attributes,
        enforce_required=True,
        context={"priority": data.priority or "p3", "task_type_code": task_type.code},
    )
    work_unit = await subject_work_unit(session, org_id, data.subject.type, data.subject.id) if data.subject else None
    parent_task = await _get_task(session, org_id, data.parent_task_id) if data.parent_task_id is not None else None
    resolved_work_unit_id = work_unit.id if work_unit else (parent_task.work_unit_id if parent_task and data.subject is None else None)

    effective_owning_unit_id = data.owning_unit_id
    if data.assignee_rule is not None:
        assignee_rule_to_store = data.assignee_rule
        assignee_id = await resolve_assignee_rule(
            session,
            people,
            org_id,
            data.assignee_rule,
            owning_unit_id=effective_owning_unit_id,
            creator_id=user_id,
            reference_user_id=data.assignee_user_id,
            subject_type=data.subject.type if data.subject else None,
            subject_id=data.subject.id if data.subject else None,
            work_unit_id=resolved_work_unit_id,
            revenue=revenue,
            people_hr=people_hr,
        )
        if effective_owning_unit_id is None and assignee_id is not None and assignee_id != user_id:
            home_unit = await _home_unit_for(people, org_id, assignee_id)
            if home_unit is not None:
                effective_owning_unit_id = home_unit
    else:
        assignee_rule_to_store = None
        assignee_id = data.assignee_user_id
        if effective_owning_unit_id is None and assignee_id is not None and assignee_id != user_id:
            home_unit = await _home_unit_for(people, org_id, assignee_id)
            if home_unit is not None:
                effective_owning_unit_id = home_unit
        if assignee_id is not None:
            await ensure_assignable(session, people, org_id, effective_owning_unit_id, assignee_id)
    await _refuse_self_review(session, org_id, assignee_id, data.reviewer_user_id)

    created_at = (
        datetime.combine(data.created_on, datetime.min.time(), tzinfo=timezone.utc)
        if data.created_on
        else datetime.now(timezone.utc)
    )
    period_unit = work_unit or (await session.get(WorkUnit, resolved_work_unit_id) if resolved_work_unit_id else None)
    period_id: Optional[uuid.UUID] = None
    if period_unit is not None:
        target_day = (data.start_at or data.due_at or created_at).date()
        period = await attach_current_period(session, period_unit, target_day)
        period_id = period.id if period is not None else None

    task = await _insert_task(
        session,
        org_id,
        user_id,
        task_type=task_type,
        profile=profile,
        subject_type=data.subject.type if data.subject else None,
        subject_id=data.subject.id if data.subject else None,
        work_unit_id=resolved_work_unit_id,
        title=data.title,
        description=data.description,
        owning_unit_id=effective_owning_unit_id,
        assignee_user_id=assignee_id,
        assignee_rule=assignee_rule_to_store,
        reviewer_user_id=data.reviewer_user_id,
        priority=data.priority or "p3",
        start_at=data.start_at,
        due_at=data.due_at,
        estimate_minutes=data.estimate_minutes,
        parent_task_id=data.parent_task_id,
        attributes={**attributes, "labels": data.labels or []},
        source=source,
        created_at=created_at,
        checklist=[(item.text, item.mandatory if item.mandatory is not None else True) for item in data.checklist or []],
        origin_unit_id=origin_unit_id,
        people=people,
        period_id=period_id,
    )
    if task.assignee_user_id is not None:
        notify.assigned(session, task, user_id)
    elif assignee_rule_to_store is not None:
        notify.unassigned_place_holder(session, task, user_id)
    else:
        await _give_out_by_team_policy(session, people, org_id, task)
    await notify.created(session, task, user_id)
    await _start_type_workflow(session, people, task, user_id)
    return await _build_task_response(session, task)


async def _start_type_workflow(session: AsyncSession, people: Optional[PeopleDirectory], task: Task, user_id: Optional[uuid.UUID]) -> None:
    """A new task follows its type's workflow, if the organization gave the type one (services/task_workflows.py)."""
    # Imported here: task_workflows builds on this module and on the workflow engine, which does too.
    from services.task_workflows import follow_type_workflow

    await follow_type_workflow(session, people, task, user_id)


async def _give_out_by_team_policy(session: AsyncSession, people: Optional[PeopleDirectory], org_id: uuid.UUID, task: Task) -> None:
    """A task left in its team's queue goes to whoever the team's assignment policy picks, if the team has one."""
    if people is None or task.owning_unit_id is None or task.assignee_user_id is not None or task.status != "open":
        return
    pick = await pick_assignee(session, people, org_id, task.owning_unit_id)
    if pick is None:
        return
    task.assignee_user_id = pick.user_id
    task.status = "assigned"
    task.updated_at = datetime.now(timezone.utc)
    # Nobody assigned it: the policy did.
    session.add(TaskAssignment(task_id=task.id, unit_id=task.owning_unit_id, user_id=pick.user_id, assigned_by=None))
    await _record_status_history(session, task, "open", "assigned", None, pick.reason)
    notify.assigned(session, task, None)
    await session.flush()


async def _insert_task(
    session: AsyncSession,
    org_id: uuid.UUID,
    created_by: uuid.UUID,
    *,
    task_type: TaskType,
    profile: Profile,
    subject_type: Optional[str],
    subject_id: Optional[uuid.UUID],
    work_unit_id: Optional[uuid.UUID],
    title: str,
    description: Optional[str],
    owning_unit_id: Optional[uuid.UUID],
    assignee_user_id: Optional[uuid.UUID],
    reviewer_user_id: Optional[uuid.UUID],
    priority: str,
    start_at: Optional[datetime],
    due_at: Optional[datetime],
    estimate_minutes: Optional[int],
    parent_task_id: Optional[uuid.UUID],
    attributes: dict,
    source: str,
    created_at: datetime,
    checklist: list[tuple[str, bool]],
    origin_unit_id: Optional[uuid.UUID] = None,
    people: Optional[PeopleDirectory] = None,
    scope_path: Any = _UNSET_SCOPE_PATH,
    recurring_rule_id: Optional[uuid.UUID] = None,
    assignee_rule: Optional[dict] = None,
    personal: Optional[bool] = None,
    period_id: Optional[uuid.UUID] = None,
) -> Task:
    """
    A new task with its checklist, first assignment and first history entry. Without a due
    date of its own, a task whose type has a resolution SLA is due when the SLA runs out.

    A task made without a team takes its assignee's home team from the company structure (when
    Identity knows it). One made by someone for themselves is still `personal`; `personal`
    given (a follow-up) carries the flag over instead.
    """
    if personal is None:
        personal = owning_unit_id is None and created_by is not None and created_by == assignee_user_id
    if owning_unit_id is None and assignee_user_id is not None:
        owning_unit_id = await _home_unit_for(people, org_id, assignee_user_id)
        if owning_unit_id is not None:
            scope_path = _UNSET_SCOPE_PATH
    sla_due = resolution_due_at(created_at, profile, priority, calendar=await _calendar_for(session, org_id, owning_unit_id))
    if due_at is None and sla_due is not None:
        due_at = sla_due
        attributes = {**attributes, "due_from_sla": True}
    resolved_scope_path = (
        await resolve_scope_path(people, org_id, owning_unit_id)
        if scope_path is _UNSET_SCOPE_PATH
        else scope_path
    )
    status_value = "assigned" if assignee_user_id else "open"

    task = Task(
        organization_id=org_id,
        code=await next_task_code(session, org_id),
        subject_type=subject_type,
        subject_id=subject_id,
        work_unit_id=work_unit_id,
        period_id=period_id,
        source=source,
        title=title,
        description=description,
        owning_unit_id=owning_unit_id,
        origin_unit_id=origin_unit_id or owning_unit_id,
        scope_path=resolved_scope_path,
        recurring_rule_id=recurring_rule_id,
        personal=personal,
        assignee_user_id=assignee_user_id,
        assignee_rule=assignee_rule,
        reviewer_user_id=reviewer_user_id,
        task_type_id=task_type.id,
        priority=priority,
        status=status_value,
        start_at=start_at,
        due_at=due_at,
        estimate_minutes=estimate_minutes,
        parent_task_id=parent_task_id,
        attributes=attributes,
        created_by=created_by,
        version=1,
        created_at=created_at,
        updated_at=datetime.now(timezone.utc),
    )
    session.add(task)
    await session.flush()

    for seq, (text, mandatory) in enumerate(checklist, start=1):
        session.add(ChecklistItem(task_id=task.id, seq=seq, text=text, mandatory=mandatory))
    if assignee_user_id is not None:
        session.add(TaskAssignment(task_id=task.id, unit_id=owning_unit_id, user_id=assignee_user_id, assigned_by=created_by))
    if reviewer_user_id is not None:
        session.add(
            TaskAssignment(
                task_id=task.id, unit_id=owning_unit_id, user_id=reviewer_user_id, assignment_role="reviewer", assigned_by=created_by
            )
        )

    await _record_status_history(session, task, None, status_value, created_by)
    await session.flush()
    return task


async def create_stage_task(
    session: AsyncSession,
    organization_id: uuid.UUID,
    template: TaskTemplate,
    *,
    title: Optional[str],
    subject_type: str,
    subject_id: uuid.UUID,
    work_unit_id: Optional[uuid.UUID],
    owning_unit_id: Optional[uuid.UUID],
    assignee_user_id: Optional[uuid.UUID],
    due_at: Optional[datetime],
    workflow_instance_id: uuid.UUID,
    stage_run_id: uuid.UUID,
    required: bool,
    people: Optional[PeopleDirectory] = None,
    scope_path: Any = _UNSET_SCOPE_PATH,
    recurring_rule_id: Optional[uuid.UUID] = None,
    assignee_rule: Optional[dict] = None,
) -> Task:
    """A task a workflow creates when a stage is entered, from one of the organization's task
    templates. Nobody created it, so it has no creator; `required` ones hold the stage open.
    Without a team of its own it takes its assignee's home team."""
    if owning_unit_id is None and assignee_user_id is not None:
        owning_unit_id = await _home_unit_for(people, organization_id, assignee_user_id)
        if owning_unit_id is not None:
            scope_path = _UNSET_SCOPE_PATH
    resolved_scope_path = (
        await resolve_scope_path(people, organization_id, owning_unit_id)
        if scope_path is _UNSET_SCOPE_PATH
        else scope_path
    )
    status_value = "assigned" if assignee_user_id else "open"
    task = Task(
        organization_id=organization_id,
        code=await next_task_code(session, organization_id),
        subject_type=subject_type,
        subject_id=subject_id,
        work_unit_id=work_unit_id,
        workflow_instance_id=workflow_instance_id,
        stage_run_id=stage_run_id,
        source="workflow",
        title=title or template.title_template,
        description=template.description,
        owning_unit_id=owning_unit_id,
        origin_unit_id=owning_unit_id,
        scope_path=resolved_scope_path,
        recurring_rule_id=recurring_rule_id,
        assignee_user_id=assignee_user_id,
        task_type_id=template.task_type_id,
        template_id=template.id,
        priority=template.default_priority,
        status=status_value,
        due_at=due_at,
        estimate_minutes=template.estimate_minutes,
        attributes={"labels": [], "required_for_stage": required},
        created_by=None,
        version=1,
    )
    session.add(task)
    await session.flush()
    for seq, item in enumerate(template.checklist or [], start=1):
        session.add(ChecklistItem(task_id=task.id, seq=seq, text=item["text"], mandatory=item.get("mandatory", True)))
    if assignee_user_id is not None:
        session.add(TaskAssignment(task_id=task.id, unit_id=owning_unit_id, user_id=assignee_user_id))
    await _record_status_history(session, task, None, status_value, None, "Created by the workflow")
    return task


async def open_required_stage_tasks(session: AsyncSession, stage_run_id: uuid.UUID) -> list[Task]:
    """The stage run's required tasks that are still open: the workflow can't leave the stage yet."""
    tasks = await session.execute(
        select(Task).where(Task.stage_run_id == stage_run_id, Task.status.notin_(_TERMINAL_TASK_STATUSES))
    )
    return [t for t in tasks.scalars().all() if (t.attributes or {}).get("required_for_stage")]


async def get_task(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    return await _build_task_response(session, task)


# What the assignee may change on their own task without managing tasks in general.
_ASSIGNEE_EDITABLE = {"progress_pct", "attributes", "labels"}


async def update_task(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, data: TaskUpdate, if_match: Optional[str]
) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    changes = data.model_dump(exclude_unset=True)
    if not actor.has(permissions.TASK_WRITE) and not (actor.has(permissions.TASK_PERSONAL) and is_own_personal(actor, task)):
        # The assignee fills in their own task (its fields, progress); the rest is a manager's.
        if task.assignee_user_id != actor.user_id or set(changes) - _ASSIGNEE_EDITABLE:
            raise PermissionDeniedError(permissions.TASK_WRITE)
    _check_if_match(if_match, task.version)

    if data.estimate_minutes is not None and task.status in _TERMINAL_TASK_STATUSES:
        raise FieldNotEditableInStatusError("estimate_minutes", task.status)

    before = _editable_snapshot(task)

    if data.title is not None:
        task.title = data.title
    if data.description is not None:
        task.description = data.description
    if data.estimate_minutes is not None:
        task.estimate_minutes = data.estimate_minutes
    if data.progress_pct is not None:
        task.progress_pct = data.progress_pct

    profile = await load_profile(session, task.task_type_id)
    attrs = dict(task.attributes or {})
    if data.attributes is not None:
        attr_context = await _task_attribute_context(
            session, task, profile.fields, priority=data.priority or task.priority
        )
        attrs = merge_attributes(attrs, data.attributes, profile.fields, context=attr_context)
    if data.labels is not None:
        attrs["labels"] = data.labels
    if data.due_at is not None:
        task.due_at = data.due_at
        attrs.pop("due_from_sla", None)
    if data.priority is not None and data.priority != task.priority:
        task.priority = data.priority
        if attrs.get("due_from_sla"):
            # The SLA-given due date follows the new priority's target.
            now = datetime.now(timezone.utc)
            calendar = await _calendar_for(session, org_id, task.owning_unit_id)
            task.due_at = resolution_due_at(task.created_at, profile, task.priority, paused_minutes(task, now, calendar), calendar)
            if task.due_at is None:
                attrs.pop("due_from_sla", None)
    task.attributes = attrs

    edits = _edits_between(before, _editable_snapshot(task))
    if edits:
        session.add(TaskEdit(task_id=task.id, edited_by=actor.user_id, changes=edits))

    task.updated_at = datetime.now(timezone.utc)
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


# Task details whose edits are logged, and the keys of `attributes` that are bookkeeping, not edits.
_LOGGED_FIELDS = ("title", "description", "priority", "due_at", "estimate_minutes", "progress_pct")
_BOOKKEEPING_ATTRIBUTES = frozenset({"due_from_sla"})


def _plain(value: Any) -> Any:
    """A value as the log keeps it: JSON-safe (times as ISO text, in UTC)."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat() if value.tzinfo else value.replace(tzinfo=timezone.utc).isoformat()
    return value


def _editable_snapshot(task: Task) -> dict[str, Any]:
    """The task's editable details now, one entry each; attributes are split by key ("attributes.<key>")."""
    snapshot = {name: _plain(getattr(task, name)) for name in _LOGGED_FIELDS}
    for key, value in (task.attributes or {}).items():
        if key not in _BOOKKEEPING_ATTRIBUTES:
            snapshot[f"attributes.{key}"] = value
    return snapshot


def _edits_between(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """What changed between two snapshots, in field order; a value that was added or removed shows as None."""
    return [
        {"field": field, "from": before.get(field), "to": after.get(field)}
        for field in dict.fromkeys([*before, *after])
        if before.get(field) != after.get(field)
    ]


async def list_task_edits(
    session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, limit: int, cursor: Optional[str]
) -> PageResponse[TaskEditResponse]:
    """Every logged edit of the task's details, oldest first."""
    await _get_task(session, org_id, task_id)
    query = select(TaskEdit).where(TaskEdit.task_id == task_id)
    rows, page = await paginate(session, query, TaskEdit, limit, cursor, order_by=TaskEdit.edited_at)
    data = [
        TaskEditResponse(
            id=edit.id, at=edit.edited_at, by=user_ref(edit.edited_by),
            changes=[TaskEditChange(**change) for change in edit.changes],
        )
        for edit in rows
    ]
    return PageResponse(data=data, page=page)


async def _end_assignments(session: AsyncSession, task_id: uuid.UUID, role: str, reason: str) -> None:
    """Close whoever currently holds `role` on the task, so the history shows until when."""
    current = await session.execute(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task_id, TaskAssignment.assignment_role == role, TaskAssignment.ended_at.is_(None)
        )
    )
    now = datetime.now(timezone.utc)
    for assignment in current.scalars():
        assignment.ended_at = now
        assignment.end_reason = reason


async def assign_task(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
    data: TaskAssign,
    if_match: Optional[str],
    people: PeopleDirectory,
    *,
    revenue: Any = None,
    people_hr: Any = None,
) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    _check_if_match(if_match, task.version)

    if task.status in _TERMINAL_TASK_STATUSES:
        raise InvalidStateTransitionError(task.status, "assigned")

    from_status = task.status
    if data.assignee_rule is not None:
        target_assignee_id = await resolve_assignee_rule(
            session,
            people,
            org_id,
            data.assignee_rule,
            owning_unit_id=task.owning_unit_id,
            creator_id=task.created_by,
            reference_user_id=data.assignee_user_id or task.assignee_user_id,
            subject_type=task.subject_type,
            subject_id=task.subject_id,
            work_unit_id=task.work_unit_id,
            revenue=revenue,
            people_hr=people_hr,
        )
        task.assignee_rule = data.assignee_rule
    else:
        target_assignee_id = data.assignee_user_id
        task.assignee_rule = None
        if target_assignee_id is not None:
            await ensure_assignable(session, people, org_id, task.owning_unit_id, target_assignee_id)

    await _refuse_self_review(
        session, org_id, target_assignee_id,
        data.reviewer_user_id if data.reviewer_user_id is not None else task.reviewer_user_id,
    )
    newly_assigned = target_assignee_id is not None and task.assignee_user_id != target_assignee_id
    unassigned_changed = target_assignee_id is None and task.assignee_user_id is not None
    if newly_assigned or unassigned_changed:
        await _end_assignments(session, task.id, "assignee", data.note or "Reassigned")
        if target_assignee_id is not None:
            session.add(
                TaskAssignment(
                    task_id=task.id,
                    unit_id=task.owning_unit_id,
                    user_id=target_assignee_id,
                    assignment_role="assignee",
                    assigned_by=user_id,
                )
            )
    task.assignee_user_id = target_assignee_id
    if data.reviewer_user_id is not None and data.reviewer_user_id != task.reviewer_user_id:
        await _end_assignments(session, task.id, "reviewer", data.note or "Reviewer changed")
        session.add(
            TaskAssignment(
                task_id=task.id,
                unit_id=task.owning_unit_id,
                user_id=data.reviewer_user_id,
                assignment_role="reviewer",
                assigned_by=user_id,
            )
        )
        task.reviewer_user_id = data.reviewer_user_id
        if task.status in review_tasks.REVIEW_STATUSES:
            await review_tasks.move_review(session, task, await _checker_of(session, task), user_id)
    if target_assignee_id is not None and task.status in ("open", "draft"):
        task.status = "assigned"
    elif target_assignee_id is None and task.status == "assigned":
        task.status = "open"

    if task.status != from_status:
        await _record_status_history(session, task, from_status, task.status, user_id, data.note)
    await _restate_governed(session, task, user_id)
    if newly_assigned:
        notify.assigned(session, task, user_id)
    elif target_assignee_id is None and data.assignee_rule is not None:
        notify.unassigned_place_holder(session, task, user_id)

    task.updated_at = datetime.now(timezone.utc)
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def claim_task(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
    if_match: Optional[str],
    people: PeopleDirectory,
) -> TaskResponse:
    """
    Take an unassigned task from the team's queue (pull-based work: a sprint backlog, an SDR
    lead queue, a service desk). The row is locked so two people can't both take it; whether
    the caller belongs to the team is asked first, so the lock isn't held while identity answers.
    Only the team is read before the lock: a task loaded earlier would stay in the session as it
    was, and the locked read would hand back that stale copy instead of the row as it is now.
    """
    unit_id = await session.scalar(select(Task.owning_unit_id).where(Task.id == task_id, Task.organization_id == org_id))
    await ensure_assignable(session, people, org_id, unit_id, user_id)
    task = await _get_task(session, org_id, task_id, lock=True)
    _check_if_match(if_match, task.version)
    if task.assignee_user_id is not None:
        raise TaskAlreadyClaimedError()
    if task.status not in ("draft", "open"):
        raise InvalidStateTransitionError(task.status, "assigned")
    await _refuse_self_review(session, org_id, user_id, task.reviewer_user_id)

    from_status = task.status
    task.assignee_user_id = user_id
    task.assignee_rule = None
    task.status = "assigned"
    session.add(TaskAssignment(task_id=task.id, unit_id=task.owning_unit_id, user_id=user_id, assigned_by=user_id))
    await _record_status_history(session, task, from_status, task.status, user_id, "Taken from the team's queue")
    await _restate_governed(session, task, user_id)

    task.updated_at = datetime.now(timezone.utc)
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


# --- What moving a task's status brings with it ------------------------------------
# Shared by the task's own actions (start, submit, review) and by a workflow moving the task
# through its stages (services/workflow_instances.py), so both check and record the same things.


async def _waits_for_open_tasks(session: AsyncSession, task: Task) -> bool:
    """Whether a task it must wait for (finish-to-start) is still unfinished."""
    dependencies = await session.execute(
        select(TaskDependency).where(TaskDependency.task_id == task.id, TaskDependency.dependency_type == "FS")
    )
    for dependency in dependencies.scalars().all():
        blocker = await session.get(Task, dependency.depends_on_task_id)
        if blocker and blocker.status not in _TERMINAL_TASK_STATUSES:
            return True
    return False


def _picked_up(task: Task, now: datetime) -> None:
    """Work starts: its start time, and the first pick-up answers the response SLA."""
    if task.start_at is None:
        task.start_at = now
    attrs = dict(task.attributes or {})
    attrs.setdefault("responded_at", now.isoformat())
    task.attributes = attrs


def _uses_context_key(fields: list[TaskField], target: str) -> bool:
    return any(
        (f.show_when and f.show_when.input == target)
        or any(sf.show_when and sf.show_when.input == target for sf in f.fields)
        for f in fields
    )


async def _task_attribute_context(
    session: AsyncSession,
    task: Task,
    fields: list[TaskField],
    *,
    priority: Optional[str] = None,
    task_type_code: Optional[str] = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {"priority": priority or task.priority}
    if task_type_code is not None:
        ctx["task_type_code"] = task_type_code
    elif _uses_context_key(fields, "task_type_code"):
        task_type = await session.get(TaskType, task.task_type_id)
        if task_type is not None:
            ctx["task_type_code"] = task_type.code
    if _uses_context_key(fields, "stage_code"):
        governed = await governing_stage(session, task.id)
        if governed is not None:
            ctx["stage_code"] = governed[1].code
    return ctx


async def _ensure_ready_to_hand_in(
    session: AsyncSession,
    task: Task,
    profile: Profile,
    attrs: dict,
    more_issues: list[dict[str, str]],
    *,
    context: Optional[dict[str, Any]] = None,
) -> None:
    """Refuses to hand the work in while fields required on submit are empty or mandatory checklist items open."""
    issues = missing_on_submit(profile.fields, attrs, context=context) + more_issues
    if issues:
        raise TaskAttributesInvalidError(issues)
    pending = await session.execute(
        select(ChecklistItem).where(
            ChecklistItem.task_id == task.id, ChecklistItem.mandatory == True, ChecklistItem.done_at.is_(None)  # noqa: E712
        )
    )
    open_items = pending.scalars().all()
    if open_items:
        raise TaskChecklistIncompleteError([str(i.id) for i in open_items])


def _finished(task: Task, at: datetime) -> None:
    task.completed_at = at
    # Credit stays with whoever had it when it was done, whatever happens to it later.
    task.completed_by_assignee_id = task.assignee_user_id
    task.progress_pct = 100


async def _complete(
    session: AsyncSession,
    task: Task,
    at: datetime,
    user_id: Optional[uuid.UUID],
    note: Optional[str],
    *,
    people: Optional[PeopleDirectory] = None,
) -> None:
    """
    The task is done, by whichever path (submitted without review, passed review, a workflow's
    done stage): finished, its watchers told, and a sales task logged on the revenue record it
    was about when the company asks for that. For `after_done` recurring rules, also creates
    the next occurrence's task.
    """
    task.status = "done"
    _finished(task, at)
    await notify.done(session, task, user_id)
    await log_finished_task(session, task, user_id, note)
    await _maybe_advance_after_done(session, people, task, at)


# --- Tasks a workflow governs ----------------------------------------------------
# A task whose type follows a workflow (services/task_workflows.py) takes its status from the
# stage it is in: the stage's status category, and whether someone has the task.

_ENDED_INSTANCE = ("completed", "cancelled", "failed")


def status_in_stage(category: str, assignee_user_id: Optional[uuid.UUID]) -> str:
    """The task status a stage's category stands for: open and in-progress stages need someone to have the task."""
    if category == "open":
        return "assigned" if assignee_user_id else "open"
    if category == "in_progress":
        return "in_progress" if assignee_user_id else "open"
    return category  # in_review, done, cancelled: task statuses as they are


async def governing_stage(session: AsyncSession, task_id: uuid.UUID) -> Optional[tuple[WorkflowInstance, Stage]]:
    """The workflow governing the task and the stage it is in; None when no workflow governs it."""
    instance = (
        await session.execute(
            select(WorkflowInstance).where(
                WorkflowInstance.subject_type == TASK_SUBJECT,
                WorkflowInstance.subject_id == task_id,
                WorkflowInstance.governs_status.is_(True),
                WorkflowInstance.status.notin_(_ENDED_INSTANCE),
            )
        )
    ).scalars().first()
    if instance is None:
        return None
    run = (
        await session.execute(
            select(StageRun)
            .where(StageRun.instance_id == instance.id, StageRun.exited_at.is_(None))
            .order_by(StageRun.entered_at.desc())
        )
    ).scalars().first()
    stage = await session.get(Stage, run.stage_id) if run else None
    return (instance, stage) if stage else None


async def _refuse_if_governed(session: AsyncSession, task: Task) -> None:
    """Start, submit and review are the workflow's steps for a task it governs."""
    if await governing_stage(session, task.id) is not None:
        raise WorkflowGovernsStatusError()


async def _follow_stage(
    session: AsyncSession,
    task: Task,
    category: Optional[str],
    user_id: Optional[uuid.UUID],
    reason: str,
    now: datetime,
    note: Optional[str] = None,
    *,
    people: Optional[PeopleDirectory] = None,
    checker: Optional[uuid.UUID] = None,
) -> None:
    """
    Sets the status the stage stands for, with what that status brings (as the task's own
    actions do). Work going back from review starts a new review round and tells the assignee,
    with the step's note. `checker`: the entered stage's named checker, for the review task.
    """
    if category is None or task.status == "on_hold":
        # A task on hold keeps its place: resuming it takes the stage's status then.
        return
    to_status = status_in_stage(category, task.assignee_user_id)
    if to_status == task.status:
        return
    from_status = task.status
    task.status = to_status
    if from_status == "in_review" and to_status in ("open", "assigned", "in_progress"):
        task.review_round += 1
        notify.sent_back(session, task, user_id, note or "")
    if to_status == "in_progress":
        _picked_up(task, now)
    elif to_status == "in_review":
        notify.review_requested(session, task, user_id)
    elif to_status == "done":
        await _complete(session, task, now, user_id, note, people=people)
    elif to_status == "cancelled":
        await notify.cancelled(session, task, user_id, reason)
    history_reason = f"{reason}: {note.strip()}" if note and note.strip() else reason
    await _record_status_history(session, task, from_status, to_status, user_id, history_reason, checker=checker)


async def _restate_governed(session: AsyncSession, task: Task, user_id: Optional[uuid.UUID]) -> None:
    """After the task's assignee changes or it is unblocked: the status its stage stands for now."""
    governed = await governing_stage(session, task.id)
    if governed is None:
        return
    _, stage = governed
    await _follow_stage(session, task, stage.status_category, user_id, f"Workflow: {stage.name}", datetime.now(timezone.utc))


async def enter_task_stage(
    session: AsyncSession,
    people: Optional[PeopleDirectory],
    task: Task,
    stage: Stage,
    user_id: Optional[uuid.UUID],
    note: Optional[str] = None,
) -> None:
    """
    The workflow governing `task` entered `stage`. A stage owned by another team moves the task
    there as an accepted handover does: off its assignee into that team's queue, given out by the
    team's policy, and its head told when the company has alerts on. Then the task takes the
    status the stage stands for. The task's version moves on too, however the workflow was moved
    (its own step, the workflow panel, an approval), so a copy read before can't take a step
    from the new stage unseen.
    """
    now = datetime.now(timezone.utc)
    reason = f"Workflow: {stage.name}"
    unit_value = (stage.owner_unit_selector or {}).get("unit_id")
    unit_id = uuid.UUID(str(unit_value)) if unit_value else None
    moved = unit_id is not None and unit_id != task.owning_unit_id
    if moved:
        await _end_assignments(session, task.id, "assignee", reason)
        task.owning_unit_id = unit_id
        task.scope_path = await resolve_scope_path(people, task.organization_id, unit_id)
        task.assignee_user_id = None
        task.personal = False
    given_back = await _give_back_rework(session, people, task, stage)
    if stage.sla_minutes:
        await _start_stage_clock(session, task, stage)
    checker = _review_task_holder(stage, task)
    if task.status in review_tasks.REVIEW_STATUSES and stage.status_category == "in_review":
        # From one review stage straight into another: the status stays, so the history won't
        # say it. The first checker's review is done; the next stage's checker gets theirs.
        await review_tasks.finish_review(session, task, "passed", user_id, note)
        await review_tasks.start_review(session, task, checker, user_id)
    await _follow_stage(session, task, stage.status_category, user_id, reason, now, note, people=people, checker=checker)
    if moved and not given_back:
        if people is not None:
            await _give_out_by_team_policy(session, people, task.organization_id, task)
            await _follow_stage(session, task, stage.status_category, user_id, reason, now, people=people, checker=checker)
        if task.assignee_user_id is None and await team_alerts(session, task.organization_id):
            notify.request_for_team(session, task, user_id)
    task.updated_at = now
    task.version += 1
    await session.flush()


async def _in_timed_stage(session: AsyncSession, task: Task) -> bool:
    """Whether the task is in a workflow stage with its own time limit (B13)."""
    found = await session.scalar(
        select(Stage.id)
        .join(StageRun, StageRun.stage_id == Stage.id)
        .join(WorkflowInstance, WorkflowInstance.id == StageRun.instance_id)
        .where(
            WorkflowInstance.subject_type == TASK_SUBJECT, WorkflowInstance.subject_id == task.id,
            WorkflowInstance.governs_status.is_(True), StageRun.exited_at.is_(None), Stage.sla_minutes.is_not(None),
        )
        .limit(1)
    )
    return found is not None


async def _start_stage_clock(session: AsyncSession, task: Task, stage: Stage) -> None:
    """The stage's clock counts only pauses from now on: remember the task's paused minutes so far."""
    run = await session.scalar(
        select(StageRun)
        .join(WorkflowInstance, WorkflowInstance.id == StageRun.instance_id)
        .where(
            WorkflowInstance.subject_type == TASK_SUBJECT, WorkflowInstance.subject_id == task.id,
            StageRun.stage_id == stage.id, StageRun.exited_at.is_(None),
        )
        .order_by(StageRun.entered_at.desc())
        .limit(1)
    )
    if run is not None:
        run.paused_base = int((task.attributes or {}).get("sla_paused_minutes") or 0)


async def _rework_performer(
    session: AsyncSession, people: PeopleDirectory, task: Task, stage: Stage
) -> Optional[uuid.UUID]:
    """
    Who did this work stage of the task's workflow last time, if they may have it again: still
    active, and allowed the stage team's work. None otherwise, or if identity can't say now.
    """
    performer = await session.scalar(
        select(StageRun.performed_by)
        .join(WorkflowInstance, WorkflowInstance.id == StageRun.instance_id)
        .where(
            WorkflowInstance.subject_type == TASK_SUBJECT,
            WorkflowInstance.subject_id == task.id,
            StageRun.stage_id == stage.id,
            StageRun.status == "completed",
            StageRun.performed_by.is_not(None),
        )
        .order_by(StageRun.exited_at.desc())
        .limit(1)
    )
    if performer is None:
        return None
    try:
        still_here = await people.people(task.organization_id, user_id=performer)
    except TeamMembersUnavailableError:
        return None
    if not still_here:
        return None
    return await keep_if_assignable(session, people, task.organization_id, task.owning_unit_id, performer)


async def _give_back_rework(
    session: AsyncSession, people: Optional[PeopleDirectory], task: Task, stage: Stage
) -> bool:
    """
    With rework_to_previous on, a work stage the task comes back to goes to whoever did it last
    time (B7). Whether it was given back; when not, the task is given out as before.
    """
    if people is None or stage.status_category in (None, "in_review", "done", "cancelled"):
        return False
    if not await rework_to_previous(session, task.organization_id):
        return False
    performer = await _rework_performer(session, people, task, stage)
    if performer is None or performer == task.assignee_user_id:
        return performer is not None
    if task.assignee_user_id is not None:
        await _end_assignments(session, task.id, "assignee", f"Rework: back to who did {stage.name}")
    task.assignee_user_id = performer
    session.add(TaskAssignment(task_id=task.id, unit_id=task.owning_unit_id, user_id=performer, assigned_by=None))
    notify.assigned(session, task, None)
    return True


async def workflow_step_waits(session: AsyncSession, task_id: uuid.UUID) -> None:
    """A step of the task's workflow started or stopped waiting for approval: the task as people see it changed."""
    task = await session.get(Task, task_id)
    if task is not None:
        task.version += 1
        task.updated_at = datetime.now(timezone.utc)


async def _end_governing_workflow(session: AsyncSession, task: Task) -> None:
    """A cancelled task's workflow is cancelled with it."""
    governed = await governing_stage(session, task.id)
    if governed is None:
        return
    instance, _ = governed
    now = datetime.now(timezone.utc)
    instance.status = "cancelled"
    instance.completed_at = now
    instance.version += 1
    await session.execute(
        update(StageRun).where(StageRun.instance_id == instance.id, StageRun.exited_at.is_(None)).values(exited_at=now, status="cancelled")
    )


async def cancel_task_with_workflow(session: AsyncSession, task: Task, user_id: Optional[uuid.UUID], reason: str) -> None:
    """The workflow governing the task was cancelled: the task is cancelled with it."""
    if task.status in _TERMINAL_TASK_STATUSES:
        return
    from_status = task.status
    task.status = "cancelled"
    await _record_status_history(session, task, from_status, task.status, user_id, reason)
    await notify.cancelled(session, task, user_id, reason)
    task.updated_at = datetime.now(timezone.utc)
    task.version += 1


async def stage_entry_issues(session: AsyncSession, task: Task, category: Optional[str]) -> list[str]:
    """What keeps a governed task from entering a stage of this category: as start and submit would refuse."""
    reasons = []
    if task.status == "blocked":
        reasons.append("The task is blocked: unblock it first")
    if task.status == "on_hold":
        reasons.append("The task is on hold: resume it first")
    if category == "in_progress" and await _waits_for_open_tasks(session, task):
        reasons.append("It waits for tasks that aren't finished yet")
    if category in ("in_review", "done"):
        profile = await load_profile(session, task.task_type_id)
        attr_context = await _task_attribute_context(session, task, profile.fields)
        missing = missing_on_submit(profile.fields, task.attributes or {}, context=attr_context)
        if missing:
            # Name the fields as the form does ("Asset link"), not by key; a row inside a list
            # field has no label of its own here, so its message says what is missing.
            labels = {f"attributes.{f.key}": f.label for f in profile.fields}
            reasons.append("Fill in first: " + ", ".join(labels.get(issue["field"], issue["issue"]) for issue in missing))
        open_items = await session.execute(
            select(func.count()).select_from(ChecklistItem).where(
                ChecklistItem.task_id == task.id, ChecklistItem.mandatory == True, ChecklistItem.done_at.is_(None),  # noqa: E712
                # A stage's own items hold up leaving that stage only (services/stage_requirements.py).
                ChecklistItem.stage_run_id.is_(None),
            )
        )
        count = open_items.scalar_one()
        if count:
            reasons.append(f"{count} required checklist item(s) still open")
    return reasons


async def start_task(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, task_id: uuid.UUID, if_match: Optional[str]) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    _check_if_match(if_match, task.version)

    if task.assignee_user_id != user_id:
        raise NotAssigneeError()
    await _refuse_if_governed(session, task)
    if task.status not in ("assigned", "rework"):
        raise InvalidStateTransitionError(task.status, "in_progress")

    if await _waits_for_open_tasks(session, task):
        raise DependenciesOpenError()

    now = datetime.now(timezone.utc)
    from_status = task.status
    task.status = "in_progress"
    _picked_up(task, now)
    await _record_status_history(session, task, from_status, task.status, user_id)

    task.updated_at = now
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def block_task(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, data: TaskBlock, if_match: Optional[str]) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    if not _works_on(actor, task):
        raise NotAssigneeError()
    _check_if_match(if_match, task.version)

    if task.status in _TERMINAL_TASK_STATUSES or task.status in ("blocked", "on_hold"):
        raise InvalidStateTransitionError(task.status, "blocked")

    now = datetime.now(timezone.utc)
    from_status = task.status
    task.status = "blocked"
    attrs = dict(task.attributes or {})
    attrs["blocked_reason"] = data.reason
    if data.blocked_by_task_id:
        attrs["blocked_by_task_id"] = str(data.blocked_by_task_id)
    profile = await load_profile(session, task.task_type_id)
    if data.pause_sla and (profile.resolution_sla_minutes.get(task.priority) or await _in_timed_stage(session, task)):
        # Waiting on the client: the resolution clock stops until the task is unblocked.
        attrs["sla_paused_since"] = now.isoformat()
    task.attributes = attrs
    await _record_status_history(session, task, from_status, task.status, actor.user_id, data.reason)

    task.updated_at = now
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def unblock_task(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, if_match: Optional[str]) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    if not _works_on(actor, task):
        raise NotAssigneeError()
    _check_if_match(if_match, task.version)

    if task.status != "blocked":
        raise InvalidStateTransitionError(task.status, "in_progress")

    now = datetime.now(timezone.utc)
    _end_sla_pause(task, now, await _calendar_for(session, org_id, task.owning_unit_id))
    attrs = dict(task.attributes or {})
    attrs.pop("blocked_reason", None)
    attrs.pop("blocked_by_task_id", None)
    task.attributes = attrs
    governed = await governing_stage(session, task.id)
    category = governed[1].status_category if governed else None
    task.status = status_in_stage(category, task.assignee_user_id) if category else "in_progress"
    await _record_status_history(session, task, "blocked", task.status, actor.user_id)

    task.updated_at = now
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def hold_task(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, data: TaskHold, if_match: Optional[str]) -> TaskResponse:
    """Put a task on hold, from any open status, by anyone who can see it. Its reason is kept and its clock stops."""
    task = await _get_task(session, org_id, task_id)
    _check_if_match(if_match, task.version)

    if task.status in _TERMINAL_TASK_STATUSES or task.status == "on_hold":
        raise InvalidStateTransitionError(task.status, "on_hold")

    now = datetime.now(timezone.utc)
    from_status = task.status
    attrs = dict(task.attributes or {})
    attrs["held_from_status"] = from_status
    attrs["hold_reason"] = data.reason
    attrs["held_by"] = str(actor.user_id)
    attrs["held_at"] = now.isoformat()
    if "sla_paused_since" not in attrs:
        profile = await load_profile(session, task.task_type_id)
        if profile.resolution_sla_minutes.get(task.priority) or await _in_timed_stage(session, task):
            attrs["sla_paused_since"] = now.isoformat()
            attrs["hold_paused_sla"] = True
    task.attributes = attrs
    task.status = "on_hold"
    await _record_status_history(session, task, from_status, task.status, actor.user_id, data.reason)
    await notify.held(session, task, actor.user_id, data.reason)

    task.updated_at = now
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def resume_task(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, if_match: Optional[str]) -> TaskResponse:
    """Take a task off hold: back to the status it was held from (or the stage's status, if a workflow governs it)."""
    task = await _get_task(session, org_id, task_id)
    _check_if_match(if_match, task.version)

    if task.status != "on_hold":
        raise InvalidStateTransitionError(task.status, "resumed")
    attrs = dict(task.attributes or {})
    if not (str(actor.user_id) == attrs.get("held_by") or _works_on(actor, task)):
        raise NotHolderError()

    now = datetime.now(timezone.utc)
    if attrs.get("hold_paused_sla"):
        _end_sla_pause(task, now, await _calendar_for(session, org_id, task.owning_unit_id))
        attrs = dict(task.attributes or {})
    held_from = attrs.get("held_from_status") or "open"
    governed = await governing_stage(session, task.id)
    if governed is not None and governed[1].status_category and held_from != "blocked":
        target = status_in_stage(governed[1].status_category, task.assignee_user_id)
    elif held_from in ("assigned", "in_progress", "rework") and task.assignee_user_id is None:
        target = "open"
    elif held_from == "open" and task.assignee_user_id is not None:
        target = "assigned"
    else:
        target = held_from
    # The history is recorded while the hold's details are still on the task (see _record_status_history).
    task.status = "on_hold"
    task.attributes = attrs
    await _record_status_history(session, task, "on_hold", target, actor.user_id, "Resumed")
    for key in ("held_from_status", "hold_reason", "held_by", "held_at", "hold_paused_sla"):
        attrs.pop(key, None)
    task.attributes = attrs
    task.status = target
    await notify.resumed(session, task, actor.user_id)

    task.updated_at = now
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


def _end_sla_pause(task: Task, now: datetime, calendar: Optional[WorkCalendar]) -> None:
    """
    Add a running pause to the paused total (working minutes, given the team's calendar); an
    SLA-given due date moves out by as much.
    """
    attrs = dict(task.attributes or {})
    since = attrs.pop("sla_paused_since", None)
    if not since:
        return
    paused = max(0, int(clock_minutes(datetime.fromisoformat(since), now, calendar)))
    attrs["sla_paused_minutes"] = int(attrs.get("sla_paused_minutes") or 0) + paused
    if attrs.get("due_from_sla") and task.due_at is not None:
        task.due_at = clock_add(task.due_at, paused, calendar)
    task.attributes = attrs


async def submit_task(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
    data: TaskSubmit,
    if_match: Optional[str],
    people: PeopleDirectory,
) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    _check_if_match(if_match, task.version)

    if task.assignee_user_id != user_id:
        raise NotAssigneeError()
    if review_tasks.is_review_task(task):
        raise ReviewTaskClosesItselfError()
    await _refuse_if_governed(session, task)
    if task.status not in ("in_progress", "rework"):
        raise InvalidStateTransitionError(task.status, "submitted")

    task_type = await session.get(TaskType, task.task_type_id)
    profile = await load_profile(session, task.task_type_id)
    attr_context = {"priority": task.priority, "task_type_code": task_type.code if task_type else None}
    attrs = merge_attributes(dict(task.attributes or {}), data.attributes or {}, profile.fields, context=attr_context)
    await _ensure_ready_to_hand_in(
        session, task, profile, attrs, _outcome_issues(profile, data.outcome), context=attr_context
    )

    goes_for_review = await _reviewer_for_hand_in(session, people, org_id, user_id, task, task_type, data)

    now = datetime.now(timezone.utc)
    if data.outcome:
        attrs["outcome"] = data.outcome
    task.attributes = attrs
    from_status = task.status

    if goes_for_review:
        task.status = "submitted"
        notify.review_requested(session, task, user_id)
    else:
        await _complete(session, task, now, user_id, data.note, people=people)

    await _record_status_history(session, task, from_status, task.status, user_id, data.note)

    follow_up_at = _follow_up_at(profile, data, now)
    if follow_up_at is not None and not attrs.get("follow_up_task_id"):
        # Submitting never fails over the follow-up: if its person no longer qualifies, the team gets it.
        follow_up_assignee = await keep_if_assignable(session, people, org_id, task.owning_unit_id, task.assignee_user_id)
        follow_up = await _schedule_follow_up(
            session, org_id, user_id, task, task_type, profile, follow_up_at, follow_up_assignee, people=people
        )
        await _give_out_by_team_policy(session, people, org_id, follow_up)
        task.attributes = {**attrs, "follow_up_task_id": str(follow_up.id)}

    task.updated_at = now
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def _reviewer_for_hand_in(
    session: AsyncSession,
    people: PeopleDirectory,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    task: Task,
    task_type: Optional[TaskType],
    data: TaskSubmit,
) -> bool:
    """
    Whether the hand-in goes for review, naming the reviewer first when asked. A team's task
    goes when its kind needs review, as before. A personal task goes when its kind needs review
    (then someone must be named: REVIEWER_REQUIRED) or when it has a reviewer anyway.
    """
    needs_review = bool(task_type and task_type.requires_review)
    if not is_personal(task):
        if data.reviewer_user_id is not None:
            raise ValidationFailedError("reviewer_user_id", "Only a personal task names its reviewer when handed in")
        # With review rules on, a team task whose reviewer was named goes to them even when its
        # kind needs no review: naming a reviewer means the work is checked.
        if task.reviewer_user_id is not None and await refuses_self_review(session, org_id):
            return True
        return needs_review

    if data.reviewer_user_id is not None and data.reviewer_user_id != task.reviewer_user_id:
        await ensure_reviewer(people, org_id, user_id, data.reviewer_user_id)
        await _end_assignments(session, task.id, "reviewer", "Reviewer changed")
        session.add(
            TaskAssignment(
                task_id=task.id, unit_id=None, user_id=data.reviewer_user_id, assignment_role="reviewer", assigned_by=user_id
            )
        )
        task.reviewer_user_id = data.reviewer_user_id
    if needs_review and task.reviewer_user_id is None:
        raise ReviewerRequiredError()
    return needs_review or task.reviewer_user_id is not None


def _outcome_issues(profile: Profile, outcome: Optional[str]) -> list[dict[str, str]]:
    if not profile.outcomes:
        return [{"field": "outcome", "issue": "This kind of task records no outcome"}] if outcome else []
    if outcome is None:
        return [{"field": "outcome", "issue": "Choose how it went"}]
    if profile.outcome(outcome) is None:
        return [{"field": "outcome", "issue": f"Must be one of: {', '.join(o.code for o in profile.outcomes)}"}]
    return []


def _follow_up_at(profile: Profile, data: TaskSubmit, now: datetime) -> Optional[datetime]:
    """When the next touch is due: as asked, or as the outcome schedules it; None for no follow-up."""
    if data.skip_follow_up:
        return None
    if data.follow_up_at is not None:
        return data.follow_up_at
    outcome = profile.outcome(data.outcome) if data.outcome else None
    if outcome is None or outcome.follow_up_in_days is None:
        return None
    return now + timedelta(days=outcome.follow_up_in_days)


async def _schedule_follow_up(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    task: Task,
    task_type: TaskType,
    profile: Profile,
    due_at: datetime,
    assignee_user_id: Optional[uuid.UUID],
    *,
    people: Optional[PeopleDirectory] = None,
) -> Task:
    """
    The next touch of a cadence: same kind of task, same subject and team, one step on. It goes
    to `assignee_user_id` (the same person while they still qualify), else the team's queue.
    """
    attrs = task.attributes or {}
    title = task.title if task.title.startswith(_FOLLOW_UP_PREFIX) else f"{_FOLLOW_UP_PREFIX}{task.title}"
    return await _insert_task(
        session,
        org_id,
        user_id,
        task_type=task_type,
        profile=profile,
        subject_type=task.subject_type,
        subject_id=task.subject_id,
        work_unit_id=task.work_unit_id,
        title=title[:255],
        description=task.description,
        owning_unit_id=task.owning_unit_id,
        assignee_user_id=assignee_user_id,
        reviewer_user_id=task.reviewer_user_id,
        priority=task.priority,
        start_at=None,
        due_at=due_at,
        estimate_minutes=task.estimate_minutes,
        parent_task_id=task.parent_task_id,
        attributes={
            **carried_attributes(profile.fields, attrs),
            "labels": attrs.get("labels", []),
            "follow_up_of": str(task.id),
            "cadence_step": int(attrs.get("cadence_step") or 1) + 1,
        },
        source="followup",
        created_at=datetime.now(timezone.utc),
        checklist=[],
        people=people,
        personal=bool(task.personal),
        scope_path=(
            task.scope_path
            if (task.scope_path is not None or task.owning_unit_id is None)
            else _UNSET_SCOPE_PATH
        ),
    )


async def review_task(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    task_id: uuid.UUID,
    data: ReviewCreate,
    *,
    people: Optional[PeopleDirectory] = None,
) -> ReviewResponse:
    task = await _get_task(session, org_id, task_id)
    user_id = actor.user_id

    if not _may_review(actor, task):
        raise NotReviewerError()
    await _refuse_if_governed(session, task)
    if await task_review_refusal(session, org_id, user_id, task):
        raise MakerCheckerRequiredError()
    if task.status not in ("submitted", "in_review"):
        raise InvalidStateTransitionError(task.status, "reviewed")
    if data.result == "fail" and not data.feedback:
        raise FeedbackRequiredError()

    reviewed_at = (
        datetime.combine(data.reviewed_on, datetime.min.time(), tzinfo=timezone.utc)
        if data.reviewed_on
        else datetime.now(timezone.utc)
    )
    from_status = task.status
    # Rounds count every review: a pass after one send-back is round 2.
    round_no = task.review_round + 1
    if data.result == "fail":
        task.status = "rework"
        task.review_round += 1
        notify.sent_back(session, task, user_id, data.feedback or "")
    else:
        await _complete(session, task, reviewed_at, user_id, data.feedback, people=people)

    review = TaskReview(
        task_id=task.id,
        round=round_no,
        reviewer_id=user_id,
        maker_user_id=task.assignee_user_id,
        result=data.result,
        rating=data.rating,
        feedback=data.feedback,
        reviewed_at=reviewed_at,
    )
    session.add(review)
    await _record_status_history(session, task, from_status, task.status, user_id, data.feedback)

    task.updated_at = datetime.now(timezone.utc)
    task.version += 1
    await session.flush()
    await session.refresh(review)
    return _to_review_response(review)


async def cancel_task(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, data: TaskCancel, if_match: Optional[str]) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    # A task manager cancels any task; someone with only TASK_PERSONAL, their own personal ones.
    if not actor.has(permissions.TASK_WRITE) and not is_own_personal(actor, task):
        raise PermissionDeniedError(permissions.TASK_WRITE)
    _check_if_match(if_match, task.version)
    user_id = actor.user_id

    if task.status in _TERMINAL_TASK_STATUSES:
        raise InvalidStateTransitionError(task.status, "cancelled")

    from_status = task.status
    task.status = "cancelled"
    await _record_status_history(session, task, from_status, task.status, user_id, data.reason)
    await notify.cancelled(session, task, user_id, data.reason)
    await _end_governing_workflow(session, task)

    task.updated_at = datetime.now(timezone.utc)
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def add_checklist_item(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, data: ChecklistItemInput, if_match: Optional[str]
) -> TaskResponse:
    """
    One more item on an open task, last in the list: a task manager on any task they reach, or
    someone on their own personal task (A21). A mandatory item added while the task is in review
    doesn't hold up the review (A22). Recorded in the task's history with the status unchanged;
    the activity feed leaves such rows out (A20).
    """
    task = await _get_task(session, org_id, task_id, lock=True)
    if not actor.has(permissions.TASK_WRITE) and not is_own_personal(actor, task):
        raise PermissionDeniedError(permissions.TASK_WRITE)
    if if_match is not None:
        _check_if_match(if_match, task.version)
    if task.status in _TERMINAL_TASK_STATUSES:
        raise InvalidStateTransitionError(task.status, "checklist_add")

    last = await session.execute(select(func.max(ChecklistItem.seq)).where(ChecklistItem.task_id == task.id))
    text = data.text.strip()
    session.add(
        ChecklistItem(task_id=task.id, seq=(last.scalar_one() or 0) + 1, text=text, mandatory=bool(data.mandatory))
    )
    await _record_status_history(session, task, task.status, task.status, actor.user_id, f"Checklist item added: {text}")
    task.updated_at = datetime.now(timezone.utc)
    task.version += 1
    await session.flush()
    return await _build_task_response(session, task)


async def update_checklist_item(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, item_id: uuid.UUID, data: ChecklistItemUpdate) -> ChecklistItemResponse:
    task = await _get_task(session, org_id, task_id)
    if not _works_on(actor, task):
        raise NotAssigneeError()
    if task.status in _TERMINAL_TASK_STATUSES:
        raise InvalidStateTransitionError(task.status, "checklist_update")

    item = await session.get(ChecklistItem, item_id)
    if not item or item.task_id != task.id:
        raise ChecklistItemNotFoundError(str(item_id))

    item.done_at = datetime.now(timezone.utc) if data.done else None
    item.done_by = actor.user_id if data.done else None
    await session.flush()
    return _checklist_item_response(item)


async def get_task_history(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, limit: int, cursor: Optional[str]) -> PageResponse[TaskHistoryItemResponse]:
    await _get_task(session, org_id, task_id)
    query = select(TaskStatusHistory).where(TaskStatusHistory.task_id == task_id)
    rows, page = await paginate(session, query, TaskStatusHistory, limit, cursor, order_by=TaskStatusHistory.changed_at)
    data = [
        TaskHistoryItemResponse(
            at=h.changed_at, from_status=h.from_status, to_status=h.to_status, by=user_ref(h.changed_by), reason=h.reason
        )
        for h in rows
    ]
    return PageResponse(data=data, page=page)


async def list_reviews(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, limit: int, cursor: Optional[str]) -> PageResponse[ReviewResponse]:
    """Every review round, oldest first: what each reviewer decided and why."""
    await _get_task(session, org_id, task_id)
    query = select(TaskReview).where(TaskReview.task_id == task_id)
    rows, page = await paginate(session, query, TaskReview, limit, cursor, order_by=TaskReview.reviewed_at)
    return PageResponse(data=[_to_review_response(r) for r in rows], page=page)


def _to_review_response(review: TaskReview) -> ReviewResponse:
    return ReviewResponse(
        id=review.id,
        round=review.round,
        reviewer=user_ref(review.reviewer_id),
        maker=user_ref(review.maker_user_id),
        result=review.result,
        rating=review.rating,
        feedback=review.feedback,
        reviewed_at=review.reviewed_at,
    )


async def list_assignments(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, limit: int, cursor: Optional[str]) -> PageResponse[AssignmentResponse]:
    await _get_task(session, org_id, task_id)
    query = select(TaskAssignment).where(TaskAssignment.task_id == task_id)
    rows, page = await paginate(session, query, TaskAssignment, limit, cursor, order_by=TaskAssignment.assigned_at)
    data = [
        AssignmentResponse(
            id=a.id,
            user=user_ref(a.user_id),
            unit=unit_ref(a.unit_id),
            role=a.assignment_role,
            assigned_by=user_ref(a.assigned_by),
            assigned_at=a.assigned_at,
            ended_at=a.ended_at,
            end_reason=a.end_reason,
        )
        for a in rows
    ]
    return PageResponse(data=data, page=page)


_DEPENDENCY_TYPE_NAMES = {"FS": "finish_to_start", "SS": "start_to_start", "FF": "finish_to_finish"}


async def list_dependencies(
    session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, direction: str, limit: int, cursor: Optional[str]
) -> PageResponse[DependencyResponse]:
    """The tasks this one waits for (`waits_for`), or the ones waiting for it (`blocks`)."""
    await _get_task(session, org_id, task_id)
    if direction == "blocks":
        link, this_side = TaskDependency.task_id, TaskDependency.depends_on_task_id
    else:
        link, this_side = TaskDependency.depends_on_task_id, TaskDependency.task_id
    query = select(Task).join(TaskDependency, link == Task.id).where(this_side == task_id, Task.organization_id == org_id)
    rows, page = await paginate(session, query, Task, limit, cursor, order_by=Task.code)
    kinds = dict(
        (await session.execute(select(link, TaskDependency.dependency_type).where(this_side == task_id))).all()
    )
    data = [
        DependencyResponse(
            task_id=t.id, code=t.code, title=t.title, status=t.status, dependency_type=_DEPENDENCY_TYPE_NAMES.get(kinds.get(t.id), "finish_to_start")
        )
        for t in rows
    ]
    return PageResponse(data=data, page=page)


async def remove_dependency(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, depends_on_task_id: uuid.UUID) -> None:
    """Stop waiting for a task. Removing a link that isn't there changes nothing."""
    await _get_task(session, org_id, task_id)
    dependency = await session.get(TaskDependency, (task_id, depends_on_task_id))
    if dependency is not None:
        await session.delete(dependency)
        await session.flush()


# --- Time entries ------------------------------------------------------


async def list_task_time_entries(session: AsyncSession, org_id: uuid.UUID, actor: Actor, task_id: uuid.UUID, limit: int, cursor: Optional[str]) -> PageResponse[TimeEntryResponse]:
    await _get_task(session, org_id, task_id)
    query = select(TimeEntry).where(TimeEntry.task_id == task_id, TimeEntry.organization_id == org_id)
    if not actor.has(permissions.TIME_ENTRY_READ):
        # Without access to everyone's time, people see only what they logged themselves.
        query = query.where(TimeEntry.user_id == actor.user_id)
    rows, page = await paginate(session, query, TimeEntry, limit, cursor, order_by=TimeEntry.created_at, descending=True)
    return PageResponse(data=[_to_time_entry_response(e) for e in rows], page=page)


def _to_time_entry_response(entry: TimeEntry) -> TimeEntryResponse:
    return TimeEntryResponse(
        id=entry.id,
        task_id=entry.task_id,
        user=user_ref(entry.user_id),
        work_date=entry.work_date,
        minutes=entry.minutes,
        billable=entry.billable,
        note=entry.note,
        source=entry.source,
        created_at=entry.created_at,
    )


async def log_time(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, task_id: uuid.UUID, data: TimeEntryCreate) -> TimeEntryResponse:
    await _get_task(session, org_id, task_id)

    existing_res = await session.execute(
        select(TimeEntry).where(TimeEntry.organization_id == org_id, TimeEntry.user_id == user_id, TimeEntry.work_date == data.work_date)
    )
    already_logged = sum(e.minutes for e in existing_res.scalars().all())
    if already_logged + data.minutes > 1440:
        raise DailyMinutesExceededError()

    entry = TimeEntry(
        organization_id=org_id,
        task_id=task_id,
        user_id=user_id,
        work_date=data.work_date,
        started_at=data.started_at,
        ended_at=data.ended_at,
        minutes=data.minutes,
        billable=data.billable if data.billable is not None else True,
        source="manual",
        note=data.note,
    )
    session.add(entry)

    task = await session.get(Task, task_id)
    task.logged_minutes += data.minutes

    await session.flush()
    return _to_time_entry_response(entry)


async def remove_time_entry(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, entry_id: uuid.UUID) -> None:
    """Take back time you logged; the task's logged total drops with it."""
    entry = (
        await session.execute(select(TimeEntry).where(TimeEntry.id == entry_id, TimeEntry.organization_id == org_id))
    ).scalars().first()
    if entry is None:
        raise TimeEntryNotFoundError(str(entry_id))
    if entry.user_id != user_id:
        raise TimeEntryNotOwnError()
    task = await session.get(Task, entry.task_id)
    if task is not None:
        task.logged_minutes = max(0, task.logged_minutes - entry.minutes)
    await session.delete(entry)
    await session.flush()


async def list_time_entries(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, user_id_filter: Optional[str], date_from: date, date_to: date, limit: int, cursor: Optional[str]
) -> PageResponse[TimeEntryResponse]:
    timesheet_owner_id = _timesheet_owner(actor, user_id_filter)
    query = select(TimeEntry).where(
        TimeEntry.organization_id == org_id,
        TimeEntry.user_id == timesheet_owner_id,
        TimeEntry.work_date >= date_from,
        TimeEntry.work_date <= date_to,
    )
    rows, page = await paginate(session, query, TimeEntry, limit, cursor, order_by=TimeEntry.work_date)
    return PageResponse(data=[_to_time_entry_response(e) for e in rows], page=page)


def _timesheet_owner(actor: Actor, user_id_filter: Optional[str]) -> uuid.UUID:
    """Whose time to list: the caller's own, unless another user is named (needs TIME_ENTRY_READ)."""
    if user_id_filter is None or user_id_filter == "me":
        return actor.user_id
    owner_id = _user_id_filter("user_id", user_id_filter)
    if owner_id != actor.user_id and not actor.has(permissions.TIME_ENTRY_READ):
        raise PermissionDeniedError(permissions.TIME_ENTRY_READ)
    return owner_id


# --- Comments ------------------------------------------------------------


async def list_comments(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, limit: int, cursor: Optional[str]) -> PageResponse[CommentResponse]:
    await _get_task(session, org_id, task_id)
    query = select(TaskComment).where(TaskComment.task_id == task_id, TaskComment.deleted_at.is_(None))
    rows, page = await paginate(session, query, TaskComment, limit, cursor, order_by=TaskComment.created_at)
    data = [
        CommentResponse(
            id=c.id,
            author=user_ref(c.author_id),
            body=c.body,
            mentions=[user_ref(uuid.UUID(user_id)) for user_id in c.mentions or []],
            created_at=c.created_at,
            edited_at=c.edited_at,
        )
        for c in rows
    ]
    return PageResponse(data=data, page=page)


async def add_comment(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, task_id: uuid.UUID, data: CommentCreate) -> CommentResponse:
    task = await _get_task(session, org_id, task_id)
    body = re.sub(r"<[^>]+>", "", data.body)
    comment = TaskComment(
        task_id=task_id,
        author_id=user_id,
        body=body,
        mentions=[str(user_id) for user_id in data.mention_user_ids or []],
        created_at=datetime.now(timezone.utc),
    )
    session.add(comment)
    await session.flush()
    await notify.commented(session, task, user_id, body)
    return CommentResponse(
        id=comment.id,
        author=user_ref(user_id),
        body=comment.body,
        mentions=[user_ref(uid) for uid in (data.mention_user_ids or [])],
        created_at=comment.created_at,
        edited_at=comment.edited_at,
    )


# --- Dependencies ------------------------------------------------------


async def _has_path(session: AsyncSession, from_task_id: uuid.UUID, to_task_id: uuid.UUID) -> bool:
    """True when to_task_id is reachable from from_task_id following
    depends_on edges (used for cycle detection)."""
    visited: set[uuid.UUID] = set()
    frontier = [from_task_id]
    while frontier:
        current = frontier.pop()
        if current == to_task_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        res = await session.execute(select(TaskDependency.depends_on_task_id).where(TaskDependency.task_id == current))
        frontier.extend(res.scalars().all())
    return False


async def add_dependency(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID, data: DependencyCreate) -> TaskResponse:
    task = await _get_task(session, org_id, task_id)
    await _get_task(session, org_id, data.depends_on_task_id)

    if await session.get(TaskDependency, (task_id, data.depends_on_task_id)):
        return await _build_task_response(session, task)
    if await _has_path(session, data.depends_on_task_id, task_id):
        raise DependencyCycleError()

    session.add(TaskDependency(task_id=task_id, depends_on_task_id=data.depends_on_task_id, dependency_type=_to_db_dependency_type(data.dependency_type)))
    await session.flush()
    return await _build_task_response(session, task)


_DB_DEPENDENCY_TYPES = {"finish_to_start": "FS", "start_to_start": "SS", "finish_to_finish": "FF"}


def _to_db_dependency_type(value: Optional[str]) -> str:
    return _DB_DEPENDENCY_TYPES.get(value or "finish_to_start", "FS")


# --- Handovers -------------------------------------------------------------


def _result_status(h: Handover, child_status: Optional[str]) -> Optional[str]:
    """Where a linked handover's result stands for the sender."""
    if h.mode != "link" or h.child_task_id is None:
        return None
    if h.status == "completed":
        return "verified"
    return "awaiting_verification" if child_status == "done" else "in_progress"


def _to_handover_response(h: Handover, child_status: Optional[str] = None) -> HandoverResponse:
    return HandoverResponse(
        id=h.id,
        subject={"type": h.subject_type, "id": h.subject_id},
        from_unit=unit_ref(h.from_unit_id),
        to_unit=unit_ref(h.to_unit_id),
        status=h.status,
        requested_by=user_ref(h.requested_by),
        reason=h.reason,
        notes=h.notes,
        responded_by=user_ref(h.responded_by) if h.responded_by else None,
        responded_at=h.responded_at,
        rejection_reason=h.rejection_reason,
        created_at=h.created_at,
        mode=h.mode or "move",
        due_at=h.due_at,
        child_task_id=h.child_task_id,
        result_status=_result_status(h, child_status),
        verified_by=user_ref(h.verified_by),
        verified_at=h.verified_at,
        result_note=h.result_note,
    )


async def _child_statuses(session: AsyncSession, handovers: list[Handover]) -> dict[uuid.UUID, str]:
    """The status of each linked handover's child task (no query when none is linked)."""
    child_ids = {h.child_task_id for h in handovers if h.child_task_id}
    if not child_ids:
        return {}
    return dict((await session.execute(select(Task.id, Task.status).where(Task.id.in_(child_ids)))).all())


async def _handover_response(session: AsyncSession, h: Handover) -> HandoverResponse:
    statuses = await _child_statuses(session, [h])
    return _to_handover_response(h, statuses.get(h.child_task_id) if h.child_task_id else None)


async def list_handovers(
    session: AsyncSession,
    org_id: uuid.UUID,
    to_unit_id: Optional[uuid.UUID],
    from_unit_id: Optional[uuid.UUID],
    statuses: Optional[list[str]],
    subject_type: Optional[str],
    subject_id: Optional[uuid.UUID],
    limit: int,
    cursor: Optional[str],
    page: Optional[int] = None,
) -> PageResponse[HandoverResponse]:
    query = select(Handover).where(Handover.organization_id == org_id)
    if to_unit_id is not None:
        query = query.where(Handover.to_unit_id == to_unit_id)
    if from_unit_id is not None:
        query = query.where(Handover.from_unit_id == from_unit_id)
    if statuses:
        query = query.where(Handover.status.in_(statuses))
    if subject_type is not None:
        query = query.where(Handover.subject_type == subject_type)
    if subject_id is not None:
        query = query.where(Handover.subject_id == subject_id)
    rows, meta = await paginate(
        session, query, Handover, limit, cursor, order_by=Handover.created_at, descending=True, page=page
    )
    statuses = await _child_statuses(session, list(rows))
    return PageResponse(data=[_to_handover_response(h, statuses.get(h.child_task_id)) for h in rows], page=meta)


async def request_handover(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, data: HandoverCreate) -> HandoverResponse:
    if data.from_unit_id == data.to_unit_id:
        raise SameUnitError()

    handed_over = await _handover_subject(session, org_id, data.subject.type, data.subject.id)
    if handed_over.owning_unit_id is not None and handed_over.owning_unit_id != data.from_unit_id:
        raise ValidationFailedError("from_unit_id", "The work isn't owned by this unit")
    if data.mode == "link" and not isinstance(handed_over, Task):
        raise ValidationFailedError("mode", "Only a task is handed over linked: a project moves")

    # One open handover per piece of work: one waiting for an answer, or a linked one whose
    # result the sender hasn't verified yet (a retried request finds it and is refused).
    open_res = await session.execute(
        select(Handover).where(
            Handover.organization_id == org_id,
            Handover.subject_type == data.subject.type,
            Handover.subject_id == data.subject.id,
            or_(Handover.status == "requested", and_(Handover.mode == "link", Handover.status == "accepted")),
        )
    )
    if open_res.scalars().first():
        raise HandoverAlreadyOpenError()

    handover = Handover(
        organization_id=org_id,
        subject_type=data.subject.type,
        subject_id=data.subject.id,
        from_unit_id=data.from_unit_id,
        to_unit_id=data.to_unit_id,
        requested_by=user_id,
        reason=data.reason,
        notes=data.notes,
        status="requested",
        created_at=datetime.now(timezone.utc),
        mode=data.mode,
        due_at=data.due_at,
    )
    session.add(handover)
    if await team_alerts(session, org_id):
        label = f"{handed_over.code} {handed_over.title if isinstance(handed_over, Task) else handed_over.name}"
        notify.handover_for_team(
            session, org_id, data.to_unit_id, {"type": data.subject.type, "id": str(data.subject.id)}, label, data.reason, user_id
        )
    await session.flush()
    return await _handover_response(session, handover)


async def get_handover(session: AsyncSession, org_id: uuid.UUID, handover_id: uuid.UUID) -> HandoverResponse:
    return await _handover_response(session, await _get_handover(session, org_id, handover_id))


async def _get_handover(session: AsyncSession, org_id: uuid.UUID, handover_id: uuid.UUID) -> Handover:
    res = await session.execute(select(Handover).where(Handover.id == handover_id, Handover.organization_id == org_id))
    handover = res.scalars().first()
    if not handover:
        raise HandoverNotFoundError(str(handover_id))
    return handover


async def _handover_subject(
    session: AsyncSession, org_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID
) -> Task | WorkUnit:
    """The task or project being handed over, checked to be the organization's and still open."""
    if subject_type == TASK_SUBJECT:
        task = await _get_task(session, org_id, subject_id)
        if task.status in _TERMINAL_TASK_STATUSES:
            raise InvalidStateTransitionError(task.status, "handed_over")
        return task
    if subject_type == WORK_UNIT_SUBJECT:
        return await subject_work_unit(session, org_id, subject_type, subject_id)
    raise ValidationFailedError(
        "subject.type", f"Only tasks ({TASK_SUBJECT}) and projects ({WORK_UNIT_SUBJECT}) can be handed over"
    )


async def _move_to_receiving_unit(
    session: AsyncSession,
    org_id: uuid.UUID,
    handover: Handover,
    user_id: uuid.UUID,
    assignee_user_id: Optional[uuid.UUID],
    people: Optional[PeopleDirectory] = None,
) -> Optional[Task]:
    """
    An accepted handover makes the receiving unit the owner of the work. When the accepting side
    names who takes a task on, it goes to them (a task not yet assigned becomes assigned).
    Otherwise the task comes off its assignee, started or not, and the receiving unit assigns
    one of its own people: work being done goes back to the unit's queue, work waiting for
    review stays with its reviewer. Whoever worked on it stays in the task's history (their
    ended assignment and its status changes). Returns the task, when the work is one.
    """
    handed_over = await _handover_subject(session, org_id, handover.subject_type, handover.subject_id)
    if assignee_user_id is not None and not isinstance(handed_over, Task):
        raise ValidationFailedError("assignee_user_id", "Only a handed-over task takes an assignee")
    now = datetime.now(timezone.utc)
    handed_over.owning_unit_id = handover.to_unit_id
    if isinstance(handed_over, Task):
        handed_over.personal = False  # now another team's work
    if hasattr(handed_over, "scope_path"):
        handed_over.scope_path = await resolve_scope_path(people, org_id, handover.to_unit_id)
    handed_over.version += 1
    handed_over.updated_at = now
    if not isinstance(handed_over, Task):
        # A project without a plan yet waits for the receiving team head to install one (T6).
        if handed_over.template_installed_at is None:
            handed_over.setup_requested_at = now
        return None
    task = handed_over
    if assignee_user_id is not None:
        newly_assigned = task.assignee_user_id != assignee_user_id
        if newly_assigned:
            await _end_assignments(session, task.id, "assignee", _HANDED_OVER)
            session.add(TaskAssignment(task_id=task.id, unit_id=task.owning_unit_id, user_id=assignee_user_id, assigned_by=user_id))
        task.assignee_user_id = assignee_user_id
        if newly_assigned:
            notify.assigned(session, task, user_id)
        if task.status in ("draft", "open"):
            await _record_status_history(session, task, task.status, "assigned", user_id, _HANDED_OVER)
            task.status = "assigned"
        return task
    await _end_assignments(session, task.id, "assignee", _HANDED_OVER)
    task.assignee_user_id = None
    if task.status not in _WAITING_FOR_REVIEW | {"open"}:
        await _record_status_history(session, task, task.status, "open", user_id, _HANDED_OVER)
        task.status = "open"
    return task


HANDOVER_ETAG = "1"  # Handover has no version column; see the workflow-version note for the same pattern.


async def accept_handover(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    handover_id: uuid.UUID,
    data: HandoverAccept,
    if_match: Optional[str],
    people: PeopleDirectory,
    *,
    category_ctx: Optional[PrefetchedCategoryContext] = None,
) -> HandoverResponse:
    ctx = category_ctx if category_ctx is not None else await prefetch_category_context(people, org_id)
    handover = await _get_handover(session, org_id, handover_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if handover.status != "requested":
        raise InvalidStateTransitionError(handover.status, "accepted")
    if data.assignee_user_id is not None:
        # Whoever takes the work on belongs to the team receiving it.
        await ensure_assignable(session, people, org_id, handover.to_unit_id, data.assignee_user_id)

    handover.status = "accepted"
    handover.responded_by = user_id
    handover.responded_at = datetime.now(timezone.utc)
    if handover.mode == "link":
        await _link_child_task(session, people, org_id, handover, user_id, data.assignee_user_id)
    else:
        task = await _move_to_receiving_unit(
            session, org_id, handover, user_id, data.assignee_user_id, people=people
        )
        if task is not None:
            # Back in a queue (not waiting for review): the receiving team's policy may give it out.
            await _give_out_by_team_policy(session, people, org_id, task)
        elif handover.subject_type == WORK_UNIT_SUBJECT and ctx is not None:
            handed_project = await session.get(WorkUnit, handover.subject_id)
            if handed_project is not None:
                unit_type = await session.get(WorkUnitType, handed_project.work_unit_type_id)
                await sync_project_category_tasks(
                    session,
                    org_id,
                    handed_project,
                    unit_type.code if unit_type else None,
                    ctx,
                    actor_user_id=user_id,
                    create_missing=True,
                )
    if data.note:
        handover.notes = f"{handover.notes}\n{data.note}" if handover.notes else data.note

    await session.flush()
    return await _handover_response(session, handover)


async def _link_child_task(
    session: AsyncSession,
    people: PeopleDirectory,
    org_id: uuid.UUID,
    handover: Handover,
    user_id: uuid.UUID,
    assignee_user_id: Optional[uuid.UUID],
) -> None:
    """
    A linked handover accepted: the receiving team's own task under the sender's (parent_task_id),
    from the sending team (origin), given by the sender, due when the handover said. The sender's
    task waits for it (blocked by it) until they verify the result.
    """
    original = await _get_task(session, org_id, handover.subject_id)
    task_type = await session.get(TaskType, original.task_type_id)
    profile = await load_profile(session, original.task_type_id)
    child = await _insert_task(
        session, org_id, handover.requested_by,
        task_type=task_type, profile=profile,
        subject_type=original.subject_type, subject_id=original.subject_id, work_unit_id=original.work_unit_id,
        title=original.title, description=original.description,
        owning_unit_id=handover.to_unit_id, assignee_user_id=assignee_user_id, reviewer_user_id=None,
        priority=original.priority, start_at=None, due_at=handover.due_at, estimate_minutes=original.estimate_minutes,
        parent_task_id=original.id, attributes={"labels": list((original.attributes or {}).get("labels", []))},
        source="handover", created_at=datetime.now(timezone.utc), checklist=[],
        origin_unit_id=handover.from_unit_id,
        people=people,
    )
    handover.child_task_id = child.id
    if child.assignee_user_id is not None:
        notify.assigned(session, child, user_id)
    await _give_out_by_team_policy(session, people, org_id, child)
    await _start_type_workflow(session, people, child, user_id)

    if original.status not in _TERMINAL_TASK_STATUSES and original.status != "blocked":
        from_status = original.status
        attrs = dict(original.attributes or {})
        attrs["blocked_reason"] = f"Waiting on another team (handover {child.code})"
        attrs["blocked_by_task_id"] = str(child.id)
        original.attributes = attrs
        original.status = "blocked"
        await _record_status_history(session, original, from_status, "blocked", user_id, attrs["blocked_reason"])
        original.updated_at = datetime.now(timezone.utc)
        original.version += 1


async def verify_handover(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, handover_id: uuid.UUID, data: HandoverVerify, if_match: Optional[str]
) -> HandoverResponse:
    """The sender accepts the receiving team's finished result: the handover is complete and their own task goes on."""
    handover, child = await _linked_result(session, org_id, user_id, handover_id, if_match)
    if child.status != "done":
        raise InvalidStateTransitionError(child.status, "verified", "The receiving team hasn't finished it yet")
    now = datetime.now(timezone.utc)
    handover.status = "completed"
    handover.verified_by = user_id
    handover.verified_at = now
    handover.result_note = data.note
    original = await _get_task(session, org_id, handover.subject_id)
    if original.status == "blocked" and (original.attributes or {}).get("blocked_by_task_id") == str(child.id):
        attrs = dict(original.attributes or {})
        attrs.pop("blocked_reason", None)
        attrs.pop("blocked_by_task_id", None)
        original.attributes = attrs
        governed = await governing_stage(session, original.id)
        category = governed[1].status_category if governed else None
        original.status = status_in_stage(category, original.assignee_user_id) if category else (
            "in_progress" if original.assignee_user_id else "open"
        )
        await _record_status_history(session, original, "blocked", original.status, user_id, "Handover result verified")
        original.updated_at = now
        original.version += 1
    await session.flush()
    return await _handover_response(session, handover)


async def reject_handover_result(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    handover_id: uuid.UUID,
    data: HandoverResultReject,
    if_match: Optional[str],
) -> HandoverResponse:
    """The sender sends the result back: the receiving team's task reopens for rework, with the note."""
    handover, child = await _linked_result(session, org_id, user_id, handover_id, if_match)
    if child.status != "done":
        raise InvalidStateTransitionError(child.status, "rework", "The receiving team hasn't finished it yet")
    if await governing_stage(session, child.id) is not None or await _followed_a_workflow(session, child.id):
        raise InvalidStateTransitionError(
            "done", "rework", "Their task followed a workflow to its end: ask them again with a new handover"
        )
    now = datetime.now(timezone.utc)
    child.status = "rework"
    child.completed_at = None
    child.completed_by_assignee_id = None
    child.progress_pct = 0
    child.review_round += 1
    await _record_status_history(session, child, "done", "rework", user_id, data.note)
    notify.sent_back(session, child, user_id, data.note)
    child.updated_at = now
    child.version += 1
    handover.result_note = data.note
    await session.flush()
    return await _handover_response(session, handover)


async def _followed_a_workflow(session: AsyncSession, task_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(WorkflowInstance.id).where(
            WorkflowInstance.subject_type == TASK_SUBJECT, WorkflowInstance.subject_id == task_id,
            WorkflowInstance.governs_status.is_(True),
        ).limit(1)
    )
    return found is not None


async def _linked_result(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, handover_id: uuid.UUID, if_match: Optional[str]
) -> tuple[Handover, Task]:
    """A linked, accepted handover whose result the caller, its sender, may now decide on."""
    handover = await _get_handover(session, org_id, handover_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if handover.mode != "link" or handover.child_task_id is None:
        raise InvalidStateTransitionError(handover.status, "verified", "Only a linked handover has a result to verify")
    if handover.status != "accepted":
        raise InvalidStateTransitionError(handover.status, "verified")
    if handover.requested_by != user_id:
        raise NotHandoverSenderError()
    child = await _get_task(session, org_id, handover.child_task_id)
    return handover, child


async def reject_handover(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, handover_id: uuid.UUID, data: HandoverReject, if_match: Optional[str]) -> HandoverResponse:
    handover = await _get_handover(session, org_id, handover_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if handover.status != "requested":
        raise InvalidStateTransitionError(handover.status, "rejected")

    handover.status = "rejected"
    handover.responded_by = user_id
    handover.responded_at = datetime.now(timezone.utc)
    handover.rejection_reason = data.reason

    await session.flush()
    return await _handover_response(session, handover)


async def cancel_handover(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, handover_id: uuid.UUID, data: HandoverCancel, if_match: Optional[str]
) -> HandoverResponse:
    """The sending side withdraws a handover nobody has answered yet; the work stays where it is."""
    handover = await _get_handover(session, org_id, handover_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if handover.status != "requested":
        raise InvalidStateTransitionError(handover.status, "cancelled")

    handover.status = "cancelled"
    handover.responded_by = user_id
    handover.responded_at = datetime.now(timezone.utc)
    withdrawn = f"Withdrawn: {data.reason}"
    handover.notes = f"{handover.notes}\n{withdrawn}" if handover.notes else withdrawn
    await session.flush()
    return await _handover_response(session, handover)


# --- Recurring task rules ------------------------------------------------


def _to_recurring_rule_response(rule: RecurringTaskRule, template_code: Optional[str]) -> RecurringRuleResponse:
    raw_rdates = rule.rdates or []
    parsed_rdates = [as_utc(datetime.fromisoformat(d)) if isinstance(d, str) else as_utc(d) for d in raw_rdates]
    bp = RecurringBlueprint(**rule.blueprint) if rule.blueprint else None
    return RecurringRuleResponse(
        id=rule.id,
        template_code=template_code,
        blueprint=bp,
        subject={"type": rule.subject_type, "id": rule.subject_id} if rule.subject_type and rule.subject_id else None,
        owning_unit=unit_ref(rule.owning_unit_id),
        rrule=rule.rrule,
        rdates=parsed_rdates,
        timezone=rule.timezone,
        next_run_at=rule.next_run_at,
        ends_at=rule.ends_at,
        status=rule.status,
        last_run_at=rule.last_run_at,
        assignee=user_ref(rule.assignee_user_id),
        reviewer=user_ref(rule.reviewer_user_id),
        assignee_rule=rule.assignee_rule,
        on_non_working_day=rule.on_non_working_day or "move_next",
        mode=rule.mode or "schedule",
        due_in_days=rule.due_in_days,
        labels=list(rule.labels or []),
        summary=describe_rrule(
            rule.rrule,
            parsed_rdates,
            rule.timezone or "UTC",
            ends_at=rule.ends_at,
            policy=rule.on_non_working_day or "move_next",
            mode=rule.mode or "schedule",
        ),
        created_by=user_ref(rule.created_by),
        source=(
            RuleSource(type=rule.source_type, id=rule.source_id, label=rule.source_label)
            if rule.source_type and rule.source_id
            else None
        ),
        version=rule.version or 1,
    )


async def list_recurring_rules(
    session: AsyncSession,
    org_id: uuid.UUID,
    subject_id: Optional[uuid.UUID],
    limit: int,
    cursor: Optional[str],
    *,
    mine: bool = False,
    caller_user_id: Optional[uuid.UUID] = None,
    caller_unit_ids: Optional[frozenset[uuid.UUID]] = None,
) -> PageResponse[RecurringRuleResponse]:
    query = select(RecurringTaskRule).where(RecurringTaskRule.organization_id == org_id)
    if subject_id is not None:
        query = query.where(RecurringTaskRule.subject_id == subject_id)
    if mine and caller_user_id is not None:
        clauses = [
            RecurringTaskRule.created_by == caller_user_id,
            RecurringTaskRule.assignee_user_id == caller_user_id,
        ]
        if caller_unit_ids:
            clauses.append(RecurringTaskRule.owning_unit_id.in_(caller_unit_ids))
        query = query.where(or_(*clauses))
    rows, page = await paginate(session, query, RecurringTaskRule, limit, cursor, order_by=RecurringTaskRule.next_run_at)
    template_codes: dict[uuid.UUID, str] = {}
    tpl_ids = {r.template_id for r in rows if r.template_id is not None}
    if tpl_ids:
        template_codes = dict(
            (await session.execute(select(TaskTemplate.id, TaskTemplate.code).where(TaskTemplate.id.in_(tpl_ids)))).all()
        )
    return PageResponse(
        data=[
            _to_recurring_rule_response(r, template_codes.get(r.template_id) if r.template_id else None)
            for r in rows
        ],
        page=page,
    )


async def _check_rule_people(
    session: AsyncSession,
    people: PeopleDirectory,
    org_id: uuid.UUID,
    unit_id: Optional[uuid.UUID],
    assignee_id: Optional[uuid.UUID],
    reviewer_id: Optional[uuid.UUID],
) -> None:
    """A rule's assignee may be given the team's work; its reviewer is someone else, active in the company."""
    if assignee_id is not None:
        await ensure_assignable(session, people, org_id, unit_id, assignee_id)
    if reviewer_id is None:
        return
    if reviewer_id == assignee_id or not await people.people(org_id, user_id=reviewer_id):
        raise ReviewerNotAllowedError()


def _serialize_rdates(rdates: Optional[list[datetime]]) -> list[str]:
    if not rdates:
        return []
    unique = sorted({as_utc(dt).replace(microsecond=0) for dt in rdates})
    return [dt.isoformat() for dt in unique]


def _parse_rule_rdates(rule: RecurringTaskRule) -> list[datetime]:
    return [as_utc(datetime.fromisoformat(d)) if isinstance(d, str) else as_utc(d) for d in (rule.rdates or [])]


def _raw_count_limit(rrule_text: Optional[str]) -> Optional[int]:
    if not rrule_text:
        return None
    m = re.search(r"(?:^|;)COUNT=(\d+)(?=;|$)", rrule_text, re.IGNORECASE)
    return int(m.group(1)) if m else None


def adjusted_rule_occurrences(
    rrule_text: Optional[str],
    rdates: list[datetime],
    series_start: datetime,
    timezone_name: str,
    policy: str = "move_next",
    cal: Optional[WorkCalendar] = None,
    *,
    after_raw: Optional[datetime] = None,
    up_to_raw: Optional[datetime] = None,
    ends_at: Optional[datetime] = None,
    max_items: int = 200,
    count_from: Optional[datetime] = None,
) -> list[AdjustedOccurrence]:
    """
    Build combined RRULE + RDATE occurrences adjusted for working calendar (`move_next` / `move_previous` / `keep`),
    deduplicating shifted timestamps that collapse onto the same moment.

    `after_raw` reaches back far enough for a date moved forward off a run of holidays; `count_from` is the
    moment the caller needs dates from. Only dates from there on count towards `max_items`, so a rule repeating
    hourly (or several times a day) still returns its next dates however far `after_raw` reaches back.
    """
    start_utc = as_utc(series_start).replace(microsecond=0)
    try:
        ZoneInfo(timezone_name or "UTC")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown time zone {timezone_name!r}") from exc

    raw_set: set[datetime] = set()
    scan_limit = max_items + 60
    count_utc = as_utc(count_from) if count_from is not None else None
    # Dates before `count_from` are read but not counted; this bounds them (45 days of an hourly rule is 1,080).
    uncounted_limit = 5000
    ends_utc = as_utc(ends_at) if ends_at is not None else None
    raw_cap = as_utc(up_to_raw) if up_to_raw is not None else (
        ends_utc + timedelta(days=61) if ends_utc is not None else None
    )

    if rrule_text:
        occ = series(rrule_text, start_utc, timezone_name)
        cursor = occ.first_from(after_raw) if after_raw is not None else occ.first_from(start_utc)
        steps = 0
        uncounted = 0
        while cursor is not None and steps < scan_limit and uncounted < uncounted_limit:
            utc_cur = as_utc(cursor)
            if raw_cap is not None and utc_cur > raw_cap:
                break
            raw_set.add(utc_cur)
            if count_utc is not None and utc_cur < count_utc:
                uncounted += 1
            else:
                steps += 1
            cursor = occ.next_after(utc_cur)

    for dt in rdates:
        utc_dt = as_utc(dt).replace(microsecond=0)
        if after_raw is not None and utc_dt < as_utc(after_raw):
            continue
        if utc_dt < start_utc:
            continue
        if raw_cap is not None and utc_dt > raw_cap:
            continue
        raw_set.add(utc_dt)

    adjusted: list[AdjustedOccurrence] = []
    counted = 0
    seen_scheduled: set[datetime] = set()
    for raw in sorted(raw_set):
        adj = adjust_occurrence(raw, timezone_name, policy or "move_next", cal)
        if ends_utc is not None and adj.scheduled_at > ends_utc:
            continue
        if adj.scheduled_at in seen_scheduled:
            continue
        seen_scheduled.add(adj.scheduled_at)
        adjusted.append(adj)
        if count_utc is None or adj.scheduled_at >= count_utc:
            counted += 1
        if counted >= max_items:
            break
    return adjusted


def _next_occurrence_for_rule(
    rrule_text: Optional[str],
    rdates: list[datetime],
    start: datetime,
    timezone_name: str,
    reference: datetime,
    *,
    strictly_after: bool = False,
    policy: str = "move_next",
    cal: Optional[WorkCalendar] = None,
    ends_at: Optional[datetime] = None,
) -> Optional[datetime]:
    ref = as_utc(reference)
    scan_from = max(as_utc(start).replace(microsecond=0), ref - timedelta(days=45))
    try:
        items = adjusted_rule_occurrences(
            rrule_text,
            rdates,
            start,
            timezone_name,
            policy,
            cal,
            after_raw=scan_from,
            ends_at=ends_at,
            max_items=50,
            count_from=ref,
        )
    except ValueError as exc:
        raise RRuleInvalidError() from exc
    for adj in items:
        if (adj.scheduled_at > ref) if strictly_after else (adj.scheduled_at >= ref):
            return adj.scheduled_at
    return None


async def _calendar_for_rule(org_id: uuid.UUID, owning_unit_id: Optional[uuid.UUID]) -> Optional[WorkCalendar]:
    cals = await working_calendars.of(org_id)
    return cals.for_unit(owning_unit_id) if cals else None


async def create_recurring_rule(
    session: AsyncSession,
    people: PeopleDirectory,
    org_id: uuid.UUID,
    data: RecurringRuleCreate,
    created_by: Optional[uuid.UUID] = None,
    actor: Optional[Actor] = None,
) -> RecurringRuleResponse:
    has_template = bool(data.template_code)
    has_blueprint = data.blueprint is not None
    if has_template == has_blueprint:
        raise ValidationFailedError("template_code", "Give either a checklist template or a task blueprint, not both.")
    sent = data.model_fields_set
    target_unit = data.owning_unit_id if has_template else (data.owning_unit_id if "owning_unit_id" in sent else data.blueprint.owning_unit_id)
    if actor is not None and not actor.has(permissions.TASK_WRITE):
        assignee_req = data.assignee_user_id if "assignee_user_id" in sent else (data.blueprint.assignee_user_id if data.blueprint else None)
        if (
            has_template
            or target_unit is not None
            or data.subject is not None
            or data.assignee_rule is not None
            or (assignee_req is not None and assignee_req != actor.user_id)
        ):
            raise PermissionDeniedError(permissions.TASK_WRITE)
    if not data.rrule and not data.rdates:
        raise RRuleInvalidError()
    try:
        validate_short_months(data.rrule, skip_short_months=data.skip_short_months)
    except ShortMonthRuleError as exc:
        raise ValidationFailedError("rrule", str(exc)) from exc

    tz_name = data.timezone or "UTC"
    rdates_dt = [as_utc(dt) for dt in (data.rdates or [])]
    cal = await _calendar_for_rule(org_id, target_unit)

    try:
        initial_items = adjusted_rule_occurrences(
            data.rrule,
            rdates_dt,
            data.starts_at,
            tz_name,
            data.on_non_working_day,
            cal,
            ends_at=data.ends_at,
            max_items=10,
        )
    except ValueError as exc:
        raise RRuleInvalidError() from exc
    first = initial_items[0].scheduled_at if initial_items else None
    if first is None or (data.ends_at is not None and first > as_utc(data.ends_at)):
        raise RRuleInvalidError()
    template: Optional[TaskTemplate] = None
    blueprint_dict: Optional[dict] = None

    if has_template:
        assert data.template_code is not None
        if data.subject is None:
            raise ValidationFailedError("subject", "Template rules require a subject.")
        if data.owning_unit_id is None:
            raise ValidationFailedError("owning_unit_id", "Template rules require a team.")
        template = (
            await session.execute(
                select(TaskTemplate).where(TaskTemplate.organization_id == org_id, TaskTemplate.code == data.template_code)
            )
        ).scalars().first()
        if not template:
            raise TaskTemplateNotFoundError(data.template_code)
        owning_unit_id = data.owning_unit_id
        subject = data.subject
        assignee_id = data.assignee_user_id
        reviewer_id = data.reviewer_user_id
        labels = list(data.labels or [])
    else:
        assert data.blueprint is not None
        bp = data.blueprint
        _, profile = await task_type_by_code(session, org_id, bp.task_type_code)
        if profile.archived:
            raise TaskTypeArchivedError(bp.task_type_code)
        owning_unit_id = data.owning_unit_id if "owning_unit_id" in sent else bp.owning_unit_id
        subject = data.subject if ("subject" in sent and data.subject is not None) else bp.subject
        assignee_id = data.assignee_user_id if "assignee_user_id" in sent else bp.assignee_user_id
        if owning_unit_id is None and assignee_id is None and data.assignee_rule is None and created_by is not None:
            assignee_id = created_by
        reviewer_id = data.reviewer_user_id if "reviewer_user_id" in sent else bp.reviewer_user_id
        labels = list(data.labels if "labels" in sent else bp.labels)
        bp_synced = bp.model_copy(
            update={
                "owning_unit_id": owning_unit_id,
                "subject": subject,
                "assignee_user_id": assignee_id,
                "reviewer_user_id": reviewer_id,
                "labels": labels,
            }
        )
        blueprint_dict = bp_synced.model_dump(mode="json")

    await _check_rule_people(session, people, org_id, owning_unit_id, assignee_id, reviewer_id)

    rule = RecurringTaskRule(
        template_id=template.id if template else None,
        organization_id=org_id,
        subject_type=subject.type if subject else None,
        subject_id=subject.id if subject else None,
        owning_unit_id=owning_unit_id,
        rrule=data.rrule,
        rdates=_serialize_rdates(rdates_dt) if rdates_dt else None,
        timezone=tz_name,
        series_start=data.starts_at,
        next_run_at=first,
        ends_at=data.ends_at,
        status="active",
        assignee_user_id=assignee_id,
        reviewer_user_id=reviewer_id,
        due_in_days=data.due_in_days,
        labels=labels,
        blueprint=blueprint_dict,
        assignee_rule=data.assignee_rule,
        on_non_working_day=data.on_non_working_day,
        mode=data.mode,
        created_by=created_by,
        version=1,
    )
    session.add(rule)
    await session.flush()
    return _to_recurring_rule_response(rule, template.code if template else None)


async def update_recurring_rule(
    session: AsyncSession,
    people: PeopleDirectory,
    org_id: uuid.UUID,
    rule_id: uuid.UUID,
    data: RecurringRuleUpdate,
    if_match: Optional[str],
    actor: Optional[Actor] = None,
) -> RecurringRuleResponse:
    """
    Pause, resume, end or change a rule. The write is conditional on the version, status and
    next run that were read, so it never crosses the worker making a task at the same moment
    (the worker's own move is conditional the same way, services/recurring.py): one of them
    wins, the other finds nothing to do (worker) or a version conflict (here, read again).
    """
    rule = (
        await session.execute(
            select(RecurringTaskRule).where(RecurringTaskRule.id == rule_id, RecurringTaskRule.organization_id == org_id)
        )
    ).scalars().first()
    if rule is None:
        raise RecurringRuleNotFoundError(str(rule_id))
    sent = data.model_fields_set
    if actor is not None and not actor.has(permissions.TASK_WRITE):
        if (
            rule.template_id is not None
            or rule.owning_unit_id is not None
            or rule.created_by != actor.user_id
            or ("owning_unit_id" in sent and data.owning_unit_id is not None)
            or ("template_code" in sent and data.template_code is not None)
            or ("subject" in sent and data.subject is not None)
            or ("assignee_rule" in sent and data.assignee_rule is not None)
            or ("assignee_user_id" in sent and data.assignee_user_id not in (None, actor.user_id))
        ):
            raise PermissionDeniedError(permissions.TASK_WRITE)
    _check_if_match(if_match, rule.version or 1)
    if rule.status == "ended":
        raise InvalidStateTransitionError("ended", data.status or "changed", "An ended rule stays ended: make a new one")

    if ("template_code" in sent and data.template_code is not None) and ("blueprint" in sent and data.blueprint is not None):
        raise ValidationFailedError("template_code", "Give either a checklist template or a task blueprint, not both.")

    values: dict = {
        field: getattr(data, field)
        for field in (
            "owning_unit_id",
            "assignee_user_id",
            "reviewer_user_id",
            "due_in_days",
            "ends_at",
            "assignee_rule",
            "on_non_working_day",
            "mode",
        )
        if field in sent
    }
    if "labels" in sent:
        values["labels"] = data.labels or []

    switching_to_template = "template_code" in sent and data.template_code is not None
    switching_to_blueprint = "blueprint" in sent and data.blueprint is not None
    if switching_to_template:
        tpl = (
            await session.execute(
                select(TaskTemplate).where(TaskTemplate.organization_id == org_id, TaskTemplate.code == data.template_code)
            )
        ).scalars().first()
        if not tpl:
            raise TaskTemplateNotFoundError(data.template_code)
        values["template_id"] = tpl.id
        values["blueprint"] = None
        is_template_rule = True
    elif switching_to_blueprint:
        assert data.blueprint is not None
        bp = data.blueprint
        _, profile = await task_type_by_code(session, org_id, bp.task_type_code)
        if profile.archived:
            raise TaskTypeArchivedError(bp.task_type_code)
        values["template_id"] = None
        is_template_rule = False
    else:
        is_template_rule = rule.template_id is not None

    if "owning_unit_id" in sent and data.owning_unit_id is None and is_template_rule:
        raise ValidationFailedError("owning_unit_id", "A rule's tasks need a team")
    if "subject" in sent:
        if data.subject is None and is_template_rule:
            raise ValidationFailedError("subject", "Template rules require a subject.")
        values["subject_type"] = data.subject.type if data.subject else None
        values["subject_id"] = data.subject.id if data.subject else None

    unit_id = values.get("owning_unit_id", rule.owning_unit_id)
    assignee_id = values.get("assignee_user_id", rule.assignee_user_id)
    reviewer_id = values.get("reviewer_user_id", rule.reviewer_user_id)
    if sent & {"owning_unit_id", "assignee_user_id", "reviewer_user_id"}:
        await _check_rule_people(session, people, org_id, unit_id, assignee_id, reviewer_id)

    if switching_to_blueprint and data.blueprint is not None:
        bp_synced = data.blueprint.model_copy(
            update={
                "owning_unit_id": unit_id,
                "assignee_user_id": assignee_id,
                "reviewer_user_id": reviewer_id,
                "labels": values.get("labels", list(rule.labels or [])),
            }
        )
        values["blueprint"] = bp_synced.model_dump(mode="json")

    if "rrule" in sent and data.rrule is not None:
        try:
            validate_short_months(data.rrule, skip_short_months=data.skip_short_months)
        except ShortMonthRuleError as exc:
            raise ValidationFailedError("rrule", str(exc)) from exc

    if "rdates" in sent:
        values["rdates"] = _serialize_rdates(data.rdates) if data.rdates else None

    status_to = data.status if "status" in sent and data.status else rule.status
    values["status"] = status_to
    if status_to != "ended":
        cal = await _calendar_for_rule(org_id, unit_id)
        values.update(
            _rescheduled(
                rule,
                data,
                sent,
                status_to,
                values.get("ends_at", rule.ends_at),
                policy=values.get("on_non_working_day", rule.on_non_working_day or "move_next"),
                cal=cal,
            )
        )

    values["version"] = (rule.version or 1) + 1
    moved = await session.execute(
        update(RecurringTaskRule)
        .where(
            RecurringTaskRule.id == rule.id,
            RecurringTaskRule.version == rule.version,
            RecurringTaskRule.status == rule.status,
            RecurringTaskRule.next_run_at == rule.next_run_at,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if moved.rowcount != 1:
        raise VersionConflictError(rule.version or 1)
    await session.refresh(rule)
    tpl_code: Optional[str] = None
    if rule.template_id is not None:
        tpl_code = (await session.execute(select(TaskTemplate.code).where(TaskTemplate.id == rule.template_id))).scalar_one_or_none()
    return _to_recurring_rule_response(rule, tpl_code)


async def get_recurring_rule(
    session: AsyncSession,
    org_id: uuid.UUID,
    rule_id: uuid.UUID,
    *,
    actor: Optional[Actor] = None,
) -> RecurringRuleResponse:
    """Return one recurring task rule scoped to `org_id`."""
    rule = (
        await session.execute(
            select(RecurringTaskRule).where(
                RecurringTaskRule.id == rule_id,
                RecurringTaskRule.organization_id == org_id,
            )
        )
    ).scalars().first()
    if rule is None:
        raise RecurringRuleNotFoundError(str(rule_id))
    if (
        actor is not None
        and not actor.is_superuser
        and rule.owning_unit_id is None
        and actor.user_id not in (rule.created_by, rule.assignee_user_id, rule.reviewer_user_id)
    ):
        raise RecurringRuleNotFoundError(str(rule_id))
    tpl_code: Optional[str] = None
    if rule.template_id is not None:
        tpl_code = (await session.execute(select(TaskTemplate.code).where(TaskTemplate.id == rule.template_id))).scalar_one_or_none()
    return _to_recurring_rule_response(rule, tpl_code)


async def preview_recurring_rule(
    org_id: uuid.UUID,
    data: RecurringRulePreviewRequest,
) -> RecurringRulePreviewResponse:
    """Validate and preview the next occurrences of a recurring schedule against the org calendar."""
    if not data.rrule and not data.rdates:
        raise RRuleInvalidError()
    tz_name = data.timezone or "UTC"
    try:
        zone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValidationFailedError("timezone", f"Unknown timezone '{tz_name}'") from exc

    if data.ends_at is not None and as_utc(data.ends_at) < as_utc(data.starts_at):
        raise RRuleInvalidError()

    try:
        validate_short_months(data.rrule, skip_short_months=data.skip_short_months)
    except ShortMonthRuleError as exc:
        raise ValidationFailedError("rrule", str(exc)) from exc

    rdates_dt = [as_utc(dt) for dt in (data.rdates or [])]
    cal = await _calendar_for_rule(org_id, data.owning_unit_id)
    try:
        adjusted = adjusted_rule_occurrences(
            data.rrule,
            rdates_dt,
            data.starts_at,
            tz_name,
            data.on_non_working_day,
            cal,
            ends_at=data.ends_at,
            max_items=data.limit,
        )
    except ValueError as exc:
        raise RRuleInvalidError() from exc

    dates_out = [
        RecurringPreviewOccurrence(
            scheduled_at=occ.scheduled_at,
            original_at=occ.original_at,
            local_date=occ.scheduled_at.astimezone(zone).date(),
            moved_from=occ.moved_from,
            non_working_reason=occ.non_working_reason if occ.non_working_reason in ("holiday", "weekly_off") else None,
            was_kept=occ.was_kept,
        )
        for occ in adjusted
    ]
    summary = describe_rrule(
        data.rrule,
        rdates_dt,
        tz_name,
        ends_at=data.ends_at,
        policy=data.on_non_working_day,
        mode=data.mode,
    )
    return RecurringRulePreviewResponse(summary=summary, dates=dates_out, timezone=tz_name)


def _rescheduled(
    rule: RecurringTaskRule,
    data: RecurringRuleUpdate,
    sent: set[str],
    status_to: str,
    ends_at: Optional[datetime],
    *,
    policy: str = "move_next",
    cal: Optional[WorkCalendar] = None,
) -> dict:
    """
    When the next task comes, for a rule that stays (or becomes) active or paused: a new rule or
    time zone starts the series again from now; changing only `on_non_working_day` re-evaluates from
    the current cursor; resuming skips what was missed while paused.
    RRULE_INVALID when nothing would come before `ends_at`.
    """
    now = datetime.now(timezone.utc)
    pattern_changed = bool(sent & {"rrule", "rdates", "timezone"})
    policy_changed = "on_non_working_day" in sent
    resumed = rule.status == "paused" and status_to == "active"
    if not pattern_changed and not policy_changed and not resumed and "ends_at" not in sent:
        return {}
    rrule_text = data.rrule if "rrule" in sent else rule.rrule
    raw_rdates = data.rdates if "rdates" in sent else _parse_rule_rdates(rule)
    rdates_dt = [as_utc(d) for d in (raw_rdates or [])]
    if not rrule_text and not rdates_dt:
        raise RRuleInvalidError()
    zone = data.timezone if "timezone" in sent and data.timezone else rule.timezone
    start = now if pattern_changed else (rule.series_start or rule.next_run_at)
    if pattern_changed:
        following = _next_occurrence_for_rule(
            rrule_text, rdates_dt, start, zone, now, strictly_after=False, policy=policy, cal=cal, ends_at=ends_at
        )
    elif policy_changed:
        cursor = as_utc(rule.last_run_at) if rule.last_run_at else as_utc(start)
        following = _next_occurrence_for_rule(
            rrule_text, rdates_dt, start, zone, cursor, strictly_after=bool(rule.last_run_at), policy=policy, cal=cal, ends_at=ends_at
        )
    elif resumed:
        following = _next_occurrence_for_rule(
            rrule_text, rdates_dt, start, zone, now, strictly_after=True, policy=policy, cal=cal, ends_at=ends_at
        )
    else:
        following = as_utc(rule.next_run_at)
    if following is None or (ends_at is not None and following > as_utc(ends_at)):
        raise RRuleInvalidError()
    values: dict = {"next_run_at": following}
    if pattern_changed:
        values.update(
            rrule=rrule_text,
            rdates=_serialize_rdates(rdates_dt) if rdates_dt else None,
            timezone=zone,
            series_start=now,
        )
    return values


_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def recurring_title(title_template: str, day: date) -> str:
    """
    A recurring task's title: the template's `{date}` (2026-12-01), `{month}` (12),
    `{month_name}` (December) and `{year}` (2026) filled in; with none of them, the day after it.
    """
    placeholders = {
        "{date}": day.isoformat(),
        "{month_name}": _MONTH_NAMES[day.month - 1],
        "{month}": f"{day.month:02d}",
        "{year}": str(day.year),
    }
    if not any(key in title_template for key in placeholders):
        return f"{title_template} · {day.isoformat()}"
    title = title_template
    for key, value in placeholders.items():
        title = title.replace(key, value)
    return title


async def _still_a_reviewer(
    people: Optional[PeopleDirectory], org_id: uuid.UUID, reviewer_id: Optional[uuid.UUID], assignee_id: Optional[uuid.UUID]
) -> Optional[uuid.UUID]:
    """
    The rule's reviewer for this task, unless they now do the task themselves or have left. If
    identity can't say right now, they stay: the task is made either way.
    """
    if reviewer_id is None or reviewer_id == assignee_id:
        return None
    if people is None:
        return reviewer_id
    try:
        return reviewer_id if await people.people(org_id, user_id=reviewer_id) else None
    except TeamMembersUnavailableError:
        return reviewer_id


async def rule_project_status(session: AsyncSession, rule: RecurringTaskRule) -> Optional[str]:
    """The status of the project a rule is about; workstreams follow their parent unless paused or ended themselves."""
    if rule.subject_type != WORK_UNIT_SUBJECT or rule.subject_id is None:
        return None
    unit = await session.get(WorkUnit, rule.subject_id)
    if unit is None:
        return None
    if unit.parent_work_unit_id is not None:
        parent = await session.get(WorkUnit, unit.parent_work_unit_id)
        if parent is not None:
            if unit.status in PROJECT_ENDS_RULES:
                return unit.status
            if parent.status in PROJECT_ENDS_RULES:
                return parent.status
            if unit.status == "on_hold":
                return "on_hold"
            return parent.status
    return unit.status


async def rule_project_lifecycle(session: AsyncSession, rule: RecurringTaskRule) -> tuple[bool, bool]:
    """Return `(ended, paused)` for a rule's project; drafts/planned pause ongoing (retainer) rules until active."""
    if rule.subject_type != WORK_UNIT_SUBJECT or rule.subject_id is None:
        return False, False
    unit = await session.get(WorkUnit, rule.subject_id)
    if unit is None:
        return False, False
    owner = unit
    effective_status = unit.status
    if unit.parent_work_unit_id is not None:
        parent = await session.get(WorkUnit, unit.parent_work_unit_id)
        if parent is not None:
            owner = parent
            if unit.status in PROJECT_ENDS_RULES or parent.status in PROJECT_ENDS_RULES:
                return True, False
            effective_status = "on_hold" if unit.status == "on_hold" else parent.status
    if effective_status in PROJECT_ENDS_RULES:
        return True, False
    unit_type = await session.get(WorkUnitType, owner.work_unit_type_id)
    pauses = ONGOING_PAUSES_RULES if is_ongoing_type(unit_type) else PROJECT_PAUSES_RULES
    return False, effective_status in pauses


async def end_project_rules(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> None:
    """End every rule about a project that has ended."""
    await session.execute(
        update(RecurringTaskRule)
        .where(
            RecurringTaskRule.organization_id == org_id,
            RecurringTaskRule.subject_type == WORK_UNIT_SUBJECT,
            RecurringTaskRule.subject_id == work_unit_id,
            RecurringTaskRule.status != "ended",
        )
        .values(status="ended", version=RecurringTaskRule.version + 1)
    )


async def _put_at_end_of_column(session: AsyncSession, task: Task, milestone_id: uuid.UUID, column_id: uuid.UUID) -> None:
    """A rule's task goes on its milestone's board, last in the rule's stage column."""
    task.milestone_id = milestone_id
    task.board_column_id = column_id
    in_column = list(
        (
            await session.scalars(
                select(Task).where(Task.board_column_id == column_id, Task.id != task.id).order_by(Task.board_rank, Task.id)
            )
        ).all()
    )
    last = in_column[-1].board_rank if in_column else None
    rank = rank_between(last, None)
    if len(rank) <= MAX_RANK_LENGTH:
        task.board_rank = rank
        return
    # Keys grown long after many cards added at the end: number the column afresh.
    for card, key in zip([*in_column, task], spread_ranks(len(in_column) + 1)):
        card.board_rank = key


async def create_recurring_task(
    session: AsyncSession,
    people: Optional[PeopleDirectory],
    rule: RecurringTaskRule,
    occurrence: datetime,
    local_day: date,
    now: datetime,
    *,
    revenue: Any = None,
    people_hr: Any = None,
) -> Optional[Task]:
    """
    The task a recurring rule makes at one occurrence, from either its template (`template_id`)
    or its blueprint (`blueprint`), for the rule's team (or personally when `owning_unit_id` is None).
    """
    template: Optional[TaskTemplate] = None
    if rule.template_id is not None:
        template = await session.get(TaskTemplate, rule.template_id)
        if template is None:
            return None
        task_type = await session.get(TaskType, template.task_type_id)
        if task_type is None:
            return None
        profile = await load_profile(session, template.task_type_id)
        if profile.archived:
            return None
        raw_title = template.title_template
        description = template.description
        priority = template.default_priority
        estimate_minutes = template.estimate_minutes
        checklist = [(item["text"], item.get("mandatory", True)) for item in template.checklist or []]
        attributes: dict = {"labels": list(rule.labels or [])}
    elif rule.blueprint:
        bp = RecurringBlueprint(**rule.blueprint)
        try:
            task_type, profile = await task_type_by_code(session, rule.organization_id, bp.task_type_code)
        except TaskTypeNotFoundError:
            return None
        if profile.archived:
            return None
        raw_title = bp.title
        description = bp.description
        priority = bp.priority
        estimate_minutes = bp.estimate_minutes
        checklist = [(item.text, True if item.mandatory is None else item.mandatory) for item in bp.checklist]
        attributes = dict(bp.attributes or {})
        attributes["labels"] = list(rule.labels if rule.labels is not None else bp.labels or [])
    else:
        return None

    title = recurring_title(raw_title, local_day)
    bp_rule = (rule.blueprint or {}).get("assignee_rule") if rule.blueprint else None
    effective_rule = rule.assignee_rule or bp_rule
    if effective_rule is not None:
        assignee_id = await resolve_assignee_rule(
            session,
            people,
            rule.organization_id,
            effective_rule,
            owning_unit_id=rule.owning_unit_id,
            creator_id=rule.created_by,
            reference_user_id=rule.assignee_user_id,
            subject_type=rule.subject_type,
            subject_id=rule.subject_id,
            work_unit_id=rule.subject_id if rule.subject_type == WORK_UNIT_SUBJECT else None,
            revenue=revenue,
            people_hr=people_hr,
        )
    else:
        target_assignee = rule.assignee_user_id or (rule.created_by if rule.owning_unit_id is None else None)
        if people is not None:
            assignee_id = await keep_if_assignable(session, people, rule.organization_id, rule.owning_unit_id, target_assignee)
        else:
            assignee_id = target_assignee
    effective_owning_unit_id = rule.owning_unit_id
    if (
        effective_owning_unit_id is None
        and assignee_id is not None
        and (rule.created_by is None or assignee_id != rule.created_by)
    ):
        home_unit = await _home_unit_for(people, rule.organization_id, assignee_id)
        if home_unit is not None:
            effective_owning_unit_id = home_unit
    reviewer_id = await _still_a_reviewer(people, rule.organization_id, rule.reviewer_user_id, assignee_id)
    task = await _insert_task(
        session,
        rule.organization_id,
        None,
        task_type=task_type,
        profile=profile,
        subject_type=rule.subject_type,
        subject_id=rule.subject_id,
        work_unit_id=rule.subject_id if rule.subject_type == WORK_UNIT_SUBJECT else None,
        title=title[:255],
        description=description,
        owning_unit_id=effective_owning_unit_id,
        assignee_user_id=assignee_id,
        assignee_rule=effective_rule,
        reviewer_user_id=reviewer_id,
        priority=priority,
        start_at=occurrence,
        due_at=occurrence + timedelta(days=rule.due_in_days) if rule.due_in_days is not None else None,
        estimate_minutes=estimate_minutes,
        parent_task_id=None,
        attributes=attributes,
        source="recurring",
        created_at=now,
        checklist=checklist,
        people=people,
        recurring_rule_id=rule.id,
    )
    if template is not None:
        task.template_id = template.id
    if rule.milestone_id is not None and rule.board_column_id is not None:
        await _put_at_end_of_column(session, task, rule.milestone_id, rule.board_column_id)
    if task.work_unit_id is not None:
        work_unit = await session.get(WorkUnit, task.work_unit_id)
        period = await attach_project_period(session, work_unit, local_day, as_utc(now).date()) if work_unit is not None else None
        task.period_id = period.id if period is not None else None
    if effective_rule is not None:
        if assignee_id is not None:
            notify.assigned(session, task, None)
        else:
            notify.unassigned_place_holder(session, task)
    elif people is not None and task.owning_unit_id is not None:
        await _give_out_by_team_policy(session, people, rule.organization_id, task)
    await _start_type_workflow(session, people, task, None)
    await session.flush()
    return task


async def _maybe_advance_after_done(
    session: AsyncSession,
    people: Optional[PeopleDirectory],
    finished_task: Task,
    finished_at: datetime,
) -> Optional[Task]:
    """
    In `after_done` mode, finishing a task created by a recurring rule spawns the next task
    (unless another unfinished task of the rule exists, the rule is no longer active, or its
    count/end limit has been reached).
    """
    if finished_task.recurring_rule_id is None:
        return None
    await session.flush()
    rule = await session.get(RecurringTaskRule, finished_task.recurring_rule_id)
    if rule is None or rule.status != "active" or (rule.mode or "schedule") != "after_done":
        return None
    project_ended, project_paused = await rule_project_lifecycle(session, rule)
    if project_ended or project_paused:
        return None

    other_open = await session.scalar(
        select(Task.id).where(
            Task.organization_id == rule.organization_id,
            Task.recurring_rule_id == rule.id,
            Task.id != finished_task.id,
            Task.status.notin_(("done", "cancelled")),
        ).limit(1)
    )
    if other_open is not None:
        return None

    ends_utc = as_utc(rule.ends_at) if rule.ends_at else None
    at_utc = as_utc(finished_at)
    if ends_utc is not None and at_utc > ends_utc:
        rule.status = "ended"
        rule.version = (rule.version or 1) + 1
        return None

    count_limit = _raw_count_limit(rule.rrule)
    rdates_dt = _parse_rule_rdates(rule)
    if count_limit is None and not rule.rrule and rdates_dt:
        count_limit = len(rdates_dt)

    existing_count = 0
    if count_limit is not None:
        existing_count = int(
            await session.scalar(
                select(func.count(Task.id)).where(
                    Task.organization_id == rule.organization_id,
                    Task.recurring_rule_id == rule.id,
                )
            )
            or 0
        )
        if existing_count >= count_limit:
            rule.status = "ended"
            rule.version = (rule.version or 1) + 1
            return None

    cal = await _calendar_for_rule(rule.organization_id, rule.owning_unit_id)
    occ_dt = adjust_occurrence(at_utc, rule.timezone or "UTC", rule.on_non_working_day or "move_next", cal).scheduled_at
    if ends_utc is not None and occ_dt > ends_utc:
        rule.status = "ended"
        rule.version = (rule.version or 1) + 1
        return None

    try:
        zone = ZoneInfo(rule.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc

    local_day = occ_dt.astimezone(zone).date()
    next_task = await create_recurring_task(session, people, rule, occ_dt, local_day, at_utc)
    if next_task is None:
        return None

    rule.last_run_at = at_utc
    new_count = existing_count + 1
    if count_limit is not None and new_count >= count_limit:
        rule.status = "ended"
        rule.next_run_at = occ_dt
    else:
        try:
            following = _next_occurrence_for_rule(
                rule.rrule,
                rdates_dt,
                rule.series_start or rule.next_run_at,
                rule.timezone or "UTC",
                occ_dt,
                strictly_after=True,
                policy=rule.on_non_working_day or "move_next",
                cal=cal,
                ends_at=ends_utc,
            )
        except RRuleInvalidError:
            following = None
        if following is not None:
            rule.next_run_at = following
        else:
            rule.status = "active"
            rule.next_run_at = ends_utc + timedelta(seconds=1) if ends_utc is not None else occ_dt
    rule.version = (rule.version or 1) + 1
    await session.flush()
    return next_task


# --- Tasks Summary for Home/Gateway ------------------------------------------


async def get_tasks_summary(
    session: AsyncSession,
    org_id: uuid.UUID,
    caller_user_id: uuid.UUID,
    owning_unit_id: Optional[uuid.UUID] = None,
    *,
    include_sub_units: bool = False,
    owning_unit_scope_path: Optional[str] = None,
) -> dict:
    """
    The caller's own counts for Home: open work assigned to them (and of it, due today and
    overdue), work waiting for their review, and work they gave someone else that is still open.
    With `owning_unit_id`, only that team's tasks (and sub-units when `include_sub_units`).
    Only their own tasks are counted, so no view rule is needed.
    """
    now = datetime.now(timezone.utc)
    today_start = datetime(now.year, now.month, now.day, 0, 0, 0, tzinfo=timezone.utc)
    today_end = datetime(now.year, now.month, now.day, 23, 59, 59, 999999, tzinfo=timezone.utc)
    open_statuses = sorted(_OPEN_TASK_STATUSES)
    unit_cond = owning_unit_condition(
        owning_unit_id,
        include_sub_units=include_sub_units,
        scope_path=owning_unit_scope_path,
    )

    async def count(*conditions: ColumnElement[bool]) -> int:
        query = select(func.count(Task.id)).where(Task.organization_id == org_id, *conditions)
        if unit_cond is not None:
            query = query.where(unit_cond)
        return int((await session.execute(query)).scalar_one() or 0)

    mine_open = (Task.assignee_user_id == caller_user_id, Task.status.in_(open_statuses))
    return {
        "assigned_open": await count(*mine_open),
        "due_today": await count(*mine_open, Task.due_at >= today_start, Task.due_at <= today_end),
        "overdue": await count(*mine_open, Task.due_at < now),
        "waiting_for_my_review": await count(
            Task.reviewer_user_id == caller_user_id, Task.status.in_(sorted(_WAITING_FOR_REVIEW))
        ),
        # Given to someone else or to a team's queue, and not finished yet.
        "given_by_me_in_progress": await count(
            Task.created_by == caller_user_id,
            or_(Task.assignee_user_id.is_(None), Task.assignee_user_id != caller_user_id),
            Task.status.in_(open_statuses),
        ),
    }

