"""
Installing a project template (T5 of FBOS_PROJECT_TEMPLATE_PLAN.md).

A template version (schemas/template_structure.py) plans milestones, each with its stages and the
tasks that start in them. The head of the team a project belongs to (or the project's manager)
previews it with dates worked out from the project's start and the suggested people, changes what
they need (who does each task, who reviews it, when it starts and is due, its estimate and
priority, tasks to leave out, milestone dates) and installs it once: one transaction makes the
milestones, a board per milestone with the stages as its columns, and the tasks as cards in their
stage, with their dependencies. Assignees are checked against the project's team; each is told.

Which templates a project may take: the project's own kind, kept by the project's team, by a unit
the installer belongs to (their teams and the units above), or by the whole company (none).

A repeating task (its `repeat`, schemas/template_structure.py) is made as a repeating rule instead
of one task: about the project, from the task's fields, starting at the task's start, its tasks put
last in the task's stage on its milestone's board, stopping at the milestone's due date or when
the project ends. The head may change its repeat, make it once instead, or leave it out. The rule
is keyed by template version, task and project (`source_key`), so it is made once.

The plan (`project_plan`) reads it all back: milestones with their progress and their boards.
A card moves between stages with `place_task`; the stage is a planning column, separate from the
task's status.
"""
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import (
    InvalidStateTransitionError,
    NotTeamHeadError,
    TaskNotFoundError,
    TemplateAlreadyInstalledError,
    TemplateNotFoundError,
    TemplateRetiredError,
    ValidationFailedError,
    WorkUnitNotFoundError,
)
from models.board import Board, BoardColumn
from models.delivery import Milestone
from models.task import Task, TaskDependency
from models.task_template import RecurringTaskRule
from models.work_unit import WorkUnit
from models.work_unit_template import WorkTemplate, WorkTemplateVersion, WorkUnitType
from schemas.common import SubjectRefInput
from schemas.template_installs import (
    InstallPreview,
    InstalledTemplate,
    PlanColumn,
    PlanMilestone,
    PlanTaskCard,
    PreviewMilestone,
    PreviewStage,
    PreviewTask,
    ProjectPlan,
    TaskBoardPlace,
    TaskChoice,
    TemplateChoice,
    TemplateInstall,
)
from schemas.tasks import RecurringBlueprint
from schemas.template_structure import TaskRepeat, TemplateMilestone, TemplateStructure, TemplateTask, is_structure_v2
from services.assignees import ensure_assignable
from services.identity_client import Actor
from services.ongoing import is_ongoing_type
from services.periods import attach_project_period
from services.ranks import MAX_RANK_LENGTH, rank_between, spread_ranks
from services.refs import user_ref
from services.rrules import describe_rrule
from services.task_profiles import as_utc
from services.tasks import (
    WORK_UNIT_SUBJECT,
    _calendar_for_rule,
    _give_out_by_team_policy,
    _insert_task,
    _serialize_rdates,
    _start_type_workflow,
    adjusted_rule_occurrences,
    resolve_scope_path,
    task_type_by_code,
)
from services.views import project_view
from services.work_units import _published_version, ensure_work_unit_visible
import services.notifications as notify

TEMPLATE_TASK_SOURCE = "delivery.template_task"
_CLOSED_PROJECT_STATUSES = {"completed", "closed", "cancelled"}
_DONE_TASK_STATUSES = {"done"}
_FINISHED_TASK_STATUSES = {"done", "cancelled"}


# --- Who and what ------------------------------------------------------------------------


async def _project(session: AsyncSession, actor: Actor, work_unit_id: uuid.UUID) -> WorkUnit:
    project = await session.scalar(
        select(WorkUnit).where(WorkUnit.id == work_unit_id, WorkUnit.organization_id == actor.organization_id)
    )
    if project is None:
        raise WorkUnitNotFoundError(str(work_unit_id))
    view = await project_view(session, actor)
    if view is not None:
        await ensure_work_unit_visible(session, actor.organization_id, work_unit_id, view)
    return project


