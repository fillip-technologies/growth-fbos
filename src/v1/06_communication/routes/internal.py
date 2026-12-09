from fastapi import APIRouter, BackgroundTasks, Depends, Response, status

import services.mail_service as mail_service
import services.notification_service as service
import services.webhook_service as webhook_service
from dependencies import DatabaseSession, verify_internal_caller
from schemas.emails import EmailCreate, EmailSender, EmailSent
from schemas.notifications import NotificationCreate, NotificationCreated

# Service-to-service endpoints. Mounted outside the public /api/communication/v1 prefix,
# so neither the gateway nor the consoles' proxies expose them to browsers.
router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.post("/notifications", response_model=NotificationCreated, status_code=status.HTTP_201_CREATED)
async def create_notification(
    payload: NotificationCreate,
    session: DatabaseSession,
    response: Response,
    background: BackgroundTasks,
) -> NotificationCreated:
    """Raise a notification: one inbox item for each recipient. Webhooks go out after the answer."""
    result, created = await service.create_notification(session, payload)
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
async def get_email_sender() -> EmailSender:
    """The address emails go out from, and whether sending is set up at all."""
    return mail_service.sender()


@router.post("/emails", response_model=EmailSent, status_code=status.HTTP_201_CREATED)
async def send_email(payload: EmailCreate) -> EmailSent:
    """Send one email now. Answers only once the mail server has accepted it."""
    return await mail_service.send_email(payload)
