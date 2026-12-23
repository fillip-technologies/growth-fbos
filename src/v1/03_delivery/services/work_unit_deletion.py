"""
Client-admin deletion for projects / work units (DEL-3): impact preview and permanent cascade.

Collects the work unit, its recursive sub-projects/workstreams, and all tasks belonging to them,
checks Revenue for blocking invoices (D2), runs peer service cleanups before touching local data
(failing closed with 503), then deletes tasks, QA/dev/support records, workflow instances,
handovers, project children, and work units in one transaction.
"""

from collections.abc import Sequence
from dataclasses import dataclass
import uuid

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import DeleteBlockedError, DeleteIncompleteError, WorkUnitNotFoundError
from models.board import Board, BoardColumn, BoardModule, BoardModuleTask
from models.control_register import ChangeRequest, Closure, Issue, Risk
from models.delivery import Deliverable, Milestone, Phase, WorkDependency, WorkPackage
from models.financial import CostEntry, WorkBudget
from models.project_import import ProjectImportRow
from models.qa import QaDefect, QaReleaseSignoff, QaTestCase, QaTestRun, QaTestRunResult
from models.software_dev import DevRelease, DevRequirement, DevSprint
from models.knowledge import KbTicketLink
from models.support import SupportTicket, SupportTicketComment
from models.task import Task
from models.team_cost import WorkUnitTeamCost
from models.task_assignment import Handover
from models.stakeholder_lesson import WorkUnitLesson, WorkUnitStakeholder
from models.task_template import RecurringTaskRule
from models.work_unit import WorkUnit, WorkUnitMember, WorkUnitPeriod, WorkUnitService
from models.work_unit_tracking import Baseline, ProgressSnapshot, StatusHistory
from models.workflow_instance import WorkflowInstance
from schemas.deletion import Blocker, DeletionImpact, ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor
from services.subject_cleanup_client import UNKNOWN_IMPACT_ROW, SubjectCleanupClient
from services.task_deletion import (
    TaskDeletionScope,
    collect_task_tree,
    delete_tasks_locally,
    delete_workflow_instances_for_subjects,
    local_task_impact_rows,
    merge_impact_rows,
)

WORK_UNIT_SUBJECT_ALIASES = ("delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project")


@dataclass(frozen=True)
class WorkUnitDeletionScope:
    root_id: uuid.UUID
    sub_work_unit_ids: frozenset[uuid.UUID]
    all_work_unit_ids: tuple[uuid.UUID, ...]
    task_scope: TaskDeletionScope