async def _team_heads(people: Any, project: WorkUnit) -> list[uuid.UUID]:
    if project.owning_unit_id is None:
        return []
    return await people.unit_heads(project.organization_id, project.owning_unit_id)


async def _may_set_up(people: Any, actor: Actor, project: WorkUnit) -> bool:
    """The head of the project's team (or of a unit above it), the project's manager, or an administrator."""
    if actor.is_superuser:
        return True
    if project.manager_user_id is not None and project.manager_user_id == actor.user_id:
        return True
    return actor.user_id in await _team_heads(people, project)


async def _ensure_may_set_up(people: Any, actor: Actor, project: WorkUnit) -> None:
    if not await _may_set_up(people, actor, project):
        raise NotTeamHeadError()


async def _template_version(
    session: AsyncSession, actor: Actor, project: WorkUnit, choice: TemplateChoice
) -> tuple[WorkTemplate, WorkTemplateVersion, TemplateStructure]:
    template = await session.scalar(
        select(WorkTemplate).where(WorkTemplate.organization_id == actor.organization_id, WorkTemplate.code == choice.template_code)
    )
    if template is None:
        raise TemplateNotFoundError(choice.template_code)
    if template.status != "active":
        raise TemplateRetiredError(template.code)
    if template.work_unit_type_id != project.work_unit_type_id:
        raise ValidationFailedError("template_code", "The template is for another kind of project")
    usable_teams = {project.owning_unit_id, *actor.member_unit_ids}
    if template.owning_unit_id is not None and template.owning_unit_id not in usable_teams:
        raise ValidationFailedError("template_code", "The template belongs to another team")
    version = await _published_version(session, template, choice.template_version_no)
    if not is_structure_v2(version.structure):
        raise ValidationFailedError("template_code", "This template version has no milestones and stages to install")
    return template, version, TemplateStructure.model_validate(version.structure)


# --- Planning dates and people ------------------------------------------------------------


