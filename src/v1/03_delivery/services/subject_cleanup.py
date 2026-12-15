"""
Internal subject impact & cleanup for Delivery (when Revenue deletes a customer or lead).

Collects the customer's work units and tasks (plus tasks linked directly to the client or lead),
cascades cleanup to sibling services (excluding Revenue so we never loop back), and removes or
unlinks Delivery rows cleanly.
"""

from dataclasses import dataclass
import uuid

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.support import SupportTicket
from models.task import Task
from models.task_template import RecurringTaskRule
from models.work_unit import WorkUnit
from schemas.deletion import ImpactRow, InternalSubjectImpact
from services.subject_cleanup_client import UNKNOWN_IMPACT_ROW, SubjectCleanupClient
from services.task_deletion import (
    TaskDeletionScope,
    collect_task_tree,
    delete_tasks_locally,
    local_task_impact_rows,
    merge_impact_rows,
)
from services.work_unit_deletion import (
    WORK_UNIT_SUBJECT_ALIASES,
    WorkUnitDeletionScope,
    collect_work_unit_tree_ids,
    delete_work_units_locally,
    local_work_unit_impact_rows,
)

CLIENT_ALIASES = ("revenue.client", "revenue.customer", "commercial.client", "commercial.customer", "client", "customer")
LEAD_ALIASES = ("revenue.lead", "commercial.lead", "lead")
PEER_SERVICES_WITHOUT_REVENUE = (
    "control",
    "documents",
    "communication",
    "management",
    "assets",
    "finance",
)


def _resolve_kind(subject_type: str) -> str | None:
    key = subject_type.strip().lower()
    if key in CLIENT_ALIASES:
        return "client"
    if key in LEAD_ALIASES:
        return "lead"
    return None


@dataclass(frozen=True)
class _DeliverySubjectScope:
    kind: str
    wu_ids: tuple[uuid.UUID, ...]
    sub_wu_ids: frozenset[uuid.UUID]
    task_scope: TaskDeletionScope
    client_rule_count: int
    lead_rule_count: int
    orphan_ticket_count: int


