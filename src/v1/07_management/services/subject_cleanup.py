"""Internal subject impact & cleanup for Management (meetings, goals/budgets, resources, actions)."""

import uuid

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.meeting import Meeting, MeetingActionItem
from models.performance import CorrectiveAction, KPIMeasurement
from models.planning import Budget, Initiative
from models.resource import Allocation, AllocationHistory, ResourceRequirement

SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "task": ("delivery.task", "task.task", "task"),
    "work_unit": ("delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project"),
    "lead": ("revenue.lead", "commercial.lead", "lead"),
    "client": ("revenue.client", "revenue.customer", "commercial.client", "commercial.customer", "client", "customer"),
}
_ALIAS_TO_KIND: dict[str, str] = {
    alias: kind for kind, aliases in SUBJECT_ALIASES.items() for alias in aliases
}


def resolve_kind_and_aliases(subject_type: str) -> tuple[str | None, tuple[str, ...]]:
    key = subject_type.strip().lower()
    kind = _ALIAS_TO_KIND.get(key)
    aliases = SUBJECT_ALIASES[kind] if kind else (subject_type,)
    return kind, aliases


async def _count(session: AsyncSession, stmt) -> int:
    return int((await session.execute(stmt)).scalar_one() or 0)


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> dict[str, list[dict]]:
    kind, aliases = resolve_kind_and_aliases(subject_type)
    deletes: list[dict] = []
    unlinks: list[dict] = []

    req_count = await _count(
        session,
        select(func.count())
        .select_from(ResourceRequirement)
        .where(
            ResourceRequirement.organization_id == organization_id,
            ResourceRequirement.subject_type.in_(aliases),
            ResourceRequirement.subject_id == subject_id,
        ),
    )
    if req_count > 0:
        deletes.append({"kind": "resource_requirements", "label": "Resource requirements", "count": req_count})

    alloc_count = await _count(
        session,
        select(func.count())
        .select_from(Allocation)
        .where(
            Allocation.organization_id == organization_id,
            Allocation.subject_type.in_(aliases),
            Allocation.subject_id == subject_id,
        ),
    )
    if alloc_count > 0:
        deletes.append({"kind": "allocations", "label": "Resource allocations", "count": alloc_count})

    meeting_related = and_(Meeting.related_type.in_(aliases), Meeting.related_id == subject_id)
    meeting_cond = or_(Meeting.client_id == subject_id, meeting_related) if kind == "client" else meeting_related
    meeting_count = await _count(
        session,
        select(func.count(func.distinct(Meeting.id))).where(
            Meeting.organization_id == organization_id,
            meeting_cond,
        ),
    )
    if meeting_count > 0:
        unlinks.append({"kind": "meetings", "label": "Meetings", "count": meeting_count})

    if kind == "client":
        kpi_count = await _count(
            session,
            select(func.count())
            .select_from(KPIMeasurement)
            .where(KPIMeasurement.organization_id == organization_id, KPIMeasurement.client_id == subject_id),
        )
        if kpi_count > 0:
            unlinks.append({"kind": "kpi_measurements", "label": "KPI measurements", "count": kpi_count})

    elif kind == "work_unit":
        init_count = await _count(
            session,
            select(func.count())
            .select_from(Initiative)
            .where(Initiative.organization_id == organization_id, Initiative.linked_work_unit_id == subject_id),
        )
        if init_count > 0:
            unlinks.append({"kind": "initiatives", "label": "Initiatives", "count": init_count})

        budget_count = await _count(
            session,
            select(func.count())
            .select_from(Budget)
            .where(Budget.organization_id == organization_id, Budget.linked_work_unit_id == subject_id),
        )
        if budget_count > 0:
            unlinks.append({"kind": "budgets", "label": "Budgets", "count": budget_count})

    elif kind == "task":
        action_item_count = await _count(
            session,
            select(func.count())
            .select_from(MeetingActionItem)
            .where(
                MeetingActionItem.organization_id == organization_id,
                MeetingActionItem.delivery_task_id == subject_id,
            ),
        )
        if action_item_count > 0:
            unlinks.append({"kind": "action_items", "label": "Meeting action items", "count": action_item_count})

        ca_count = await _count(
            session,
            select(func.count())
            .select_from(CorrectiveAction)
            .where(CorrectiveAction.organization_id == organization_id, CorrectiveAction.task_id == subject_id),
        )
        if ca_count > 0:
            unlinks.append({"kind": "corrective_actions", "label": "Corrective actions", "count": ca_count})

    return {"deletes": deletes, "unlinks": unlinks}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> None:
    kind, aliases = resolve_kind_and_aliases(subject_type)

    alloc_ids = (
        await session.execute(
            select(Allocation.id).where(
                Allocation.organization_id == organization_id,
                Allocation.subject_type.in_(aliases),
                Allocation.subject_id == subject_id,
            )
        )
    ).scalars().all()
    if alloc_ids:
        await session.execute(delete(AllocationHistory).where(AllocationHistory.allocation_id.in_(alloc_ids)))
        await session.execute(delete(Allocation).where(Allocation.id.in_(alloc_ids)))

    await session.execute(
        delete(ResourceRequirement).where(
            ResourceRequirement.organization_id == organization_id,
            ResourceRequirement.subject_type.in_(aliases),
            ResourceRequirement.subject_id == subject_id,
        )
    )

    if kind == "client":
        await session.execute(
            update(Meeting)
            .where(Meeting.organization_id == organization_id, Meeting.client_id == subject_id)
            .values(client_id=None)
        )
        await session.execute(
            update(KPIMeasurement)
            .where(KPIMeasurement.organization_id == organization_id, KPIMeasurement.client_id == subject_id)
            .values(client_id=None)
        )

    await session.execute(
        update(Meeting)
        .where(
            Meeting.organization_id == organization_id,
            Meeting.related_type.in_(aliases),
            Meeting.related_id == subject_id,
        )
        .values(related_type=None, related_id=None)
    )

    if kind == "work_unit":
        await session.execute(
            update(Initiative)
            .where(Initiative.organization_id == organization_id, Initiative.linked_work_unit_id == subject_id)
            .values(linked_work_unit_id=None)
        )
        await session.execute(
            update(Budget)
            .where(Budget.organization_id == organization_id, Budget.linked_work_unit_id == subject_id)
            .values(linked_work_unit_id=None)
        )

    elif kind == "task":
        await session.execute(
            update(MeetingActionItem)
            .where(
                MeetingActionItem.organization_id == organization_id,
                MeetingActionItem.delivery_task_id == subject_id,
            )
            .values(delivery_task_id=None, task_sync="none")
        )
        await session.execute(
            update(CorrectiveAction)
            .where(CorrectiveAction.organization_id == organization_id, CorrectiveAction.task_id == subject_id)
            .values(task_id=None)
        )
