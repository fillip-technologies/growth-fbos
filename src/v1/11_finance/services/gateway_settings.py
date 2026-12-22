"""Per-company Razorpay connection settings and connection check (Money plan phase 7, step 7.1)."""
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ValidationFailedError
from models.gateway import PaymentGatewaySettings
from schemas.gateway import (
    RazorpaySettingsResponse,
    RazorpaySettingsUpdate,
    RazorpayTestResponse,
)
from services import crypto
from services.razorpay_client import RazorpayClient

PROVIDER_RAZORPAY = "razorpay"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _webhook_path(company_key: str) -> str:
    return f"/api/finance/v1/webhooks/razorpay/{company_key}"


def _format(row: Optional[PaymentGatewaySettings]) -> RazorpaySettingsResponse:
    if row is None:
        return RazorpaySettingsResponse()
    return RazorpaySettingsResponse(
        enabled=row.enabled,
        key_id=row.key_id,
        has_key_secret=bool(row.key_secret_encrypted),
        has_webhook_secret=bool(row.webhook_secret_encrypted),
        company_key=row.company_key,
        webhook_path=_webhook_path(row.company_key),
        last_tested_at=row.last_tested_at,
        last_test_status=row.last_test_status,
        last_test_error=row.last_test_error,
        version=row.version,
    )


async def get_by_org(session: AsyncSession, org_id: uuid.UUID) -> Optional[PaymentGatewaySettings]:
    return (
        await session.execute(
            select(PaymentGatewaySettings).where(
                PaymentGatewaySettings.organization_id == org_id,
                PaymentGatewaySettings.provider == PROVIDER_RAZORPAY,
            )
        )
    ).scalars().first()


async def get_by_company_key(session: AsyncSession, company_key: str) -> Optional[PaymentGatewaySettings]:
    if not company_key:
        return None
    return (
        await session.execute(
            select(PaymentGatewaySettings).where(
                PaymentGatewaySettings.provider == PROVIDER_RAZORPAY,
                PaymentGatewaySettings.company_key == company_key,
            )
        )
    ).scalars().first()


async def get_razorpay_settings(session: AsyncSession, org_id: uuid.UUID) -> RazorpaySettingsResponse:
    return _format(await get_by_org(session, org_id))


async def update_razorpay_settings(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: RazorpaySettingsUpdate,
) -> RazorpaySettingsResponse:
    row = await get_by_org(session, org_id)

    next_key_id = row.key_id if row is not None else None
    if payload.key_id is not None:
        stripped = payload.key_id.strip()
        next_key_id = stripped or None

    next_key_secret_enc = row.key_secret_encrypted if row is not None else None
    if payload.key_secret is not None:
        stripped = payload.key_secret.strip()
        next_key_secret_enc = crypto.encrypt(stripped) if stripped else None

    next_webhook_secret_enc = row.webhook_secret_encrypted if row is not None else None
    if payload.webhook_secret is not None:
        stripped = payload.webhook_secret.strip()
        next_webhook_secret_enc = crypto.encrypt(stripped) if stripped else None

    next_enabled = payload.enabled if payload.enabled is not None else (row.enabled if row is not None else False)
    if next_enabled:
        if not next_key_id:
            raise ValidationFailedError("key_id", "is required to enable Razorpay")
        if not next_key_secret_enc:
            raise ValidationFailedError("key_secret", "is required to enable Razorpay")
        if not next_webhook_secret_enc:
            raise ValidationFailedError("webhook_secret", "is required to enable Razorpay")

    if row is None:
        row = PaymentGatewaySettings(
            organization_id=org_id,
            provider=PROVIDER_RAZORPAY,
            company_key=secrets.token_urlsafe(24),
            enabled=next_enabled,
            key_id=next_key_id,
            key_secret_encrypted=next_key_secret_enc,
            webhook_secret_encrypted=next_webhook_secret_enc,
            version=1,
            updated_by=user_id,
        )
        session.add(row)
    else:
        key_id_changed = next_key_id != row.key_id
        key_secret_changed = (
            (payload.key_secret is not None and bool(payload.key_secret.strip()))
            or (next_key_secret_enc != row.key_secret_encrypted)
        )
        row.enabled = next_enabled
        row.key_id = next_key_id
        row.key_secret_encrypted = next_key_secret_enc
        row.webhook_secret_encrypted = next_webhook_secret_enc
        if key_id_changed or key_secret_changed:
            # Clear stale connection test result so the UI does not show "ok" for untested keys.
            row.last_tested_at = None
            row.last_test_status = None
            row.last_test_error = None
        row.version += 1
        row.updated_by = user_id

    await session.flush()
    return _format(row)


async def test_razorpay_connection(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    client: RazorpayClient,
) -> RazorpayTestResponse:
    row = await get_by_org(session, org_id)
    if row is None or not row.key_id:
        raise ValidationFailedError("key_id", "Save your Razorpay Key ID before testing the connection.")
    if not row.key_secret_encrypted:
        raise ValidationFailedError("key_secret", "Save your Razorpay Key Secret before testing the connection.")

    key_secret = crypto.decrypt(row.key_secret_encrypted)
    outcome = await client.test_connection(row.key_id, key_secret)
    tested_at = _utcnow()

    row.last_tested_at = tested_at
    row.last_test_status = outcome.status
    row.last_test_error = None if outcome.ok else outcome.message[:500]
    row.updated_by = user_id
    await session.flush()

    return RazorpayTestResponse(
        ok=outcome.ok,
        status=outcome.status,
        message=outcome.message,
        tested_at=tested_at,
    )
