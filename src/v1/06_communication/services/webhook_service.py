import hashlib
import hmac
import json
import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError, WebhookSubscriptionNotFoundError
from models.notification import WebhookSubscription
from schemas.common import PageResponse
from schemas.webhooks import (
    WebhookSubscriptionCreate,
    WebhookSubscriptionResponse,
    WebhookSubscriptionUpdate,
    WebhookTestResponse,
)
from services.pagination import paginate_by_id

log = logging.getLogger("communication.webhooks")

WEBHOOK_TIMEOUT_SECONDS = 5.0
_BLOCKED_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"}


def mask_secret(secret: str) -> str:
    tail = secret[-4:] if len(secret) >= 4 else secret
    return f"whsec_••••{tail}"


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host or host in _BLOCKED_HOSTS or host.startswith("169.254."):
        raise ValidationFailedError(
            [{"field": "url", "code": "invalid_url", "message": "Provide a reachable http:// or https:// webhook URL."}]
        )
    return cleaned


def _validate_event_types(event_types: list[str]) -> list[str]:
    cleaned = [e.strip() for e in event_types if e and e.strip()]
    if not cleaned:
        raise ValidationFailedError(
            [{"field": "event_types", "code": "empty", "message": "Select at least one event type."}]
        )
    return list(dict.fromkeys(cleaned))


def _to_sub_response(sub: WebhookSubscription, *, reveal_secret: bool = False) -> WebhookSubscriptionResponse:
    return WebhookSubscriptionResponse(
        id=sub.id,
        url=sub.url,
        event_types=list(sub.event_types) if sub.event_types else [],
        description=sub.description,
        secret=sub.secret if reveal_secret else mask_secret(sub.secret),
        status=sub.status,
        created_at=sub.created_at,
    )


def sign_payload(secret: str, raw_body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


async def _post_webhook(
    url: str,
    raw_body: bytes,
    headers: dict[str, str],
) -> tuple[bool, Optional[int], Optional[str]]:
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS, follow_redirects=False) as client:
            resp = await client.post(url, content=raw_body, headers=headers)
        ok = 200 <= resp.status_code < 300
        err = None if ok else f"Webhook endpoint returned HTTP {resp.status_code}"
        return ok, resp.status_code, err
    except httpx.HTTPError as exc:
        return False, None, str(exc)


async def _send_to_subscription(
    sub: WebhookSubscription,
    event_type: str,
    payload: dict[str, Any],
) -> WebhookTestResponse:
    delivery_id = uuid.uuid4()
    sent_at = datetime.now(timezone.utc)
    envelope = {
        "id": str(delivery_id),
        "event": event_type,
        "organization_id": str(sub.organization_id),
        "subscription_id": str(sub.id),
        "sent_at": sent_at.isoformat(),
        "data": payload,
    }
    raw_body = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-FBOS-Event": event_type,
        "X-FBOS-Delivery": str(delivery_id),
        "X-FBOS-Signature": sign_payload(sub.secret, raw_body),
    }
    delivered, status_code, error = await _post_webhook(sub.url, raw_body, headers)
    return WebhookTestResponse(
        delivery_id=delivery_id,
        delivered=delivered,
        status_code=status_code,
        error=error,
        sent_at=sent_at,
    )


async def _get_sub(session: AsyncSession, org_id: uuid.UUID, subscription_id: uuid.UUID) -> WebhookSubscription:
    res = await session.execute(
        select(WebhookSubscription).where(
            WebhookSubscription.id == subscription_id,
            WebhookSubscription.organization_id == org_id,
        )
    )
    sub = res.scalars().first()
    if not sub:
        raise WebhookSubscriptionNotFoundError(str(subscription_id))
    return sub


async def list_webhook_subscriptions(
    session: AsyncSession,
    org_id: uuid.UUID,
    limit: int,
    cursor: Optional[str],
) -> PageResponse[WebhookSubscriptionResponse]:
    query = select(WebhookSubscription).where(WebhookSubscription.organization_id == org_id)
    rows, page = await paginate_by_id(session, query, WebhookSubscription, limit, cursor)
    return PageResponse(data=[_to_sub_response(r, reveal_secret=False) for r in rows], page=page)


async def get_webhook_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> WebhookSubscriptionResponse:
    sub = await _get_sub(session, org_id, subscription_id)
    return _to_sub_response(sub, reveal_secret=False)


async def create_webhook_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    data: WebhookSubscriptionCreate,
) -> WebhookSubscriptionResponse:
    url = _validate_url(data.url)
    events = _validate_event_types(data.event_types)
    secret = "whsec_" + secrets.token_urlsafe(24)
    sub = WebhookSubscription(
        organization_id=org_id,
        url=url,
        event_types=events,
        description=data.description,
        secret=secret,
        status="active",
    )
    session.add(sub)
    await session.flush()
    return _to_sub_response(sub, reveal_secret=True)


async def update_webhook_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
    data: WebhookSubscriptionUpdate,
) -> WebhookSubscriptionResponse:
    sub = await _get_sub(session, org_id, subscription_id)
    changes = data.model_dump(exclude_unset=True)
    if "url" in changes and changes["url"] is not None:
        sub.url = _validate_url(changes["url"])
    if "event_types" in changes and changes["event_types"] is not None:
        sub.event_types = _validate_event_types(changes["event_types"])
    if "description" in changes:
        sub.description = changes["description"]
    if "status" in changes and changes["status"] is not None:
        sub.status = changes["status"]
    await session.flush()
    return _to_sub_response(sub, reveal_secret=False)


async def rotate_webhook_secret(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> WebhookSubscriptionResponse:
    sub = await _get_sub(session, org_id, subscription_id)
    sub.secret = "whsec_" + secrets.token_urlsafe(24)
    await session.flush()
    return _to_sub_response(sub, reveal_secret=True)


async def delete_webhook_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> None:
    sub = await _get_sub(session, org_id, subscription_id)
    await session.delete(sub)
    await session.flush()


async def test_webhook_subscription(
    session: AsyncSession,
    org_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> WebhookTestResponse:
    sub = await _get_sub(session, org_id, subscription_id)
    return await _send_to_subscription(
        sub,
        "webhook.test",
        {"message": "Test delivery from FBOS Communication settings."},
    )


async def dispatch_event(
    session: AsyncSession,
    org_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
) -> int:
    """Best-effort signed delivery to matching active webhook subscriptions; never raises on remote failure."""
    subs = list(
        (
            await session.execute(
                select(WebhookSubscription).where(
                    WebhookSubscription.organization_id == org_id,
                    WebhookSubscription.status == "active",
                )
            )
        ).scalars().all()
    )
    delivered = 0
    for sub in subs:
        subscribed = set(sub.event_types or [])
        if "*" not in subscribed and event_type not in subscribed:
            continue
        try:
            result = await _send_to_subscription(sub, event_type, payload)
            if result.delivered:
                delivered += 1
            elif result.error:
                log.warning("Webhook delivery failed (%s -> %s): %s", sub.id, sub.url, result.error)
        except Exception as exc:
            log.warning("Webhook delivery error (%s): %s", sub.id, exc)
    return delivered
