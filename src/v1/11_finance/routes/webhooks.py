from typing import Optional

from fastapi import APIRouter, Header, Request

from dependencies import DatabaseSession
from schemas.webhook import WebhookResponse
from services.webhook_service import WebhookService

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/razorpay", response_model=WebhookResponse)
async def razorpay_webhook_legacy(
    x_razorpay_signature: Optional[str] = Header(None, alias="X-Razorpay-Signature"),
) -> WebhookResponse:
    """Legacy unscoped Razorpay webhook URL; always refused so unsigned/unverified events are never stored."""
    await WebhookService.reject_legacy_razorpay_webhook(x_razorpay_signature)
    raise AssertionError("unreachable")


@router.post("/razorpay/{company_key}", response_model=WebhookResponse)
async def razorpay_webhook(
    company_key: str,
    request: Request,
    session: DatabaseSession,
    x_razorpay_signature: Optional[str] = Header(None, alias="X-Razorpay-Signature"),
    x_razorpay_event_id: Optional[str] = Header(None, alias="X-Razorpay-Event-Id"),
) -> WebhookResponse:
    """Receive and verify per-company Razorpay events on the exact raw request body."""
    raw_body = await request.body()
    response = await WebhookService.process_razorpay_webhook(
        session=session,
        company_key=company_key,
        raw_body=raw_body,
        signature=x_razorpay_signature,
        event_id=x_razorpay_event_id,
    )
    await session.commit()
    return response