async def load_work_unit_or_404(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> WorkUnit:
    row = (
        await session.execute(
            select(WorkUnit).where(WorkUnit.id == work_unit_id, WorkUnit.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise WorkUnitNotFoundError(str(work_unit_id))
    return row


async def collect_work_unit_tree_ids(
    session: AsyncSession,
    org_id: uuid.UUID,
    root_ids: Sequence[uuid.UUID],
) -> tuple[list[uuid.UUID], set[uuid.UUID]]:
    """Collect root work_unit IDs plus all recursive child work_units."""
    roots = set(root_ids)
    if not roots:
        return [], set()

    seen = set(roots)
    children: set[uuid.UUID] = set()
    frontier = set(roots)
    while frontier:
        rows = (
            await session.execute(
                select(WorkUnit.id).where(
                    WorkUnit.organization_id == org_id,
                    WorkUnit.parent_work_unit_id.in_(frontier),
                )
            )
        ).scalars().all()
        next_frontier: set[uuid.UUID] = set()
        for cid in rows:
            if cid not in seen:
                seen.add(cid)
                children.add(cid)
                next_frontier.add(cid)
        frontier = next_frontier
    return list(seen), children


async def collect_work_unit_scope(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit_id: uuid.UUID,
) -> WorkUnitDeletionScope:
    all_wu_ids, sub_wu_ids = await collect_work_unit_tree_ids(session, org_id, [work_unit_id])
    root_task_ids = (
        await session.execute(
            select(Task.id).where(
                Task.organization_id == org_id,
                or_(
                    Task.work_unit_id.in_(all_wu_ids),
                    and_(Task.subject_type.in_(WORK_UNIT_SUBJECT_ALIASES), Task.subject_id.in_(all_wu_ids)),
                ),
            )
        )
    ).scalars().all()
    task_scope = await collect_task_tree(session, org_id, root_task_ids)
    return WorkUnitDeletionScope(
        root_id=work_unit_id,
        sub_work_unit_ids=frozenset(sub_wu_ids),
        all_work_unit_ids=tuple(all_wu_ids),
        task_scope=task_scope,
    )


async def _count(session: AsyncSession, stmt) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def local_work_unit_impact_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    scope: WorkUnitDeletionScope,
    *,
    include_root_count: bool = False,
) -> list[ImpactRow]:
    wu_ids = scope.all_work_unit_ids
    rows: list[ImpactRow] = []

    def _add(kind: str, label: str, count: int) -> None:
        if count > 0:
            rows.append(ImpactRow(kind=kind, label=label, count=count))

    if include_root_count:
        _add("work_units", "Projects", len(wu_ids))
    else:
        _add("sub_projects", "Sub-projects", len(scope.sub_work_unit_ids))

    task_rows = await local_task_impact_rows(
        session, org_id, scope.task_scope, include_root_count=True
    )
    rows.extend(task_rows)

    _add(
        "milestones",
        "Milestones",
        await _count(session, select(func.count()).select_from(Milestone).where(Milestone.work_unit_id.in_(wu_ids))),
    )
    _add(
        "phases",
        "Phases",
        await _count(session, select(func.count()).select_from(Phase).where(Phase.work_unit_id.in_(wu_ids))),
    )
    _add(
        "work_packages",
        "Work packages",
        await _count(session, select(func.count()).select_from(WorkPackage).where(WorkPackage.work_unit_id.in_(wu_ids))),
    )
    _add(
        "boards",
        "Boards",
        await _count(session, select(func.count()).select_from(Board).where(Board.work_unit_id.in_(wu_ids))),
    )
    _add(
        "members",
        "Project members",
        await _count(
            session, select(func.count()).select_from(WorkUnitMember).where(WorkUnitMember.work_unit_id.in_(wu_ids))
        ),
    )
    _add(
        "team_costs",
        "Team cost entries",
        await _count(
            session, select(func.count()).select_from(WorkUnitTeamCost).where(WorkUnitTeamCost.work_unit_id.in_(wu_ids))
        ),
    )
    _add(
        "risks",
        "Risks",
        await _count(session, select(func.count()).select_from(Risk).where(Risk.work_unit_id.in_(wu_ids))),
    )
    _add(
        "issues",
        "Issues",
        await _count(session, select(func.count()).select_from(Issue).where(Issue.work_unit_id.in_(wu_ids))),
    )
    _add(
        "change_requests",
        "Change requests",
        await _count(
            session, select(func.count()).select_from(ChangeRequest).where(ChangeRequest.work_unit_id.in_(wu_ids))
        ),
    )
    _add(
        "stakeholders",
        "Stakeholders",
        await _count(
            session,
            select(func.count()).select_from(WorkUnitStakeholder).where(WorkUnitStakeholder.work_unit_id.in_(wu_ids)),
        ),
    )
    _add(
        "lessons",
        "Lessons learned",
        await _count(
            session, select(func.count()).select_from(WorkUnitLesson).where(WorkUnitLesson.work_unit_id.in_(wu_ids))
        ),
    )
    _add(
        "cost_entries",
        "Cost entries",
        await _count(session, select(func.count()).select_from(CostEntry).where(CostEntry.work_unit_id.in_(wu_ids))),
    )
    _add(
        "recurring_rules",
        "Recurring task rules",
        await _count(
            session,
            select(func.count())
            .select_from(RecurringTaskRule)
            .where(
                RecurringTaskRule.organization_id == org_id,
                RecurringTaskRule.subject_type.in_(WORK_UNIT_SUBJECT_ALIASES),
                RecurringTaskRule.subject_id.in_(wu_ids),
            ),
        ),
    )

    qa_count = (
        await _count(
            session,
            select(func.count())
            .select_from(QaTestCase)
            .where(QaTestCase.organization_id == org_id, QaTestCase.work_unit_id.in_(wu_ids)),
        )
        + await _count(
            session,
            select(func.count())
            .select_from(QaTestRun)
            .where(QaTestRun.organization_id == org_id, QaTestRun.work_unit_id.in_(wu_ids)),
        )
        + await _count(
            session,
            select(func.count())
            .select_from(QaDefect)
            .where(QaDefect.organization_id == org_id, QaDefect.work_unit_id.in_(wu_ids)),
        )
    )
    _add("qa_items", "QA items", qa_count)

    dev_count = (
        await _count(
            session,
            select(func.count())
            .select_from(DevSprint)
            .where(DevSprint.organization_id == org_id, DevSprint.work_unit_id.in_(wu_ids)),
        )
        + await _count(
            session,
            select(func.count())
            .select_from(DevRequirement)
            .where(DevRequirement.organization_id == org_id, DevRequirement.work_unit_id.in_(wu_ids)),
        )
        + await _count(
            session,
            select(func.count())
            .select_from(DevRelease)
            .where(DevRelease.organization_id == org_id, DevRelease.work_unit_id.in_(wu_ids)),
        )
    )
    _add("dev_items", "Engineering items", dev_count)

    _add(
        "support_tickets",
        "Support tickets",
        await _count(
            session,
            select(func.count())
            .select_from(SupportTicket)
            .where(SupportTicket.organization_id == org_id, SupportTicket.work_unit_id.in_(wu_ids)),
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
                WorkflowInstance.subject_type.in_(WORK_UNIT_SUBJECT_ALIASES),
                WorkflowInstance.subject_id.in_(wu_ids),
            ),
        ),
    )
    return merge_impact_rows(rows, [])


async def _delete_qa_dev_support_for_work_units(
    session: AsyncSession,
    org_id: uuid.UUID,
    wu_ids: Sequence[uuid.UUID],
) -> None:
    defect_ids = (
        await session.execute(
            select(QaDefect.id).where(QaDefect.organization_id == org_id, QaDefect.work_unit_id.in_(wu_ids))
        )
    ).scalars().all()
    test_run_ids = (
        await session.execute(
            select(QaTestRun.id).where(QaTestRun.organization_id == org_id, QaTestRun.work_unit_id.in_(wu_ids))
        )
    ).scalars().all()
    test_case_ids = (
        await session.execute(
            select(QaTestCase.id).where(QaTestCase.organization_id == org_id, QaTestCase.work_unit_id.in_(wu_ids))
        )
    ).scalars().all()
    release_ids = (
        await session.execute(
            select(DevRelease.id).where(DevRelease.organization_id == org_id, DevRelease.work_unit_id.in_(wu_ids))
        )
    ).scalars().all()
    requirement_ids = (
        await session.execute(
            select(DevRequirement.id).where(
                DevRequirement.organization_id == org_id, DevRequirement.work_unit_id.in_(wu_ids)
            )
        )
    ).scalars().all()
    sprint_ids = (
        await session.execute(
            select(DevSprint.id).where(DevSprint.organization_id == org_id, DevSprint.work_unit_id.in_(wu_ids))
        )
    ).scalars().all()
    ticket_ids = (
        await session.execute(
            select(SupportTicket.id).where(
                SupportTicket.organization_id == org_id, SupportTicket.work_unit_id.in_(wu_ids)
            )
        )
    ).scalars().all()

    if test_run_ids or test_case_ids:
        conds = []
        if test_run_ids:
            conds.append(QaTestRunResult.test_run_id.in_(test_run_ids))
        if test_case_ids:
            conds.append(QaTestRunResult.test_case_id.in_(test_case_ids))
        await session.execute(delete(QaTestRunResult).where(or_(*conds)))

    if release_ids:
        await session.execute(delete(QaReleaseSignoff).where(QaReleaseSignoff.release_id.in_(release_ids)))

    if defect_ids:
        await session.execute(delete(QaDefect).where(QaDefect.id.in_(defect_ids)))
    if test_run_ids:
        await session.execute(update(QaDefect).where(QaDefect.test_run_id.in_(test_run_ids)).values(test_run_id=None))
    if test_case_ids:
        await session.execute(update(QaDefect).where(QaDefect.test_case_id.in_(test_case_ids)).values(test_case_id=None))
    if release_ids:
        await session.execute(update(QaDefect).where(QaDefect.release_id.in_(release_ids)).values(release_id=None))
        await session.execute(update(QaTestRun).where(QaTestRun.release_id.in_(release_ids)).values(release_id=None))
    if requirement_ids:
        await session.execute(
            update(QaTestCase).where(QaTestCase.requirement_id.in_(requirement_ids)).values(requirement_id=None)
        )

    if test_run_ids:
        await session.execute(delete(QaTestRun).where(QaTestRun.id.in_(test_run_ids)))
    if test_case_ids:
        await session.execute(delete(QaTestCase).where(QaTestCase.id.in_(test_case_ids)))
    if release_ids:
        await session.execute(delete(DevRelease).where(DevRelease.id.in_(release_ids)))
    if requirement_ids:
        await session.execute(delete(DevRequirement).where(DevRequirement.id.in_(requirement_ids)))
    if sprint_ids:
        await session.execute(
            update(DevRelease).where(DevRelease.sprint_id.in_(sprint_ids)).values(sprint_id=None)
        )
        await session.execute(
            update(DevRequirement).where(DevRequirement.sprint_id.in_(sprint_ids)).values(sprint_id=None)
        )
        await session.execute(delete(DevSprint).where(DevSprint.id.in_(sprint_ids)))

    if ticket_ids:
        await session.execute(delete(KbTicketLink).where(KbTicketLink.ticket_id.in_(ticket_ids)))
        await session.execute(delete(SupportTicketComment).where(SupportTicketComment.ticket_id.in_(ticket_ids)))
        await session.execute(delete(SupportTicket).where(SupportTicket.id.in_(ticket_ids)))


async def delete_work_units_locally(
    session: AsyncSession,
    org_id: uuid.UUID,
    wu_ids: Sequence[uuid.UUID],
    task_ids: Sequence[uuid.UUID],
) -> None:
    if not wu_ids:
        return

    # 1. Tasks first (and clear recurring rules tied to these work units).
    await delete_tasks_locally(session, org_id, task_ids)

    rule_ids = (
        await session.execute(
            select(RecurringTaskRule.id).where(
                RecurringTaskRule.organization_id == org_id,
                RecurringTaskRule.subject_type.in_(WORK_UNIT_SUBJECT_ALIASES),
                RecurringTaskRule.subject_id.in_(wu_ids),
            )
        )
    ).scalars().all()
    if rule_ids:
        await session.execute(update(Task).where(Task.recurring_rule_id.in_(rule_ids)).values(recurring_rule_id=None))
        await session.execute(delete(RecurringTaskRule).where(RecurringTaskRule.id.in_(rule_ids)))

    # 2. QA / Dev / Support records.
    await _delete_qa_dev_support_for_work_units(session, org_id, wu_ids)

    # 3. Workflow instances and handovers about these work units.
    await delete_workflow_instances_for_subjects(session, org_id, WORK_UNIT_SUBJECT_ALIASES, wu_ids)
    handover_ids = (
        await session.execute(
            select(Handover.id).where(
                Handover.organization_id == org_id,
                Handover.subject_type.in_(WORK_UNIT_SUBJECT_ALIASES),
                Handover.subject_id.in_(wu_ids),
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

    # 4. Boards, milestones, phases, work packages (respecting BoardModule -> BoardColumn RESTRICT).
    board_ids = (await session.execute(select(Board.id).where(Board.work_unit_id.in_(wu_ids)))).scalars().all()
    if board_ids:
        module_ids = (
            await session.execute(select(BoardModule.id).where(BoardModule.board_id.in_(board_ids)))
        ).scalars().all()
        if module_ids:
            await session.execute(delete(BoardModuleTask).where(BoardModuleTask.module_id.in_(module_ids)))
            await session.execute(delete(BoardModule).where(BoardModule.id.in_(module_ids)))
        await session.execute(
            update(Task)
            .where(Task.board_column_id.in_(select(BoardColumn.id).where(BoardColumn.board_id.in_(board_ids))))
            .values(board_column_id=None)
        )
        await session.execute(
            update(RecurringTaskRule)
            .where(
                RecurringTaskRule.board_column_id.in_(
                    select(BoardColumn.id).where(BoardColumn.board_id.in_(board_ids))
                )
            )
            .values(board_column_id=None)
        )
        await session.execute(delete(BoardColumn).where(BoardColumn.board_id.in_(board_ids)))
        await session.execute(delete(Board).where(Board.id.in_(board_ids)))

    milestone_ids = (
        await session.execute(select(Milestone.id).where(Milestone.work_unit_id.in_(wu_ids)))
    ).scalars().all()
    if milestone_ids:
        await session.execute(delete(Deliverable).where(Deliverable.milestone_id.in_(milestone_ids)))
        await session.execute(update(Task).where(Task.milestone_id.in_(milestone_ids)).values(milestone_id=None))
        await session.execute(
            update(RecurringTaskRule)
            .where(RecurringTaskRule.milestone_id.in_(milestone_ids))
            .values(milestone_id=None)
        )
        await session.execute(
            update(ProjectImportRow).where(ProjectImportRow.milestone_id.in_(milestone_ids)).values(milestone_id=None)
        )

    phase_ids = (await session.execute(select(Phase.id).where(Phase.work_unit_id.in_(wu_ids)))).scalars().all()
    package_ids = (
        await session.execute(select(WorkPackage.id).where(WorkPackage.work_unit_id.in_(wu_ids)))
    ).scalars().all()
    dep_ids = [*wu_ids, *milestone_ids, *phase_ids, *package_ids]
    if dep_ids:
        await session.execute(
            delete(WorkDependency).where(
                WorkDependency.organization_id == org_id,
                or_(
                    WorkDependency.predecessor_id.in_(dep_ids),
                    WorkDependency.successor_id.in_(dep_ids),
                ),
            )
        )

    await session.execute(delete(Milestone).where(Milestone.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkPackage).where(WorkPackage.work_unit_id.in_(wu_ids)))
    await session.execute(delete(Phase).where(Phase.work_unit_id.in_(wu_ids)))

    # 5. Remaining WorkUnit children.
    await session.execute(delete(WorkBudget).where(WorkBudget.work_unit_id.in_(wu_ids)))
    await session.execute(delete(CostEntry).where(CostEntry.work_unit_id.in_(wu_ids)))
    await session.execute(delete(Risk).where(Risk.work_unit_id.in_(wu_ids)))
    await session.execute(delete(Issue).where(Issue.work_unit_id.in_(wu_ids)))
    await session.execute(delete(ChangeRequest).where(ChangeRequest.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkUnitStakeholder).where(WorkUnitStakeholder.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkUnitLesson).where(WorkUnitLesson.work_unit_id.in_(wu_ids)))
    await session.execute(delete(Closure).where(Closure.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkUnitService).where(WorkUnitService.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkUnitMember).where(WorkUnitMember.work_unit_id.in_(wu_ids)))
    await session.execute(delete(WorkUnitTeamCost).where(WorkUnitTeamCost.work_unit_id.in_(wu_ids)))
    await session.execute(delete(Baseline).where(Baseline.work_unit_id.in_(wu_ids)))
    await session.execute(delete(ProgressSnapshot).where(ProgressSnapshot.work_unit_id.in_(wu_ids)))
    await session.execute(delete(StatusHistory).where(StatusHistory.work_unit_id.in_(wu_ids)))
    await session.execute(
        update(ProjectImportRow).where(ProjectImportRow.work_unit_id.in_(wu_ids)).values(work_unit_id=None)
    )

    # 6. Work units themselves (clear self-FK first).
    await session.execute(
        update(WorkUnit).where(WorkUnit.parent_work_unit_id.in_(wu_ids)).values(parent_work_unit_id=None)
    )
    await session.execute(delete(WorkUnit).where(WorkUnit.organization_id == org_id, WorkUnit.id.in_(wu_ids)))


# Invoices are kept by Money, the finance service (Money plan phase 2); it reports them as unlinks.
INVOICE_SERVICE = "finance"


def _extract_invoice_blockers(finance_impact) -> tuple[list[Blocker], int]:
    if finance_impact is None:
        return [], 0
    invoice_count = sum(row.count for row in finance_impact.unlinks if row.kind == "invoices" and row.count > 0)
    if invoice_count <= 0:
        return [], 0
    noun = "invoice" if invoice_count == 1 else "invoices"
    return [
        Blocker(
            code="HAS_INVOICES",
            message=f"This project has {invoice_count} {noun}. Invoices are kept for tax records.",
            count=invoice_count,
        )
    ], invoice_count


async def work_unit_deletion_impact(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> DeletionImpact:
    work_unit = await load_work_unit_or_404(session, org_id, work_unit_id)
    scope = await collect_work_unit_scope(session, org_id, work_unit.id)
    local_rows = await local_work_unit_impact_rows(session, org_id, scope)

    wu_remote = await cleanup.get_impacts_for_subjects(
        org_id, [("work_unit", wuid) for wuid in scope.all_work_unit_ids]
    )
    task_remote = await cleanup.get_impacts_for_subjects(
        org_id, [("task", tid) for tid in scope.task_scope.all_task_ids]
    )

    blockers, invoice_count = _extract_invoice_blockers(wu_remote.by_service.get(INVOICE_SERVICE))
    filtered_wu_unlinks = [
        row for row in wu_remote.unlinks if not (invoice_count > 0 and row.kind == "invoices")
    ]

    deletes = merge_impact_rows(local_rows, [*wu_remote.deletes, *task_remote.deletes])
    unlinks = merge_impact_rows(filtered_wu_unlinks, task_remote.unlinks)
    if wu_remote.had_unavailable or task_remote.had_unavailable:
        deletes.append(UNKNOWN_IMPACT_ROW)

    return DeletionImpact(
        subject_type="work_unit",
        subject_id=work_unit.id,
        name=work_unit.name,
        can_delete=not blockers,
        blockers=blockers,
        deletes=deletes,
        unlinks=unlinks,
    )


async def delete_work_unit(
    session: AsyncSession,
    actor: Actor,
    work_unit_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> None:
    org_id = actor.organization_id
    work_unit = await load_work_unit_or_404(session, org_id, work_unit_id)
    scope = await collect_work_unit_scope(session, org_id, work_unit.id)

    # Check Money for blocking invoices before deleting anything anywhere.
    invoice_check = await cleanup.get_impacts_for_subjects(
        org_id,
        [("work_unit", wuid) for wuid in scope.all_work_unit_ids],
        services=[INVOICE_SERVICE],
    )
    if INVOICE_SERVICE in invoice_check.unavailable_services:
        raise DeleteIncompleteError()
    blockers, _ = _extract_invoice_blockers(invoice_check.by_service.get(INVOICE_SERVICE))
    if blockers:
        raise DeleteBlockedError(blockers)

    local_rows = await local_work_unit_impact_rows(session, org_id, scope)

    await cleanup.delete_subjects(org_id, [("work_unit", wuid) for wuid in scope.all_work_unit_ids])
    await cleanup.delete_subjects(org_id, [("task", tid) for tid in scope.task_scope.all_task_ids])

    await delete_work_units_locally(session, org_id, scope.all_work_unit_ids, scope.task_scope.all_task_ids)
    await session.commit()

    audit_client.record(
        org_id,
        category="data",
        event_type="work_unit.deleted",
        action="delete",
        subject_type="work_unit",
        subject_id=work_unit.id,
        subject_label=work_unit.name,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[(row.kind, row.count, 0) for row in local_rows],
    )
