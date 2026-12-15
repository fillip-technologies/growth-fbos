"""
An organization's delivery settings (models/settings.py). No row means every setting is at its
default; the first change creates it.
"""
from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError, VersionConflictError
from models.settings import DeliverySettings
from schemas.settings import (
    AutomaticTaskEventCatalogItem,
    AutomaticTaskRuleConfig,
    DeliverySettingsResponse,
    DeliverySettingsUpdate,
)
from services.automatic_tasks import (
    AUTOMATIC_TASK_CATALOG,
    merge_automatic_task_updates,
    resolve_automatic_task_settings,
)
from services.refs import user_ref
from services.versions import check_if_match


async def _settings_row(session: AsyncSession, org_id: uuid.UUID) -> Optional[DeliverySettings]:
    return await session.get(DeliverySettings, org_id)


def _auto_tasks_response(raw: Optional[dict]) -> dict[str, AutomaticTaskRuleConfig]:
    resolved = resolve_automatic_task_settings(raw)
    return {k: AutomaticTaskRuleConfig(**v) for k, v in resolved.items()}


def _catalog_items() -> list[AutomaticTaskEventCatalogItem]:
    return [AutomaticTaskEventCatalogItem(**item) for item in AUTOMATIC_TASK_CATALOG]


def _response(row: Optional[DeliverySettings]) -> DeliverySettingsResponse:
    if row is None:
        return DeliverySettingsResponse(
            team_assignment_only=False, team_visibility=False, team_alerts=False, working_hours=False,
            revenue_activities=False, billing_milestones=False, maker_checker=False, rework_to_previous=False,
            automatic_tasks=_auto_tasks_response(None),
            automatic_task_catalog=_catalog_items(),
            version=0,
        )
    return DeliverySettingsResponse(
        team_assignment_only=row.team_assignment_only,
        team_visibility=row.team_visibility,
        team_alerts=row.team_alerts,
        working_hours=row.working_hours,
        revenue_activities=row.revenue_activities,
        billing_milestones=bool(row.billing_milestones),
        maker_checker=bool(row.maker_checker),
        rework_to_previous=bool(row.rework_to_previous),
        automatic_tasks=_auto_tasks_response(row.automatic_tasks),
        automatic_task_catalog=_catalog_items(),
        version=row.version,
        updated_at=row.updated_at,
        updated_by=user_ref(row.updated_by),
    )


async def get_settings(session: AsyncSession, org_id: uuid.UUID) -> DeliverySettingsResponse:
    return _response(await _settings_row(session, org_id))


async def team_assignment_only(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and row.team_assignment_only


async def team_visibility(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and row.team_visibility


async def team_alerts(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and row.team_alerts


async def working_hours(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and row.working_hours


async def revenue_activities(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and row.revenue_activities


async def billing_milestones(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and bool(row.billing_milestones)


async def maker_checker(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and bool(row.maker_checker)


async def automatic_tasks_raw(session: AsyncSession, org_id: uuid.UUID) -> Optional[dict]:
    row = await _settings_row(session, org_id)
    return row.automatic_tasks if row is not None else None


async def rework_to_previous(session: AsyncSession, org_id: uuid.UUID) -> bool:
    row = await _settings_row(session, org_id)
    return row is not None and bool(row.rework_to_previous)


async def update_settings(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    data: DeliverySettingsUpdate,
    if_match: Optional[str],
) -> DeliverySettingsResponse:
    row = await _settings_row(session, org_id)
    current_version = row.version if row else 0
    check_if_match(if_match, current_version)

    if row is None:
        row = DeliverySettings(
            organization_id=org_id, team_assignment_only=False, team_visibility=False, team_alerts=False,
            working_hours=False, revenue_activities=False, billing_milestones=False, maker_checker=False,
            rework_to_previous=False,
        )
        session.add(row)
    if data.team_assignment_only is not None:
        row.team_assignment_only = data.team_assignment_only
    if data.team_visibility is not None:
        row.team_visibility = data.team_visibility
    if data.team_alerts is not None:
        row.team_alerts = data.team_alerts
    if data.working_hours is not None:
        row.working_hours = data.working_hours
    if data.revenue_activities is not None:
        row.revenue_activities = data.revenue_activities
    if data.billing_milestones is not None:
        row.billing_milestones = data.billing_milestones
    if data.maker_checker is not None:
        row.maker_checker = data.maker_checker
    if data.rework_to_previous is not None:
        row.rework_to_previous = data.rework_to_previous
    if data.automatic_tasks is not None:
        try:
            patches = {k: v.model_dump(exclude_unset=True) for k, v in data.automatic_tasks.items()}
            row.automatic_tasks = merge_automatic_task_updates(row.automatic_tasks, patches)
        except ValueError as exc:
            raise ValidationFailedError("automatic_tasks", str(exc)) from exc
    row.version = current_version + 1
    row.updated_by = user_id
    row.updated_at = datetime.now(timezone.utc)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Two first changes at once: the other one created the row first.
        raise VersionConflictError(current_version + 1) from exc
    return _response(row)


async def initialize_new_organization(session: AsyncSession, org_id: uuid.UUID) -> DeliverySettingsResponse:
    """
    Create initial settings for a new organization with `revenue_activities=True` (W-T3).
    Idempotent: if the organization already has settings (existing company), leaves them unchanged.
    """
    existing = await _settings_row(session, org_id)
    if existing is not None:
        return _response(existing)
    row = DeliverySettings(
        organization_id=org_id,
        team_assignment_only=False,
        team_visibility=False,
        team_alerts=False,
        working_hours=False,
        revenue_activities=True,
        billing_milestones=False,
        maker_checker=False,
        rework_to_previous=False,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        existing = await _settings_row(session, org_id)
        return _response(existing)
    return _response(row)