async def _collect_scope(
    session: AsyncSession,
    org_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> _DeliverySubjectScope | None:
    kind = _resolve_kind(subject_type)
    if kind is None:
        return None

    if kind == "client":
        root_wu_ids = (
            await session.execute(
                select(WorkUnit.id).where(WorkUnit.organization_id == org_id, WorkUnit.client_id == subject_id)
            )
        ).scalars().all()
        all_wu_ids, sub_wu_ids = await collect_work_unit_tree_ids(session, org_id, root_wu_ids)

        wu_task_ids: list[uuid.UUID] = []
        if all_wu_ids:
            wu_task_ids = list(
                (
                    await session.execute(
                        select(Task.id).where(
                            Task.organization_id == org_id,
                            or_(
                                Task.work_unit_id.in_(all_wu_ids),
                                and_(Task.subject_type.in_(WORK_UNIT_SUBJECT_ALIASES), Task.subject_id.in_(all_wu_ids)),
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
        direct_task_ids = list(
            (
                await session.execute(
                    select(Task.id).where(
                        Task.organization_id == org_id,
                        Task.subject_type.in_(CLIENT_ALIASES),
                        Task.subject_id == subject_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        task_scope = await collect_task_tree(session, org_id, list(set(wu_task_ids) | set(direct_task_ids)))

        client_rule_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(RecurringTaskRule)
                    .where(
                        RecurringTaskRule.organization_id == org_id,
                        RecurringTaskRule.subject_type.in_(CLIENT_ALIASES),
                        RecurringTaskRule.subject_id == subject_id,
                    )
                )
            ).scalar_one()
            or 0
        )

        ticket_cond = (
            or_(SupportTicket.work_unit_id.is_(None), SupportTicket.work_unit_id.notin_(all_wu_ids))
            if all_wu_ids
            else True
        )
        orphan_ticket_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(SupportTicket)
                    .where(
                        SupportTicket.organization_id == org_id,
                        SupportTicket.client_id == subject_id,
                        ticket_cond,
                    )
                )
            ).scalar_one()
            or 0
        )
        return _DeliverySubjectScope(
            kind="client",
            wu_ids=tuple(all_wu_ids),
            sub_wu_ids=frozenset(sub_wu_ids),
            task_scope=task_scope,
            client_rule_count=client_rule_count,
            lead_rule_count=0,
            orphan_ticket_count=orphan_ticket_count,
        )

    # kind == "lead"
    lead_task_ids = list(
        (
            await session.execute(
                select(Task.id).where(
                    Task.organization_id == org_id,
                    Task.subject_type.in_(LEAD_ALIASES),
                    Task.subject_id == subject_id,
                )
            )
        )
        .scalars()
        .all()
    )
    task_scope = await collect_task_tree(session, org_id, lead_task_ids)
    lead_rule_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(RecurringTaskRule)
                .where(
                    RecurringTaskRule.organization_id == org_id,
                    RecurringTaskRule.subject_type.in_(LEAD_ALIASES),
                    RecurringTaskRule.subject_id == subject_id,
                )
            )
        ).scalar_one()
        or 0
    )
    return _DeliverySubjectScope(
        kind="lead",
        wu_ids=(),
        sub_wu_ids=frozenset(),
        task_scope=task_scope,
        client_rule_count=0,
        lead_rule_count=lead_rule_count,
        orphan_ticket_count=0,
    )


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> InternalSubjectImpact:
    scope = await _collect_scope(session, organization_id, subject_type, subject_id)
    if scope is None:
        return InternalSubjectImpact()

    local_deletes: list[ImpactRow] = []
    unlinks: list[ImpactRow] = []

    if scope.kind == "client":
        if scope.wu_ids:
            wu_scope = WorkUnitDeletionScope(
                root_id=scope.wu_ids[0],
                sub_work_unit_ids=scope.sub_wu_ids,
                all_work_unit_ids=scope.wu_ids,
                task_scope=scope.task_scope,
            )
            local_deletes.extend(
                await local_work_unit_impact_rows(session, organization_id, wu_scope, include_root_count=True)
            )
        elif scope.task_scope.all_task_ids:
            local_deletes.extend(
                await local_task_impact_rows(session, organization_id, scope.task_scope, include_root_count=True)
            )
        if scope.client_rule_count > 0:
            local_deletes.append(
                ImpactRow(kind="recurring_rules", label="Recurring task rules", count=scope.client_rule_count)
            )
        if scope.orphan_ticket_count > 0:
            unlinks.append(ImpactRow(kind="support_tickets", label="Support tickets", count=scope.orphan_ticket_count))
    else:
        if scope.task_scope.all_task_ids:
            local_deletes.extend(
                await local_task_impact_rows(session, organization_id, scope.task_scope, include_root_count=True)
            )
        if scope.lead_rule_count > 0:
            local_deletes.append(
                ImpactRow(kind="recurring_rules", label="Recurring task rules", count=scope.lead_rule_count)
            )

    child_subjects: list[tuple[str, uuid.UUID]] = [
        *[("work_unit", wuid) for wuid in scope.wu_ids],
        *[("task", tid) for tid in scope.task_scope.all_task_ids],
    ]
    if child_subjects:
        remote = await cleanup.get_impacts_for_subjects(
            organization_id, child_subjects, services=PEER_SERVICES_WITHOUT_REVENUE
        )
        deletes = merge_impact_rows(local_deletes, remote.deletes)
        unlinks = merge_impact_rows(unlinks, remote.unlinks)
        if remote.had_unavailable:
            deletes.append(UNKNOWN_IMPACT_ROW)
    else:
        deletes = merge_impact_rows(local_deletes, [])

    return InternalSubjectImpact(deletes=deletes, unlinks=unlinks)


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
    cleanup: SubjectCleanupClient,
) -> None:
    scope = await _collect_scope(session, organization_id, subject_type, subject_id)
    if scope is None:
        return

    child_subjects: list[tuple[str, uuid.UUID]] = [
        *[("work_unit", wuid) for wuid in scope.wu_ids],
        *[("task", tid) for tid in scope.task_scope.all_task_ids],
    ]
    if child_subjects:
        await cleanup.delete_subjects(
            organization_id, child_subjects, services=PEER_SERVICES_WITHOUT_REVENUE
        )

    aliases = CLIENT_ALIASES if scope.kind == "client" else LEAD_ALIASES
    await session.execute(
        delete(RecurringTaskRule).where(
            RecurringTaskRule.organization_id == organization_id,
            RecurringTaskRule.subject_type.in_(aliases),
            RecurringTaskRule.subject_id == subject_id,
        )
    )

    if scope.wu_ids:
        await delete_work_units_locally(session, organization_id, scope.wu_ids, scope.task_scope.all_task_ids)
    elif scope.task_scope.all_task_ids:
        await delete_tasks_locally(session, organization_id, scope.task_scope.all_task_ids)

    if scope.kind == "client":
        await session.execute(
            update(SupportTicket)
            .where(SupportTicket.organization_id == organization_id, SupportTicket.client_id == subject_id)
            .values(client_id=None)
        )
