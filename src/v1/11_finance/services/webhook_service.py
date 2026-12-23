"""Razorpay webhook verification and inbox persistence (Money plan phase 7, step 7.1)."""
import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    InvalidWebhookSignatureError,
    LegacyWebhookUrlError,
    ValidationFailedError,
)
from models.webhook import WebhookInbox
from schemas.webhook import WebhookResponse
from services import crypto, gateway_settings


class WebhookService:
    @staticmethod
    def verify_razorpay_signature(raw_body: bytes, signature: Optional[str], secret: str) -> bool:
        """Verify Razorpay's HMAC-SHA256 hex digest over the exact raw request body."""
        if not signature or not secret:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.strip())

    @staticmethod
    async def reject_legacy_razorpay_webhook(signature: Optional[str]) -> None:
        """The legacy unscoped URL has no per-company secret; always refuse with 400."""
        if not signature:
            raise InvalidWebhookSignatureError()
        raise LegacyWebhookUrlError()

    @staticmethod
    async def process_razorpay_webhook(
        session: AsyncSession,
        company_key: str,
        raw_body: bytes,
        signature: Optional[str],
        event_id: Optional[str],
    ) -> WebhookResponse:
        if not signature or not signature.strip():
            raise InvalidWebhookSignatureError()

        conn = await gateway_settings.get_by_company_key(session, company_key)
        # Always give the same 400 for an unknown key, missing secret, or bad signature so callers
        # cannot probe keys. Verify signature regardless of `conn.enabled` so paid events on older
        # links are never lost when a connection is switched off.
        if conn is None or not conn.webhook_secret_encrypted:
            raise InvalidWebhookSignatureError()

        secret = crypto.decrypt(conn.webhook_secret_encrypted)
        if not WebhookService.verify_razorpay_signature(raw_body, signature, secret):
            raise InvalidWebhookSignatureError()

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValidationFailedError("body", "Webhook payload must be valid JSON.") from None
        if not isinstance(payload, dict):
            raise ValidationFailedError("body", "Webhook payload must be a JSON object.")

        clean_event_id = (event_id or "").strip()
        payload_id = str(payload["id"]).strip() if payload.get("id") else ""
        event_key = clean_event_id or payload_id or f"body:{hashlib.sha256(raw_body).hexdigest()}"
        event_key = event_key[:255]

        existing = await session.execute(
            select(WebhookInbox).where(
                WebhookInbox.provider == "razorpay",
                WebhookInbox.provider_event_id == event_key,
            )
        )
        if existing.scalars().first():
            return WebhookResponse(status="received", event_id=event_key)

        inbox_entry = WebhookInbox(
            organization_id=conn.organization_id,
            provider="razorpay",
            provider_event_id=event_key,
            event_type=str(payload.get("event"))[:100] if payload.get("event") else None,
            payload=payload,
            received_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="pending",
        )
        try:
            async with session.begin_nested():
                session.add(inbox_entry)
                await session.flush()
        except IntegrityError:
            # Concurrent redelivery won the insert race; treat as already received.
            return WebhookResponse(status="received", event_id=event_key)

        return WebhookResponse(status="received", event_id=event_key)
