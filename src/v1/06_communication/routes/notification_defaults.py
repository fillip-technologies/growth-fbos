from fastapi import APIRouter, Depends

import services.notification_defaults as service
from dependencies import DatabaseSession, NotificationManager, OrgId, require_notification_manager
from schemas.notification_defaults import NotificationDefaultsResponse, NotificationDefaultsUpdate
from services import audit_client as audit

# The organization's notification defaults (Channels page): client admins, or holders of
# communication.notification.manage.
router = APIRouter(
    prefix="/notification-defaults", tags=["notification-defaults"], dependencies=[Depends(require_notification_manager)]
)

AUDIT_EVENT = "communication.notification_defaults.changed"


@router.get("", response_model=NotificationDefaultsResponse)
async def get_notification_defaults(session: DatabaseSession, org_id: OrgId) -> NotificationDefaultsResponse:
    """The phone country code, and whether this server sends to outside channels at all."""
    return await service.get_defaults(session, org_id)


@router.put("", response_model=NotificationDefaultsResponse)
async def put_notification_defaults(
    payload: NotificationDefaultsUpdate, session: DatabaseSession, org_id: OrgId, actor: NotificationManager
) -> NotificationDefaultsResponse:
    before, saved = await service.save_defaults(session, org_id, actor.user_id, payload)
    await session.commit()
    if before != saved.phone_country_code:
        audit.audit_client.record(
            org_id,
            category="notification_settings",
            event_type=AUDIT_EVENT,
            action="update",
            subject_type="communication.notification_defaults",
            subject_label="Phone country code",
            actor_id=actor.user_id,
            actor_name=actor.name,
            changes=[("phone_country_code", before, saved.phone_country_code)],
            severity="info",
        )
    return saved
