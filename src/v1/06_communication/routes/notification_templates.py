from typing import Optional

from fastapi import APIRouter, Depends, Query, Response, status

import services.template_service as service
from dependencies import DatabaseSession, NotificationManager, OrgId, require_notification_manager
from schemas.templates import TemplateResponse, TemplateUpsert
from services.audit_client import audit_client

router = APIRouter(
    prefix="/notification-templates", tags=["notification-templates"], dependencies=[Depends(require_notification_manager)]
)

AUDIT_EVENT = "communication.notification_template.changed"


def _audit(org_id, actor, event_type: str, channel_type: str, action: str, old, new) -> None:
    audit_client.record(
        org_id,
        category="notification_settings",
        event_type=AUDIT_EVENT,
        action=action,
        subject_type="communication.notification_template",
        subject_label=f"{event_type} / {channel_type}",
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=[
            ("subject", old.subject if old else None, new.subject if new else None),
            ("body", old.body if old else None, new.body if new else None),
            ("provider_template_id", old.provider_template_id if old else None, new.provider_template_id if new else None),
            ("values", old.values if old else None, new.values if new else None),
        ],
    )


@router.get("", response_model=list[TemplateResponse])
async def list_notification_templates(
    session: DatabaseSession, org_id: OrgId, event_type: Optional[str] = Query(None, max_length=100)
) -> list[TemplateResponse]:
    """The organization's own templates (an event with none uses its title and body)."""
    return await service.list_templates(session, org_id, event_type)


@router.put("/{event_type}/{channel_type}", response_model=TemplateResponse)
async def put_notification_template(
    event_type: str, channel_type: str, payload: TemplateUpsert, session: DatabaseSession, org_id: OrgId,
    actor: NotificationManager,
) -> TemplateResponse:
    """Write the words for one event on one channel. Only the event's own variables may be used."""
    new, old = await service.save_template(session, org_id, event_type, channel_type, payload)
    await session.commit()
    _audit(org_id, actor, event_type, channel_type, "update" if old else "create", old, new)
    return new


@router.delete("/{event_type}/{channel_type}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_notification_template(
    event_type: str, channel_type: str, session: DatabaseSession, org_id: OrgId, actor: NotificationManager
) -> Response:
    """Go back to the default words."""
    old = await service.delete_template(session, org_id, event_type, channel_type)
    await session.commit()
    _audit(org_id, actor, event_type, channel_type, "delete", old, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
