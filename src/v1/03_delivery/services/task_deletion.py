"""
Client-admin deletion for tasks (DEL-2): impact preview and permanent cascade.

Collects the target task, its recursive sub-tasks, and any review tasks checking them, cleans
up linked records in peer services first (failing closed with 503 before touching local rows),
then deletes all local child rows and the tasks in one transaction.
"""

from collections.abc import Sequence
from dataclasses import dataclass
import uuid

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TaskNotFoundError
from models.board import BoardModuleTask
from models.sla_alert import SlaAlert
from models.task import ChecklistItem, Task, TaskDependency, TaskWatcher
from models.task_assignment import Handover, TaskAssignment
from models.task_tracking import TaskComment, TaskEdit, TaskReview, TaskStatusHistory, TimeEntry
from models.workflow_execution import ActionExecution, TransitionLog
from models.workflow_instance import PendingSignal, StageRun, WorkflowInstance
from schemas.deletion import DeletionImpact, ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor
from services.subject_cleanup_client import UNKNOWN_IMPACT_ROW, SubjectCleanupClient

TASK_SUBJECT_ALIASES = ("delivery.task", "task.task", "task")


@dataclass(frozen=True)
class TaskDeletionScope:
    root_ids: frozenset[uuid.UUID]
    sub_task_ids: frozenset[uuid.UUID]
    review_task_ids: frozenset[uuid.UUID]
    all_task_ids: tuple[uuid.UUID, ...]


async def load_task_or_404(session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID) -> Task:
    row = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise TaskNotFoundError(str(task_id))
    return row


async def collect_task_tree(
    session: AsyncSession,
    org_id: uuid.UUID,
    root_task_ids: Sequence[uuid.UUID],
) -> TaskDeletionScope:
    """Collect root tasks plus recursive sub-tasks and any review tasks about them."""
    roots = frozenset(root_task_ids)
    if not roots:
        return TaskDeletionScope(
            root_ids=roots,
            sub_task_ids=frozenset(),
            review_task_ids=frozenset(),
            all_task_ids=(),
        )

    seen: set[uuid.UUID] = set(roots)
    sub_tasks: set[uuid.UUID] = set()
    review_tasks: set[uuid.UUID] = set()
    frontier: set[uuid.UUID] = set(roots)

    while frontier:
        child_rows = (
            await session.execute(
                select(Task.id).where(
                    Task.organization_id == org_id,
                    Task.parent_task_id.in_(frontier),
                )
            )
        ).scalars().all()

        review_rows = (
            await session.execute(
                select(Task.id).where(
                    Task.organization_id == org_id,
                    Task.subject_type.in_(TASK_SUBJECT_ALIASES),
                    Task.subject_id.in_(frontier),
                )
            )
        ).scalars().all()

        next_frontier: set[uuid.UUID] = set()
        for cid in child_rows:
            if cid not in seen:
                seen.add(cid)
                sub_tasks.add(cid)
                next_frontier.add(cid)
        for rid in review_rows:
            if rid not in seen:
                seen.add(rid)
                review_tasks.add(rid)
                next_frontier.add(rid)
        frontier = next_frontier

    return TaskDeletionScope(
        root_ids=roots,
        sub_task_ids=frozenset(sub_tasks),
        review_task_ids=frozenset(review_tasks),
        all_task_ids=tuple(seen),
    )


async def _count(session: AsyncSession, stmt) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def local_task_impact_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    scope: TaskDeletionScope,
    *,
    include_root_count: bool = False,
) -> list[ImpactRow]:
    if not scope.all_task_ids:
        return []
    tids = scope.all_task_ids
    rows: list[ImpactRow] = []

    def _add(kind: str, label: str, count: int) -> None:
        if count > 0:
            rows.append(ImpactRow(kind=kind, label=label, count=count))

    if include_root_count:
        _add("tasks", "Tasks", len(tids))
    else:
        _add("sub_tasks", "Sub-tasks", len(scope.sub_task_ids))
        _add("review_tasks", "Review tasks", len(scope.review_task_ids))

    _add(
        "comments",
        "Comments",
        await _count(session, select(func.count()).select_from(TaskComment).where(TaskComment.task_id.in_(tids))),
    )
    _add(
        "time_entries",
        "Time entries",
        await _count(session, select(func.count()).select_from(TimeEntry).where(TimeEntry.task_id.in_(tids))),
    )
    _add(
        "checklist_items",
        "Checklist items",
        await _count(session, select(func.count()).select_from(ChecklistItem).where(ChecklistItem.task_id.in_(tids))),
    )
    _add(
        "dependencies",
        "Dependencies",
        await _count(
            session,
            select(func.count())
            .select_from(TaskDependency)
            .where(or_(TaskDependency.task_id.in_(tids), TaskDependency.depends_on_task_id.in_(tids))),
        ),
    )
    _add(
        "assignments",
        "Assignments",
        await _count(session, select(func.count()).select_from(TaskAssignment).where(TaskAssignment.task_id.in_(tids))),
    )
    _add(
        "reviews",
        "Reviews",
        await _count(session, select(func.count()).select_from(TaskReview).where(TaskReview.task_id.in_(tids))),
    )
    _add(
        "board_links",
        "Board links",
        await _count(session, select(func.count()).select_from(BoardModuleTask).where(BoardModuleTask.task_id.in_(tids))),
    )
    _add(
        "handovers",
        "Handovers",
        await _count(
            session,
            select(func.count())
            .select_from(Handover)
            .where(
                Handover.organization_id == org_id,
                or_(
                    and_(Handover.subject_type.in_(TASK_SUBJECT_ALIASES), Handover.subject_id.in_(tids)),
                    Handover.child_task_id.in_(tids),
                ),
            ),
        ),
    )
    _add(
        "workflow_instances",
        "Workflow instances",
        await _count(
            session,
            select(func.count())
            .select_from(WorkflowInstance)
            .where(
                WorkflowInstance.organization_id == org_id,
                WorkflowInstance.subject_type.in_(TASK_SUBJECT_ALIASES),
                WorkflowInstance.subject_id.in_(tids),
            ),
        ),
    )
    return rows


