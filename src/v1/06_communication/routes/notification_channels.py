import uuid

from fastapi import APIRouter, Depends, status

import services.channel_service as service
from dependencies import DatabaseSession, NotificationManager, OrgId, require_notification_manager
from schemas.channels import (
    ChannelCreate,
    ChannelResponse,
    ChannelTest,
    ChannelTestResult,
    ChannelUpdate,
)
from services import audit_client as audit

# Organization-wide setup: client admins, or holders of communication.notification.manage.
router = APIRouter(
    prefix="/notification-channels", tags=["notification-channels"], dependencies=[Depends(require_notification_manager)]
)

AUDIT_EVENT = "communication.notification_channel.changed"


def _audit(org_id, actor, channel_type: str, action: str, changes: list) -> None:
    audit.audit_client.record(
        org_id,
        category="notification_settings",
        event_type=AUDIT_EVENT,
        action=action,
        subject_type="communication.notification_channel",
        subject_label=channel_type,
        actor_id=actor.user_id,
        actor_name=actor.name,
        changes=changes,
        severity="warning",
    )


async def _response(session, org_id, channel_type: str) -> ChannelResponse:
    return next(c for c in await service.list_channels(session, org_id) if c.channel_type == channel_type)


@router.get("", response_model=list[ChannelResponse])
async def list_notification_channels(session: DatabaseSession, org_id: OrgId) -> list[ChannelResponse]:
    """Every channel and whether this organization has it set up. Credentials are never returned."""
    return await service.list_channels(session, org_id)


@router.post("", response_model=ChannelResponse, status_code=status.HTTP_201_CREATED)
async def create_notification_channel(
    payload: ChannelCreate, session: DatabaseSession, org_id: OrgId, actor: NotificationManager
) -> ChannelResponse:
    row = await service.create_channel(session, org_id, payload)
    await session.commit()
    _audit(org_id, actor, row.channel_type, "create", [("provider", None, row.provider), ("credentials", None, "set")])
    return await _response(session, org_id, row.channel_type)


@router.patch("/{channel_id}", response_model=ChannelResponse)
async def update_notification_channel(
    channel_id: uuid.UUID, payload: ChannelUpdate, session: DatabaseSession, org_id: OrgId, actor: NotificationManager
) -> ChannelResponse:
    row, changes = await service.update_channel(session, org_id, channel_id, payload)
    await session.commit()
    if changes:
        _audit(org_id, actor, row.channel_type, "update", changes)
    return await _response(session, org_id, row.channel_type)


@router.post("/{channel_id}/test", response_model=ChannelTestResult)
async def test_notification_channel(
    channel_id: uuid.UUID, payload: ChannelTest, session: DatabaseSession, org_id: OrgId
) -> ChannelTestResult:
    """Send one test message through the channel as set up."""
    return await service.send_test(session, org_id, channel_id, payload)
