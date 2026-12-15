"""Internal subject impact & cleanup for Revenue (invoices, campaigns, activities unlinking)."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity import Activity
from models.campaign import AdCampaign
from models.invoice import Invoice

SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "task": ("delivery.task", "task.task", "task"),
    "work_unit": ("delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project"),
    "lead": ("revenue.lead", "commercial.lead", "lead"),
    "client": ("revenue.client", "revenue.customer", "commercial.client", "commercial.customer", "client", "customer"),
}
_ALIAS_TO_KIND: dict[str, str] = {
    alias: kind for kind, aliases in SUBJECT_ALIASES.items() for alias in aliases
}


def resolve_kind(subject_type: str) -> str | None:
    return _ALIAS_TO_KIND.get(subject_type.strip().lower())


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> dict[str, list[dict]]:
    kind = resolve_kind(subject_type)
    unlinks: list[dict] = []

    if kind == "work_unit":
        invoice_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Invoice)
                    .where(Invoice.organization_id == organization_id, Invoice.work_unit_id == subject_id)
                )
            ).scalar_one()
            or 0
        )
        if invoice_count > 0:
            unlinks.append({"kind": "invoices", "label": "Invoices", "count": invoice_count})

        campaign_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(AdCampaign)
                    .where(AdCampaign.organization_id == organization_id, AdCampaign.project_id == subject_id)
                )
            ).scalar_one()
            or 0
        )
        if campaign_count > 0:
            unlinks.append({"kind": "campaigns", "label": "Ad campaigns", "count": campaign_count})

    elif kind == "task":
        activity_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Activity)
                    .where(
                        Activity.organization_id == organization_id,
                        Activity.source_type.in_(SUBJECT_ALIASES["task"]),
                        Activity.source_id == subject_id,
                    )
                )
            ).scalar_one()
            or 0
        )
        if activity_count > 0:
            unlinks.append({"kind": "activities", "label": "Customer timeline activities", "count": activity_count})

    return {"deletes": [], "unlinks": unlinks}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> None:
    kind = resolve_kind(subject_type)

    if kind == "work_unit":
        await session.execute(
            update(Invoice)
            .where(Invoice.organization_id == organization_id, Invoice.work_unit_id == subject_id)
            .values(work_unit_id=None)
        )
        await session.execute(
            update(AdCampaign)
            .where(AdCampaign.organization_id == organization_id, AdCampaign.project_id == subject_id)
            .values(project_id=None)
        )
    elif kind == "task":
        await session.execute(
            update(Activity)
            .where(
                Activity.organization_id == organization_id,
                Activity.source_type.in_(SUBJECT_ALIASES["task"]),
                Activity.source_id == subject_id,
            )
            .values(source_type=None, source_id=None)
        )
