"""Internal subject impact & cleanup for Assets (maintenance records & credentials unlinking)."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.asset import Asset, Credential, MaintenanceRecord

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

    if kind == "task":
        org_assets = select(Asset.id).where(Asset.organization_id == organization_id)
        maint_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(MaintenanceRecord)
                    .where(
                        MaintenanceRecord.asset_id.in_(org_assets),
                        MaintenanceRecord.task_id == subject_id,
                    )
                )
            ).scalar_one()
            or 0
        )
        if maint_count > 0:
            unlinks.append({"kind": "maintenance_records", "label": "Maintenance records", "count": maint_count})

    elif kind == "client":
        cred_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Credential)
                    .where(Credential.organization_id == organization_id, Credential.client_id == subject_id)
                )
            ).scalar_one()
            or 0
        )
        if cred_count > 0:
            unlinks.append({"kind": "credentials", "label": "Credentials", "count": cred_count})

    elif kind == "work_unit":
        cred_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Credential)
                    .where(Credential.organization_id == organization_id, Credential.work_unit_id == subject_id)
                )
            ).scalar_one()
            or 0
        )
        if cred_count > 0:
            unlinks.append({"kind": "credentials", "label": "Credentials", "count": cred_count})

    return {"deletes": [], "unlinks": unlinks}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> None:
    kind = resolve_kind(subject_type)

    if kind == "task":
        org_assets = select(Asset.id).where(Asset.organization_id == organization_id)
        await session.execute(
            update(MaintenanceRecord)
            .where(
                MaintenanceRecord.asset_id.in_(org_assets),
                MaintenanceRecord.task_id == subject_id,
            )
            .values(task_id=None)
        )
    elif kind == "client":
        await session.execute(
            update(Credential)
            .where(Credential.organization_id == organization_id, Credential.client_id == subject_id)
            .values(client_id=None)
        )
    elif kind == "work_unit":
        await session.execute(
            update(Credential)
            .where(Credential.organization_id == organization_id, Credential.work_unit_id == subject_id)
            .values(work_unit_id=None)
        )
