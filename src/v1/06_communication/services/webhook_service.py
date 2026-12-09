import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import uuid
from dataclasses import dataclass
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


def _ip_literal(host: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _looks_public(host: str) -> bool:
    """
    What can be told without a lookup: an address must be a public one, and a name must have a dot
    (a bare name like `identity` is another service on the internal network).
    """
    if not host or host in _BLOCKED_HOSTS or host.endswith(".localhost") or host.endswith(".internal"):
        return False
    ip = _ip_literal(host)
    if ip is not None:
        return ip.is_global
    return "." in host.strip(".")


async def _resolves_to_public(host: str) -> bool:
    """Every address the name points to right now is a public one (checked again at each send)."""
    if not _looks_public(host):
        return False
    if _ip_literal(host) is not None:
        return True
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all((_ip_literal(a) or ipaddress.ip_address("0.0.0.0")).is_global for a in addresses)


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not _looks_public(host):
        raise ValidationFailedError(
            [{"field": "url", "code": "invalid_url", "message": "Provide a public http:// or https:// webhook URL."}]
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
    if not await _resolves_to_public((urlparse(url).hostname or "").lower()):
        return False, None, "The webhook URL does not point to a public address."
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS, follow_redirects=False) as client:
            resp = await client.post(url, content=raw_body, headers=headers)
        ok = 200 <= resp.status_code < 300
        err = None if ok else f"Webhook endpoint returned HTTP {resp.status_code}"
        return ok, resp.status_code, err
    except httpx.HTTPError as exc:
        return False, None, str(exc)


@dataclass(frozen=True)
class WebhookTarget:
    """What sending needs from a subscription, read before the database session closes."""

    id: uuid.UUID
    organization_id: uuid.UUID
    url: str
    secret: str


async def _send_to_subscription(
    sub: WebhookSubscription | WebhookTarget,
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
        {"message": "Test delivery from FBOS webhook settings."},
    )


async def subscribed_targets(session: AsyncSession, org_id: uuid.UUID, event_type: str) -> list[WebhookTarget]:
    """The organization's active subscriptions that want this event."""
    subs = (
        await session.execute(
            select(WebhookSubscription).where(
                WebhookSubscription.organization_id == org_id,
                WebhookSubscription.status == "active",
            )
        )
    ).scalars().all()
    return [
        WebhookTarget(id=sub.id, organization_id=sub.organization_id, url=sub.url, secret=sub.secret)
        for sub in subs
        if "*" in (sub.event_types or []) or event_type in (sub.event_types or [])
    ]


async def send_event(targets: list[WebhookTarget], event_type: str, payload: dict[str, Any]) -> int:
    """
    Best-effort signed delivery; never raises. Run after the event is saved and the response has
    gone (a background task), so a slow or dead endpoint never holds up the service that raised it.
    """
    delivered = 0
    for target in targets:
        try:
            result = await _send_to_subscription(target, event_type, payload)
            if result.delivered:
                delivered += 1
            elif result.error:
                log.warning("Webhook delivery failed (%s -> %s): %s", target.id, target.url, result.error)
        except Exception as exc:  # noqa: BLE001 - one bad endpoint must not stop the others
            log.warning("Webhook delivery error (%s): %s", target.id, exc)
    return delivered