async def delete_workflow_instances_for_subjects(
    session: AsyncSession,
    org_id: uuid.UUID,
    subject_aliases: Sequence[str],
    subject_ids: Sequence[uuid.UUID],
) -> None:
    if not subject_ids:
        return
    instance_ids = (
        await session.execute(
            select(WorkflowInstance.id).where(
                WorkflowInstance.organization_id == org_id,
                WorkflowInstance.subject_type.in_(subject_aliases),
                WorkflowInstance.subject_id.in_(subject_ids),
            )
        )
    ).scalars().all()
    if not instance_ids:
        return
    await session.execute(delete(TransitionLog).where(TransitionLog.instance_id.in_(instance_ids)))
    await session.execute(delete(ActionExecution).where(ActionExecution.instance_id.in_(instance_ids)))
    await session.execute(delete(PendingSignal).where(PendingSignal.instance_id.in_(instance_ids)))
    await session.execute(delete(StageRun).where(StageRun.instance_id.in_(instance_ids)))
    await session.execute(delete(WorkflowInstance).where(WorkflowInstance.id.in_(instance_ids)))


async def delete_tasks_locally(
    session: AsyncSession,
    org_id: uuid.UUID,
    task_ids: Sequence[uuid.UUID],
) -> None:
    if not task_ids:
        return
    await delete_workflow_instances_for_subjects(session, org_id, TASK_SUBJECT_ALIASES, task_ids)

    handover_ids = (
        await session.execute(
            select(Handover.id).where(
                Handover.organization_id == org_id,
                or_(
                    and_(Handover.subject_type.in_(TASK_SUBJECT_ALIASES), Handover.subject_id.in_(task_ids)),
                    Handover.child_task_id.in_(task_ids),
                ),
            )
        )
    ).scalars().all()
    if handover_ids:
        await session.execute(
            update(Handover)
            .where(Handover.parent_handover_id.in_(handover_ids))
            .values(parent_handover_id=None)
        )
        await session.execute(delete(Handover).where(Handover.id.in_(handover_ids)))

    await session.execute(
        delete(TaskDependency).where(
            or_(TaskDependency.task_id.in_(task_ids), TaskDependency.depends_on_task_id.in_(task_ids))
        )
    )
    await session.execute(delete(ChecklistItem).where(ChecklistItem.task_id.in_(task_ids)))
    await session.execute(delete(TaskWatcher).where(TaskWatcher.task_id.in_(task_ids)))
    await session.execute(delete(TaskAssignment).where(TaskAssignment.task_id.in_(task_ids)))
    await session.execute(delete(TimeEntry).where(TimeEntry.task_id.in_(task_ids)))
    await session.execute(delete(TaskReview).where(TaskReview.task_id.in_(task_ids)))
    await session.execute(delete(TaskComment).where(TaskComment.task_id.in_(task_ids)))
    await session.execute(delete(TaskStatusHistory).where(TaskStatusHistory.task_id.in_(task_ids)))
    await session.execute(delete(TaskEdit).where(TaskEdit.task_id.in_(task_ids)))
    await session.execute(delete(SlaAlert).where(SlaAlert.task_id.in_(task_ids)))
    await session.execute(delete(BoardModuleTask).where(BoardModuleTask.task_id.in_(task_ids)))

    await session.execute(
        update(Task).where(Task.parent_task_id.in_(task_ids)).values(parent_task_id=None)
    )
    await session.execute(delete(Task).where(Task.organization_id == org_id, Task.id.in_(task_ids)))


def merge_impact_rows(local: Sequence[ImpactRow], remote: Sequence[ImpactRow]) -> list[ImpactRow]:
    totals: dict[tuple[str, str], int] = {}
    for row in [*local, *remote]:
        if row.count > 0:
            key = (row.kind, row.label)
            totals[key] = totals.get(key, 0) + row.count
    return [ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in totals.items()]


async def task_deletion_impact(
    session: AsyncSession,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> DeletionImpact:
    task = await load_task_or_404(session, org_id, task_id)
    scope = await collect_task_tree(session, org_id, [task.id])
    local_rows = await local_task_impact_rows(session, org_id, scope)
    remote = await cleanup.get_impacts_for_subjects(org_id, [("task", tid) for tid in scope.all_task_ids])
    deletes = merge_impact_rows(local_rows, remote.deletes)
    if remote.had_unavailable:
        deletes.append(UNKNOWN_IMPACT_ROW)
    return DeletionImpact(
        subject_type="task",
        subject_id=task.id,
        name=task.title,
        can_delete=True,
        blockers=[],
        deletes=deletes,
        unlinks=remote.unlinks,
    )


async def delete_task(
    session: AsyncSession,
    actor: Actor,
    task_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> None:
    org_id = actor.organization_id
    task = await load_task_or_404(session, org_id, task_id)
    scope = await collect_task_tree(session, org_id, [task.id])
    local_rows = await local_task_impact_rows(session, org_id, scope)

    await cleanup.delete_subjects(org_id, [("task", tid) for tid in scope.all_task_ids])
    await delete_tasks_locally(session, org_id, scope.all_task_ids)
    await session.commit()

    audit_client.record(
        org_id,
        category="data",
        event_type="task.deleted",
        action="delete",
        subject_type="task",
        subject_id=task.id,
        subject_label=task.title,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[(row.kind, row.count, 0) for row in local_rows],
    )
