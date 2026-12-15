"""Internal subject impact & cleanup for Control (approvals and SLA records)."""

from typing import Optional
import uuid

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.request import ApprovalRequest, ApprovalStep, ApprovalStepAssignee
from models.sla import SlaEscalation, SlaException, SlaInstance

SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "task": ("delivery.task", "task.task", "task"),
    "work_unit": ("delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project"),
    "lead": ("revenue.lead", "commercial.lead", "lead"),
    "client": ("revenue.client", "revenue.customer", "commercial.client", "commercial.customer", "client", "customer"),
}
_ALIAS_TO_GROUP: dict[str, tuple[str, ...]] = {
    alias: group for group in SUBJECT_ALIASES.values() for alias in group
}


def resolve_aliases(subject_type: str) -> tuple[str, ...]:
    key = subject_type.strip().lower()
    return _ALIAS_TO_GROUP.get(key, (subject_type,))


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> dict[str, list[dict]]:
    aliases = resolve_aliases(subject_type)
    req_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(ApprovalRequest)
                .where(
                    ApprovalRequest.organization_id == organization_id,
                    ApprovalRequest.subject_type.in_(aliases),
                    ApprovalRequest.subject_id == subject_id,
                )
            )
        ).scalar_one()
        or 0
    )
    sla_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(SlaInstance)
                .where(
                    SlaInstance.organization_id == organization_id,
                    SlaInstance.subject_type.in_(aliases),
                    SlaInstance.subject_id == subject_id,
                )
            )
        ).scalar_one()
        or 0
    )
    deletes: list[dict] = []
    if req_count > 0:
        deletes.append({"kind": "approval_requests", "label": "Approval requests", "count": req_count})
    if sla_count > 0:
        deletes.append({"kind": "sla_instances", "label": "Time-limit records", "count": sla_count})
    return {"deletes": deletes, "unlinks": []}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> None:
    aliases = resolve_aliases(subject_type)

    request_ids = (
        await session.execute(
            select(ApprovalRequest.id).where(
                ApprovalRequest.organization_id == organization_id,
                ApprovalRequest.subject_type.in_(aliases),
                ApprovalRequest.subject_id == subject_id,
            )
        )
    ).scalars().all()
    if request_ids:
        step_ids = (
            await session.execute(select(ApprovalStep.id).where(ApprovalStep.request_id.in_(request_ids)))
        ).scalars().all()
        if step_ids:
            await session.execute(delete(ApprovalStepAssignee).where(ApprovalStepAssignee.step_id.in_(step_ids)))
            await session.execute(delete(ApprovalStep).where(ApprovalStep.id.in_(step_ids)))
        await session.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.previous_request_id.in_(request_ids))
            .values(previous_request_id=None)
        )
        await session.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(request_ids)))

    instance_ids = (
        await session.execute(
            select(SlaInstance.id).where(
                SlaInstance.organization_id == organization_id,
                SlaInstance.subject_type.in_(aliases),
                SlaInstance.subject_id == subject_id,
            )
        )
    ).scalars().all()
    if instance_ids:
        await session.execute(delete(SlaException).where(SlaException.instance_id.in_(instance_ids)))
        await session.execute(
            delete(SlaEscalation).where(
                or_(
                    SlaEscalation.instance_id.in_(instance_ids),
                    (SlaEscalation.subject_type.in_(aliases)) & (SlaEscalation.subject_id == subject_id),
                )
            )
        )
        await session.execute(delete(SlaInstance).where(SlaInstance.id.in_(instance_ids)))
