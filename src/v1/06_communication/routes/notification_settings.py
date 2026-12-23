from fastapi import APIRouter, Depends

import services.notification_settings as service
from dependencies import DatabaseSession, NotificationManager, OrgId, require_notification_manager
from schemas.notification_settings import (
    NotificationSettingBulkItem,
    NotificationSettingResponse,
    NotificationSettingsBulkUpdate,
    NotificationSettingsResponse,
    NotificationSettingUpdate,
)
from services.audit_client import audit_client

# Organization-wide settings: client admins, or holders of communication.notification.manage.
router = APIRouter(
    prefix="/notification-settings", tags=["notification-settings"], dependencies=[Depends(require_notification_manager)]
)

AUDIT_EVENT = "communication.notification_setting.changed"


def _audit(org_id, actor, saved: list) -> None:
    """After the commit: one audit entry for each event whose setting really changed."""
    for old, new in saved:
        changes = service.changes_between(old, new)
        if not changes:
            continue
        audit_client.record(
            org_id,
            category="notification_settings",
            event_type=AUDIT_EVENT,
            action="update",
            subject_type="communication.notification_setting",
            subject_label=new.event_type,
            actor_id=actor.user_id,
            actor_name=actor.name,
            changes=changes,
            severity="warning" if old.locked != new.locked or (old.enabled and not new.enabled) else "info",
        )


@router.get("", response_model=NotificationSettingsResponse)
async def list_notification_settings(session: DatabaseSession, org_id: OrgId) -> NotificationSettingsResponse:
    """Every catalog event with this organization's setting (or the default)."""
    return await service.list_settings(session, org_id)


@router.put("/{event_type}", response_model=NotificationSettingResponse)
async def put_notification_setting(
    event_type: str,
    payload: NotificationSettingUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: NotificationManager,
) -> NotificationSettingResponse:
    """Save one event's setting."""
    item = NotificationSettingBulkItem(event_type=event_type, **payload.model_dump())
    saved = await service.save_settings(session, org_id, actor.user_id, [item])
    await session.commit()
    _audit(org_id, actor, saved)
    return service.to_response(saved[0][1])


@router.put("", response_model=NotificationSettingsResponse)
async def put_notification_settings(
    payload: NotificationSettingsBulkUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: NotificationManager,
) -> NotificationSettingsResponse:
    """Save several events at once: all or none."""
    saved = await service.save_settings(session, org_id, actor.user_id, payload.items)
    await session.commit()
    _audit(org_id, actor, saved)
    return await service.list_settings(session, org_id)
