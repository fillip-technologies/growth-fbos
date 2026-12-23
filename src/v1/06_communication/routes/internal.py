from typing import Optional
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response, status

import services.mail_service as mail_service
import services.notification_service as service
import services.subject_cleanup as subject_cleanup
import services.webhook_service as webhook_service
from dependencies import DatabaseSession, Identity, verify_internal_caller
from schemas.emails import EmailCreate, EmailSender, EmailSent
from schemas.notifications import NotificationCreate, NotificationCreated

# Service-to-service endpoints. Mounted outside the public /api/communication/v1 prefix,
# so neither the gateway nor the consoles' proxies expose them to browsers.
router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.post("/notifications", response_model=NotificationCreated, status_code=status.HTTP_201_CREATED)
async def create_notification(
    payload: NotificationCreate,
    session: DatabaseSession,
    identity: Identity,
    response: Response,
    background: BackgroundTasks,
) -> NotificationCreated:
    """
    Raise a notification: the organization's setting for the event decides which channels it goes out on
    (in-app inbox items now, email, SMS, WhatsApp and webhook deliveries by the channel worker).

    Webhook subscribers (`/webhook-subscriptions`) are told after the answer even when an admin has
    switched the event off or chosen no channel: a subscription is its own opt-in, separate from the settings table.
    """
    result, created = await service.create_notification(session, payload, identity)
    if not created:
        response.status_code = status.HTTP_200_OK
        return result
    targets = await webhook_service.subscribed_targets(session, payload.organization_id, payload.event_type)
    await session.commit()
    if targets:
        background.add_task(
            webhook_service.send_event, targets, payload.event_type, service.webhook_payload(payload, result.id)
        )
    return result


@router.get("/email-sender", response_model=EmailSender)
async def get_email_sender(
    session: DatabaseSession,
    organization_id: Optional[uuid.UUID] = Query(None),
    user_id: Optional[uuid.UUID] = Query(None),
    can_use_any: bool = Query(False),
) -> EmailSender:
    """The address emails go out from, usable accounts for the caller, and whether sending is set up."""
    return await mail_service.sender(
        session=session,
        organization_id=organization_id,
        user_id=user_id,
        can_use_any=can_use_any,
    )


@router.post("/emails", response_model=EmailSent, status_code=status.HTTP_201_CREATED)
async def send_email(payload: EmailCreate, session: DatabaseSession) -> EmailSent:
    """Send one email now. Answers only once the mail server has accepted it."""
    return await mail_service.send_email(payload, session=session)


@router.get("/subjects/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_notifications(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
