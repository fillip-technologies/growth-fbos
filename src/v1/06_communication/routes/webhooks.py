import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, status

import services.webhook_service as service
from dependencies import DatabaseSession, OrgId, require_org_admin
from schemas.common import PageResponse
from schemas.webhooks import (
    WebhookSubscriptionCreate,
    WebhookSubscriptionResponse,
    WebhookSubscriptionUpdate,
    WebhookTestResponse,
)

# Organization-wide settings: client admins only.
router = APIRouter(prefix="/webhook-subscriptions", tags=["webhook-subscriptions"], dependencies=[Depends(require_org_admin)])


@router.get("", response_model=PageResponse[WebhookSubscriptionResponse])
async def list_webhook_subscriptions(
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[WebhookSubscriptionResponse]:
    """List outbound webhook subscriptions (signing secrets are masked after creation)."""
    return await service.list_webhook_subscriptions(session, org_id, limit, cursor)


@router.post("", response_model=WebhookSubscriptionResponse, status_code=status.HTTP_201_CREATED)
async def create_webhook_subscription(
    payload: WebhookSubscriptionCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> WebhookSubscriptionResponse:
    """Subscribe an external URL to events. Returns the full signing secret once."""
    sub = await service.create_webhook_subscription(session, org_id, payload)
    await session.commit()
    return sub


@router.get("/{subscription_id}", response_model=WebhookSubscriptionResponse)
async def get_webhook_subscription(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> WebhookSubscriptionResponse:
    """Fetch a single webhook subscription."""
    return await service.get_webhook_subscription(session, org_id, subscription_id)


@router.patch("/{subscription_id}", response_model=WebhookSubscriptionResponse)
async def update_webhook_subscription(
    subscription_id: uuid.UUID,
    payload: WebhookSubscriptionUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> WebhookSubscriptionResponse:
    """Update a webhook URL, subscribed events, description, or active/paused status."""
    sub = await service.update_webhook_subscription(session, org_id, subscription_id, payload)
    await session.commit()
    return sub


@router.post("/{subscription_id}/rotate-secret", response_model=WebhookSubscriptionResponse)
async def rotate_webhook_secret(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> WebhookSubscriptionResponse:
    """Rotate the webhook HMAC signing secret and return the new full secret once."""
    sub = await service.rotate_webhook_secret(session, org_id, subscription_id)
    await session.commit()
    return sub


@router.delete("/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook_subscription(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> None:
    """Delete a webhook subscription."""
    await service.delete_webhook_subscription(session, org_id, subscription_id)
    await session.commit()


@router.post("/{subscription_id}/test", response_model=WebhookTestResponse)
async def test_webhook_subscription(
    subscription_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> WebhookTestResponse:
    """Send an immediate HMAC-SHA256 signed `webhook.test` delivery to the configured URL."""
    return await service.test_webhook_subscription(session, org_id, subscription_id)
