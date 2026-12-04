"""
The board by workflow stage (B5): GET /tasks/board?group_by=stage&workflow=<code>.

One column per stage of the workflow's published version, in order, so two stages of the same
status (Content writing and Graphic design, both in progress) are separate columns. A task is in
the column of the stage its governing workflow is in now (matched by stage code, so tasks still
on an older version find their column). End stages are columns of the tasks that finished there
recently (`done_within_days`). The same view rules as the task list apply (TaskFilters.view), so
counts never exceed what the caller may see, and no task is in two columns.

Each column carries its true count and its first tasks, most urgent first; one column can be
paged on its own (`column` + `cursor`, an offset). Each card says whether the caller may move it
on (who may, as the steps decide; the checklist and documents are checked when the step is taken,
GET /tasks/{id}/transitions) and how many tasks it still waits for. Moving a card is a step:
POST /tasks/{id}/transitions.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError, WorkflowDefinitionNotFoundError
from models.task import Task, TaskDependency
from models.workflow_definition import WorkflowDefinition, WorkflowVersion
from models.workflow_instance import StageRun, WorkflowInstance
from models.workflow_stage import Stage, Transition
from schemas.tasks import BoardColumn, BoardResponse, BoardStep
from services.identity_client import Actor
from services.refs import unit_ref
from services.stage_checker import checker_refusal, is_send_back_transition
from services.tasks import (
    TASK_SUBJECT,
    TaskFilters,
    _TERMINAL_TASK_STATUSES,
    _filtered_tasks,
    _stage_checker,
    _task_responses,
    _work_order,
)
import permissions

_LIVE = ("running", "waiting_approval", "on_hold")


async def _published_stages(session: AsyncSession, org_id: uuid.UUID, workflow_code: str):
    definition = (
        await session.execute(
            select(WorkflowDefinition).where(
                WorkflowDefinition.organization_id == org_id, WorkflowDefinition.code == workflow_code
            )
        )
    ).scalars().first()
    if definition is None:
        raise WorkflowDefinitionNotFoundError(workflow_code)
    if definition.current_version_id is None:
        raise ValidationFailedError("workflow", "The workflow has no published version yet")
    stages = list(
        (
            await session.execute(
                select(Stage).where(Stage.version_id == definition.current_version_id).order_by(Stage.seq)
            )
        ).scalars().all()
    )
    version_ids = select(WorkflowVersion.id).where(WorkflowVersion.definition_id == definition.id)
    return definition, stages, version_ids


def _in_stage(stage_code: str, version_ids, live: bool):
    """Ids of the tasks whose governing workflow (of this definition) is in, or ended in, the stage."""
    query = (
        select(WorkflowInstance.subject_id)
        .join(StageRun, StageRun.instance_id == WorkflowInstance.id)
        .join(Stage, Stage.id == StageRun.stage_id)
        .where(
            WorkflowInstance.subject_type == TASK_SUBJECT,
            WorkflowInstance.governs_status.is_(True),
            WorkflowInstance.version_id.in_(version_ids),
            Stage.code == stage_code,
        )
    )
    if live:
        return query.where(WorkflowInstance.status.in_(_LIVE), StageRun.exited_at.is_(None))
    return query.where(WorkflowInstance.status == "completed")


async def _steps_by_stage(session: AsyncSession, stages: list[Stage]) -> dict[uuid.UUID, list[BoardStep]]:
    if not stages:
        return {}
    stage_of = {stage.id: stage for stage in stages}
    rows = (
        await session.execute(
            select(Transition).where(Transition.from_stage_id.in_(stage_of)).order_by(Transition.priority.desc(), Transition.code)
        )
    ).scalars().all()
    steps: dict[uuid.UUID, list[BoardStep]] = {stage.id: [] for stage in stages}
    for transition in rows:
        from_stage = stage_of.get(transition.from_stage_id)
        to_stage = stage_of.get(transition.to_stage_id)
        steps[transition.from_stage_id].append(
            BoardStep(
                code=transition.code,
                name=transition.name,
                to_stage=to_stage.code if to_stage else "",
                sends_back=is_send_back_transition(from_stage, to_stage),
            )
        )
    return steps


async def _open_dependencies(session: AsyncSession, task_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not task_ids:
        return {}
    rows = await session.execute(
        select(TaskDependency.task_id, func.count())
        .join(Task, Task.id == TaskDependency.depends_on_task_id)
        .where(TaskDependency.task_id.in_(task_ids), Task.status.notin_(_TERMINAL_TASK_STATUSES))
        .group_by(TaskDependency.task_id)
    )
    return dict(rows.all())


def _may_move(actor: Actor, task: Task, stage: Stage) -> bool:
    """Who may move the card on from its stage (as services/task_workflows.py decides), without the checklist and documents."""
    if stage.status_category == "in_review":
        if stage.reviewer_selector:
            return checker_refusal(actor, stage.name, stage.reviewer_selector) is None
        return task.reviewer_user_id == actor.user_id or actor.has(permissions.TASK_REVIEW)
    return task.assignee_user_id == actor.user_id or actor.has(permissions.TASK_WRITE)


async def stage_board(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    filters: TaskFilters,
    workflow_code: Optional[str],
    per_column: int,
    done_within_days: int,
    column: Optional[str] = None,
    cursor: Optional[str] = None,
) -> BoardResponse:
    if not workflow_code:
        raise ValidationFailedError("workflow", "Choose the workflow whose stages are the columns")
    offset = 0
    if cursor is not None:
        if column is None or not cursor.isdigit():
            raise ValidationFailedError("cursor", "A cursor pages one column: send it with that column's key")
        offset = int(cursor)
    _, stages, version_ids = await _published_stages(session, org_id, workflow_code)
    if column is not None and column not in {stage.code for stage in stages}:
        raise ValidationFailedError("column", f"'{column}' isn't a stage of this workflow")

    base = _filtered_tasks(org_id, actor.user_id, filters)
    recent = datetime.now(timezone.utc) - timedelta(days=done_within_days)
    steps = await _steps_by_stage(session, stages)
    built = []
    for stage in stages:
        if column is not None and stage.code != column:
            continue
        ended = stage.stage_type == "end"
        query = base.where(Task.id.in_(_in_stage(stage.code, version_ids, live=not ended)))
        if ended:
            query = query.where(Task.updated_at >= recent)
        count = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
        rows = list((await session.execute(query.order_by(*_work_order()).offset(offset).limit(per_column))).scalars().all())
        built.append((stage, count, rows))

    tasks = [task for _, _, rows in built for task in rows]
    responses = iter(await _task_responses(session, tasks))
    waiting = await _open_dependencies(session, [task.id for task in tasks])
    columns = []
    for stage, count, rows in built:
        cards = []
        for task in rows:
            card = next(responses)
            if card.governing_workflow is not None:
                card.governing_workflow.can_move = _may_move(actor, task, stage)
            card.dependencies_open = waiting.get(task.id, 0)
            cards.append(card)
        shown = offset + len(rows)
        columns.append(BoardColumn(
            key=stage.code,
            label=stage.name,
            seq=stage.seq,
            status_category=stage.status_category,
            team=unit_ref(uuid.UUID(str(stage.owner_unit_selector["unit_id"])))
            if (stage.owner_unit_selector or {}).get("unit_id")
            else None,
            checker=_stage_checker(stage.status_category, stage.reviewer_selector),
            sla=stage.sla_policy_code,
            steps=steps.get(stage.id, []),
            count=count,
            tasks=cards,
            has_more=count > shown,
            next_cursor=str(shown) if count > shown else None,
        ))
    return BoardResponse(group_by="stage", workflow=workflow_code, columns=columns)