def _at_start_of(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def _project_start(project: WorkUnit) -> date:
    """Where the plan counts from: the project's planned start, else today."""
    return project.planned_start or datetime.now(timezone.utc).date()


def _milestone_dates(project: WorkUnit, milestone: TemplateMilestone) -> tuple[Optional[date], Optional[date]]:
    if milestone.ongoing:
        return None, None
    start = _project_start(project) + timedelta(days=milestone.start_offset_days or 0)
    return start, start + timedelta(days=milestone.duration_days or 0)


def _task_anchor_start(project: WorkUnit, milestone: TemplateMilestone, start: Optional[date]) -> date:
    if start is not None:
        return start
    return _project_start(project) + timedelta(days=milestone.start_offset_days or 0)


def _check_ongoing_install_allowed(ongoing: bool, structure: TemplateStructure) -> None:
    if not ongoing and any(m.ongoing for m in structure.milestones):
        raise ValidationFailedError(
            "template_code",
            "Ongoing template blocks can only be installed on ongoing (retainer) projects",
        )


def _task_times(milestone_start: date, task: TemplateTask) -> tuple[datetime, datetime]:
    start = _at_start_of(milestone_start + timedelta(days=task.start_offset_days))
    return start, start + timedelta(days=task.duration_days)


def _suggested_assignee(task: TemplateTask, team_head: Optional[uuid.UUID]) -> Optional[uuid.UUID]:
    rule = task.default_assignee
    if rule.kind == "team_head":
        return team_head
    if rule.kind == "person":
        return rule.user_id
    return None


@dataclass
class _RepeatPlan:
    repeat: TaskRepeat
    first: datetime
    next_dates: list[datetime]
    ends_at: Optional[datetime]


async def _project_is_ongoing(session: AsyncSession, project: WorkUnit) -> bool:
    unit_type = await session.get(WorkUnitType, project.work_unit_type_id)
    return unit_type is not None and is_ongoing_type(unit_type)


async def _plan_repeat(
    project: WorkUnit,
    ongoing: bool,
    key: str,
    repeat: TaskRepeat,
    start_at: datetime,
    milestone_due: Optional[date],
    milestone_ongoing: bool = False,
) -> _RepeatPlan:
    """When a repeating task's tasks come: from its start, until its milestone is due or the project ends."""
    if repeat.until == "milestone_end" and milestone_due is None:
        raise ValidationFailedError(
            f"tasks.{key}.repeat",
            "Choose 'End of the project' for an ongoing stream without a due date",
        )
    until = repeat.until or ("project_end" if ongoing or milestone_ongoing else "milestone_end")
    ends_at = (
        _at_start_of(milestone_due + timedelta(days=1)) - timedelta(seconds=1)
        if until == "milestone_end" and milestone_due is not None
        else None
    )
    cal = await _calendar_for_rule(project.organization_id, project.owning_unit_id)
    try:
        dates = adjusted_rule_occurrences(
            repeat.rrule,
            [as_utc(d) for d in repeat.rdates],
            start_at,
            repeat.timezone or "UTC",
            "move_next",
            cal,
            ends_at=ends_at,
            max_items=3,
        )
    except ValueError as exc:
        raise ValidationFailedError(f"tasks.{key}.repeat", str(exc)) from exc
    upcoming = [d.scheduled_at for d in dates if ends_at is None or d.scheduled_at <= ends_at]
    if not upcoming:
        raise ValidationFailedError(f"tasks.{key}.repeat", "It has no dates before it stops")
    return _RepeatPlan(repeat=repeat, first=upcoming[0], next_dates=upcoming[:3], ends_at=ends_at)


def _repeat_summary(plan: _RepeatPlan) -> str:
    repeat = plan.repeat
    return describe_rrule(
        repeat.rrule, [as_utc(d) for d in repeat.rdates], repeat.timezone or "UTC", ends_at=plan.ends_at, mode=repeat.mode
    )


async def preview_install(
    session: AsyncSession, actor: Actor, people: Any, work_unit_id: uuid.UUID, data: TemplateChoice
) -> InstallPreview:
    project = await _project(session, actor, work_unit_id)
    await _ensure_may_set_up(people, actor, project)
    template, version, structure = await _template_version(session, actor, project, data)
    heads = await _team_heads(people, project)
    team_head = heads[0] if heads else None
    ongoing = await _project_is_ongoing(session, project)
    _check_ongoing_install_allowed(ongoing, structure)

    milestones = []
    for milestone in structure.milestones:
        start, due = _milestone_dates(project, milestone)
        anchor_start = _task_anchor_start(project, milestone, start)
        tasks = []
        for stage in milestone.stages:
            for task in stage.tasks:
                task_start, task_due = _task_times(anchor_start, task)
                repeat = (
                    await _plan_repeat(project, ongoing, task.key, task.repeat, task_start, due, milestone.ongoing)
                    if task.repeat
                    else None
                )
                if repeat is not None:
                    task_start = repeat.first
                    task_due = task_start + timedelta(days=repeat.repeat.due_in_days or 0)
                tasks.append(
                    PreviewTask(
                        key=task.key,
                        title=task.title,
                        task_type_code=task.task_type_code,
                        stage_key=stage.key,
                        priority=task.priority,
                        start_at=task_start,
                        due_at=task_due,
                        estimate_minutes=task.estimate_minutes,
                        assignee=user_ref(_suggested_assignee(task, team_head)),
                        assignee_rule=task.default_assignee.kind,
                        reviewer=user_ref(task.reviewer_user_id),
                        depends_on=task.depends_on,
                        repeat=task.repeat,
                        repeat_summary=_repeat_summary(repeat) if repeat else None,
                        next_dates=repeat.next_dates if repeat else [],
                        repeat_ends_at=repeat.ends_at if repeat else None,
                    )
                )
        milestones.append(
            PreviewMilestone(
                key=milestone.key,
                name=milestone.name,
                ongoing=milestone.ongoing,
                planned_start=start,
                planned_date=due,
                weight=milestone.weight,
                is_billing=milestone.is_billing,
                requires_client_acceptance=milestone.requires_client_acceptance,
                stages=[PreviewStage(key=s.key, name=s.name, wip_limit=s.wip_limit) for s in milestone.stages],
                tasks=tasks,
            )
        )
    return InstallPreview(
        template_code=template.code,
        template_name=template.name,
        template_version_no=version.version_no,
        project_start=_project_start(project),
        milestones=milestones,
    )


# --- Installing ----------------------------------------------------------------------------


def _choices_by_key(structure: TemplateStructure, data: TemplateInstall) -> tuple[dict, dict[str, TaskChoice]]:
    milestone_keys = {m.key for m in structure.milestones}
    task_keys = {t.key for t in structure.tasks()}
    for index, chosen in enumerate(data.milestones):
        if chosen.key not in milestone_keys:
            raise ValidationFailedError(f"milestones.{index}.key", f"The template has no milestone '{chosen.key}'")
    for index, chosen in enumerate(data.tasks):
        if chosen.key not in task_keys:
            raise ValidationFailedError(f"tasks.{index}.key", f"The template has no task '{chosen.key}'")
    return {m.key: m for m in data.milestones}, {t.key: t for t in data.tasks}


def _chosen(choice: Optional[TaskChoice], field: str, suggested):
    """What the head sent for a field, else the suggestion (a field sent as null is null)."""
    if choice is not None and field in choice.model_fields_set:
        return getattr(choice, field)
    return suggested


@dataclass
class _PlannedTask:
    template: TemplateTask
    stage_key: str
    assignee: Optional[uuid.UUID]
    reviewer: Optional[uuid.UUID]
    start_at: Optional[datetime]
    due_at: Optional[datetime]
    estimate_minutes: Optional[int]
    priority: str
    task_type: Any
    profile: Any
    # Set for a repeating task: a rule is made instead of one task.
    repeat: Optional[_RepeatPlan] = None


@dataclass
class _PlannedMilestone:
    template: TemplateMilestone
    start: Optional[date]
    due: Optional[date]
    tasks: list[_PlannedTask]


async def _plan_install(
    session: AsyncSession, people: Any, project: WorkUnit, structure: TemplateStructure, data: TemplateInstall
) -> list[_PlannedMilestone]:
    """Everything the install will make, checked before anything is saved."""
    milestone_choices, task_choices = _choices_by_key(structure, data)
    heads = await _team_heads(people, project)
    team_head = heads[0] if heads else None
    ongoing = await _project_is_ongoing(session, project)
    _check_ongoing_install_allowed(ongoing, structure)
    planned: list[_PlannedMilestone] = []
    for milestone in structure.milestones:
        start, due = _milestone_dates(project, milestone)
        chosen = milestone_choices.get(milestone.key)
        if milestone.ongoing:
            start = chosen.planned_start if chosen else None
            due = chosen.planned_date if chosen else None
        else:
            start = chosen.planned_start if chosen and chosen.planned_start else start
            due = chosen.planned_date if chosen and chosen.planned_date else due
        if start is not None and due is not None and due < start:
            raise ValidationFailedError(f"milestones.{milestone.key}.planned_date", "A milestone is due on or after it starts")
        anchor_start = _task_anchor_start(project, milestone, start)
        tasks = []
        for stage in milestone.stages:
            for task in stage.tasks:
                choice = task_choices.get(task.key)
                if choice is not None and choice.skip:
                    continue
                planned_task = await _plan_task(session, people, project, stage.key, task, choice, anchor_start, team_head)
                repeat = _chosen(choice, "repeat", task.repeat)
                if repeat is not None:
                    if task.depends_on:
                        raise ValidationFailedError(f"tasks.{task.key}.repeat", "A task that waits for others can't repeat")
                    if any(task.key in other.depends_on for other in structure.tasks()):
                        raise ValidationFailedError(f"tasks.{task.key}.repeat", "Other tasks wait for it, so it can't repeat")
                    first_start = planned_task.start_at or _task_times(anchor_start, task)[0]
                    planned_task.repeat = await _plan_repeat(project, ongoing, task.key, repeat, first_start, due, milestone.ongoing)
                tasks.append(planned_task)
        planned.append(_PlannedMilestone(template=milestone, start=start, due=due, tasks=tasks))
    return planned


async def _plan_task(
    session: AsyncSession,
    people: Any,
    project: WorkUnit,
    stage_key: str,
    task: TemplateTask,
    choice: Optional[TaskChoice],
    milestone_start: date,
    team_head: Optional[uuid.UUID],
) -> _PlannedTask:
    start_at, due_at = _task_times(milestone_start, task)
    start_at = _chosen(choice, "start_at", start_at)
    due_at = _chosen(choice, "due_at", due_at)
    if start_at is not None and due_at is not None and due_at < start_at:
        raise ValidationFailedError(f"tasks.{task.key}.due_at", "A task is due on or after it starts")
    assignee = _chosen(choice, "assignee_user_id", _suggested_assignee(task, team_head))
    if assignee is not None:
        await ensure_assignable(session, people, project.organization_id, project.owning_unit_id, assignee)
    task_type, profile = await task_type_by_code(session, project.organization_id, task.task_type_code)
    return _PlannedTask(
        template=task,
        stage_key=stage_key,
        assignee=assignee,
        reviewer=_chosen(choice, "reviewer_user_id", task.reviewer_user_id),
        start_at=start_at,
        due_at=due_at,
        estimate_minutes=_chosen(choice, "estimate_minutes", None) or task.estimate_minutes,
        priority=_chosen(choice, "priority", None) or task.priority,
        task_type=task_type,
        profile=profile,
    )


async def install_template(
    session: AsyncSession, actor: Actor, people: Any, work_unit_id: uuid.UUID, data: TemplateInstall
) -> ProjectPlan:
    project = await _project(session, actor, work_unit_id)
    await _ensure_may_set_up(people, actor, project)
    if project.template_installed_at is not None:
        raise TemplateAlreadyInstalledError()
    if project.status in _CLOSED_PROJECT_STATUSES:
        raise InvalidStateTransitionError(project.status, "set_up")
    template, version, structure = await _template_version(session, actor, project, data)
    planned = await _plan_install(session, people, project, structure, data)
    now = datetime.now(timezone.utc)
    project_scope_path = await resolve_scope_path(people, project.organization_id, project.owning_unit_id)

    task_ids: dict[str, uuid.UUID] = {}
    for seq, item in enumerate(planned, start=1):
        milestone = Milestone(
            work_unit_id=project.id,
            code=item.template.key.upper(),
            name=item.template.name,
            ongoing=item.template.ongoing,
            seq=seq,
            weight=0 if item.template.ongoing else item.template.weight,
            planned_start=item.start,
            planned_date=item.due,
            is_billing_milestone=False if item.template.ongoing else item.template.is_billing,
            requires_client_acceptance=False if item.template.ongoing else item.template.requires_client_acceptance,
            status="pending",
        )
        session.add(milestone)
        await session.flush()
        board = Board(
            organization_id=project.organization_id, work_unit_id=project.id, milestone_id=milestone.id,
            name=item.template.name[:120], created_by=actor.user_id, version=1,
        )
        session.add(board)
        await session.flush()
        for stage_seq, stage in enumerate(item.template.stages, start=1):
            column = BoardColumn(board_id=board.id, seq=stage_seq, name=stage.name, description=stage.description, wip_limit=stage.wip_limit)
            session.add(column)
            await session.flush()
            last_rank: Optional[str] = None
            for task in (t for t in item.tasks if t.stage_key == stage.key):
                if task.repeat is not None:
                    _add_repeating_rule(session, actor, project, template, version, milestone, column, task)
                    continue
                last_rank = rank_between(last_rank, None)
                made = await _install_task(
                    session, people, actor, project, milestone, column, last_rank, task, now,
                    scope_path=project_scope_path,
                )
                task_ids[task.template.key] = made.id

    for task in structure.tasks():
        for before in task.depends_on:
            if task.key in task_ids and before in task_ids:
                session.add(TaskDependency(task_id=task_ids[task.key], depends_on_task_id=task_ids[before], dependency_type="FS"))

    project.installed_template_version_id = version.id
    project.template_installed_at = now
    project.template_installed_by = actor.user_id
    project.version += 1
    project.updated_at = now
    await session.flush()
    return await project_plan(session, actor, people, project.id)


def _add_repeating_rule(
    session: AsyncSession,
    actor: Actor,
    project: WorkUnit,
    template: WorkTemplate,
    version: WorkTemplateVersion,
    milestone: Milestone,
    column: BoardColumn,
    task: _PlannedTask,
) -> RecurringTaskRule:
    """The repeating rule a repeating template task becomes (checked by `_plan_install`)."""
    plan = task.repeat
    assert plan is not None
    repeat = plan.repeat
    blueprint = RecurringBlueprint(
        title=task.template.title,
        description=task.template.description,
        task_type_code=task.template.task_type_code,
        priority=task.priority,
        estimate_minutes=task.estimate_minutes,
        checklist=task.template.checklist,
        owning_unit_id=project.owning_unit_id,
        assignee_user_id=task.assignee,
        reviewer_user_id=task.reviewer,
        subject=SubjectRefInput(type=WORK_UNIT_SUBJECT, id=project.id),
    )
    rdates = [as_utc(d) for d in repeat.rdates]
    rule = RecurringTaskRule(
        organization_id=project.organization_id,
        subject_type=WORK_UNIT_SUBJECT,
        subject_id=project.id,
        owning_unit_id=project.owning_unit_id,
        rrule=repeat.rrule,
        rdates=_serialize_rdates(rdates) if rdates else None,
        timezone=repeat.timezone or "UTC",
        series_start=task.start_at or plan.first,
        next_run_at=plan.first,
        ends_at=plan.ends_at,
        status="active",
        assignee_user_id=task.assignee,
        reviewer_user_id=task.reviewer,
        due_in_days=repeat.due_in_days,
        labels=[],
        blueprint=blueprint.model_dump(mode="json"),
        mode=repeat.mode,
        created_by=actor.user_id,
        source_type=TEMPLATE_TASK_SOURCE,
        source_id=version.id,
        source_key=f"{TEMPLATE_TASK_SOURCE}:{version.id}:{task.template.key}:{project.id}",
        source_label=template.name[:255],
        milestone_id=milestone.id,
        board_column_id=column.id,
        version=1,
    )
    session.add(rule)
    return rule


async def _install_task(
    session: AsyncSession,
    people: Any,
    actor: Actor,
    project: WorkUnit,
    milestone: Milestone,
    column: BoardColumn,
    rank: str,
    task: _PlannedTask,
    now: datetime,
    *,
    scope_path: Optional[str] = None,
) -> Task:
    made = await _insert_task(
        session, project.organization_id, actor.user_id,
        task_type=task.task_type, profile=task.profile,
        subject_type=WORK_UNIT_SUBJECT, subject_id=project.id, work_unit_id=project.id,
        title=task.template.title, description=task.template.description,
        owning_unit_id=project.owning_unit_id, assignee_user_id=task.assignee, reviewer_user_id=task.reviewer,
        priority=task.priority, start_at=task.start_at, due_at=task.due_at, estimate_minutes=task.estimate_minutes,
        parent_task_id=None, attributes={}, source="template", created_at=now,
        checklist=[(item.text, bool(item.mandatory)) for item in task.template.checklist],
        scope_path=scope_path,
    )
    made.milestone_id = milestone.id
    made.board_column_id = column.id
    made.board_rank = rank
    target_day = (made.start_at or made.due_at or now).date()
    period = await attach_project_period(session, project, target_day, now.date())
    if period is not None:
        made.period_id = period.id
    if made.assignee_user_id is not None:
        notify.assigned(session, made, actor.user_id)
    await _give_out_by_team_policy(session, people, project.organization_id, made)
    await _start_type_workflow(session, people, made, actor.user_id)
    return made


# --- The plan ------------------------------------------------------------------------------


async def project_plan(session: AsyncSession, actor: Actor, people: Any, work_unit_id: uuid.UUID) -> ProjectPlan:
    project = await _project(session, actor, work_unit_id)
    milestones = list(
        (await session.scalars(select(Milestone).where(Milestone.work_unit_id == project.id).order_by(Milestone.seq, Milestone.id))).all()
    )
    milestone_ids = [m.id for m in milestones]
    boards = {
        b.milestone_id: b
        for b in (await session.scalars(select(Board).where(Board.milestone_id.in_(milestone_ids)))).all()
    } if milestone_ids else {}
    board_ids = [b.id for b in boards.values()]
    columns_of: dict[uuid.UUID, list[BoardColumn]] = {board_id: [] for board_id in board_ids}
    if board_ids:
        for column in (await session.scalars(select(BoardColumn).where(BoardColumn.board_id.in_(board_ids)).order_by(BoardColumn.seq))).all():
            columns_of[column.board_id].append(column)
    tasks = list(
        (
            await session.scalars(
                select(Task).where(Task.milestone_id.in_(milestone_ids)).order_by(Task.board_rank, Task.id)
            )
        ).all()
    ) if milestone_ids else []
    waiting = await _waiting_counts(session, [t.id for t in tasks])

    plan_milestones = []
    for milestone in milestones:
        own = [t for t in tasks if t.milestone_id == milestone.id and t.status != "cancelled"]
        board = boards.get(milestone.id)
        columns = columns_of.get(board.id, []) if board else []
        plan_milestones.append(
            PlanMilestone(
                id=milestone.id,
                code=milestone.code,
                name=milestone.name,
                ongoing=milestone.ongoing,
                seq=milestone.seq,
                planned_start=milestone.planned_start,
                planned_date=milestone.planned_date,
                status=milestone.status,
                weight=float(milestone.weight),
                is_billing_milestone=milestone.is_billing_milestone,
                requires_client_acceptance=milestone.requires_client_acceptance,
                tasks_done=sum(1 for t in own if t.status in _DONE_TASK_STATUSES),
                tasks_total=len(own),
                board_id=board.id if board else None,
                columns=[
                    PlanColumn(
                        id=column.id, name=column.name, description=column.description, seq=column.seq, wip_limit=column.wip_limit,
                        tasks=[_card(t, waiting.get(t.id, 0)) for t in tasks if t.board_column_id == column.id],
                    )
                    for column in columns
                ],
            )
        )

    installed = None
    if project.installed_template_version_id is not None:
        row = (
            await session.execute(
                select(WorkTemplate, WorkTemplateVersion.version_no)
                .join(WorkTemplateVersion, WorkTemplateVersion.template_id == WorkTemplate.id)
                .where(WorkTemplateVersion.id == project.installed_template_version_id)
            )
        ).first()
        if row is not None:
            template, version_no = row
            installed = InstalledTemplate(
                code=template.code, name=template.name, version_no=version_no,
                installed_at=project.template_installed_at, installed_by=user_ref(project.template_installed_by),
            )
    return ProjectPlan(
        work_unit_id=project.id,
        installed=installed,
        can_edit=await _may_move_cards(people, actor, project),
        milestones=plan_milestones,
    )


def _card(task: Task, waiting_for: int) -> PlanTaskCard:
    return PlanTaskCard(
        id=task.id,
        code=task.code,
        title=task.title,
        status=task.status,
        priority=task.priority,
        assignee=user_ref(task.assignee_user_id),
        reviewer=user_ref(task.reviewer_user_id),
        start_at=task.start_at,
        due_at=task.due_at,
        estimate_minutes=task.estimate_minutes,
        logged_minutes=task.logged_minutes or 0,
        waiting_for=waiting_for,
    )


async def _waiting_counts(session: AsyncSession, task_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not task_ids:
        return {}
    rows = await session.execute(
        select(TaskDependency.task_id, func.count())
        .join(Task, Task.id == TaskDependency.depends_on_task_id)
        .where(TaskDependency.task_id.in_(task_ids), Task.status.notin_(_FINISHED_TASK_STATUSES))
        .group_by(TaskDependency.task_id)
    )
    return dict(rows.all())


# --- Moving a card ---------------------------------------------------------------------------


async def _may_move_cards(people: Any, actor: Actor, project: WorkUnit) -> bool:
    """Project managers in general, and whoever may set the project up."""
    if actor.has(permissions.WORK_UNIT_WRITE):
        return True
    return await _may_set_up(people, actor, project)


async def place_task(session: AsyncSession, actor: Actor, people: Any, task_id: uuid.UUID, data: TaskBoardPlace) -> PlanTaskCard:
    """Put a task card in a stage of its milestone's board, after or before another card (neither: at the bottom)."""
    task = await session.scalar(select(Task).where(Task.id == task_id, Task.organization_id == actor.organization_id))
    if task is None or task.milestone_id is None or task.work_unit_id is None:
        raise TaskNotFoundError(str(task_id))
    try:
        project = await _project(session, actor, task.work_unit_id)
    except WorkUnitNotFoundError:
        raise TaskNotFoundError(str(task_id)) from None
    if not await _may_move_cards(people, actor, project):
        raise NotTeamHeadError()
    column = await session.scalar(
        select(BoardColumn)
        .join(Board, Board.id == BoardColumn.board_id)
        .where(BoardColumn.id == data.column_id, Board.milestone_id == task.milestone_id)
    )
    if column is None:
        raise ValidationFailedError("column_id", "That isn't a stage of this task's milestone")

    others = list(
        (
            await session.execute(
                select(Task.id, Task.board_rank)
                .where(Task.board_column_id == column.id, Task.id != task.id)
                .order_by(Task.board_rank, Task.id)
            )
        ).all()
    )
    ids = [other_id for other_id, _ in others]
    index = len(ids)
    if data.after_task_id is not None:
        if data.after_task_id not in ids:
            raise ValidationFailedError("after_task_id", "That task isn't in this stage")
        index = ids.index(data.after_task_id) + 1
    elif data.before_task_id is not None:
        if data.before_task_id not in ids:
            raise ValidationFailedError("before_task_id", "That task isn't in this stage")
        index = ids.index(data.before_task_id)

    task.board_column_id = column.id
    above = others[index - 1][1] if index > 0 else None
    below = others[index][1] if index < len(others) else None
    rank = rank_between(above, below) if (above is None or below is None or above < below) else None
    if rank is not None and len(rank) <= MAX_RANK_LENGTH:
        task.board_rank = rank
    else:
        # No key fits between the neighbours: number the column afresh.
        order = [*ids[:index], task.id, *ids[index:]]
        rows = {t.id: t for t in (await session.scalars(select(Task).where(Task.id.in_(order)))).all()}
        for row_id, key in zip(order, spread_ranks(len(order))):
            rows[row_id].board_rank = key
    await session.flush()
    waiting = await _waiting_counts(session, [task.id])
    return _card(task, waiting.get(task.id, 0))
