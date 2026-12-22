"""Razorpay Payment Links for open invoices (Money plan phase 7, step 7.4)."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import secrets
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    EncryptionUnavailableError,
    GatewayNotConfiguredError,
    GatewayRequestError,
    InvoiceNotFoundError,
    PaymentLinkNotAllowedError,
    PaymentLinkNotFoundError,
)
from finance import policies
from finance.money import ZERO, money_quantum, round_money, to_decimal
from finance.receivables import settlement
from models.invoice import Invoice
from models.payment_link import PaymentLink
from schemas.payment_link import PaymentLinkResponse
from services import collection_service, crypto, customers, gateway_settings
from services.razorpay_client import RazorpayClient

logger = logging.getLogger(__name__)

PAYABLE_DOC_TYPES = ("tax_invoice", "debit_note")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_minor_units(amount: Decimal, currency: str) -> int:
    quantum = money_quantum(currency)
    rounded = round_money(amount, currency)
    return int((rounded / quantum).to_integral_value(rounding=ROUND_HALF_UP))


async def _load_invoice(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice:
    invoice = await session.get(Invoice, invoice_id)
    if invoice is None or invoice.organization_id != org_id:
        raise InvoiceNotFoundError(str(invoice_id))
    return invoice


async def _active_link_rows(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID) -> list[PaymentLink]:
    return list(
        (
            await session.execute(
                select(PaymentLink)
                .where(
                    PaymentLink.organization_id == org_id,
                    PaymentLink.invoice_id == invoice_id,
                    PaymentLink.status == "active",
                )
                .order_by(PaymentLink.created_at.desc())
            )
        ).scalars().all()
    )


async def _credentials(session: AsyncSession, org_id: uuid.UUID) -> tuple[str, str]:
    conn = await gateway_settings.get_by_org(session, org_id)
    if conn is None or not conn.enabled or not conn.key_id or not conn.key_secret_encrypted:
        raise GatewayNotConfiguredError()
    return conn.key_id, crypto.decrypt(conn.key_secret_encrypted)


async def get_active_link(
    session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID
) -> Optional[PaymentLinkResponse]:
    """Return the active payment link for an invoice, or None if none is active."""
    await _load_invoice(session, org_id, invoice_id)
    rows = await _active_link_rows(session, org_id, invoice_id)
    return PaymentLinkResponse.model_validate(rows[0]) if rows else None


async def create_or_replace_link(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    invoice_id: uuid.UUID,
    client: RazorpayClient,
) -> PaymentLinkResponse:
    """Create a Razorpay Payment Link for an open invoice's payable amount (net of expected TDS when
    configured). Reuses an active link whose amount matches; cancels and remakes it if the balance changed."""
    invoice = await _load_invoice(session, org_id, invoice_id)
    if invoice.doc_type not in PAYABLE_DOC_TYPES or invoice.status not in settlement.OPEN_STATUSES:
        raise PaymentLinkNotAllowedError("Payment links can only be created for open issued invoices or debit notes.")

    billing = await policies.load_settings(session, org_id)
    payable = round_money(
        await collection_service.amount_to_chase(session, [invoice], billing.collections_on_net),
        invoice.currency,
    )
    if payable <= ZERO:
        raise PaymentLinkNotAllowedError("This invoice has no remaining cash balance to pay.")

    active_rows = await _active_link_rows(session, org_id, invoice.id)
    if active_rows:
        current = active_rows[0]
        if to_decimal(current.amount) == payable and current.currency.upper() == invoice.currency.upper():
            return PaymentLinkResponse.model_validate(current)

    key_id, key_secret = await _credentials(session, org_id)

    now = _utcnow()
    for stale in active_rows:
        await client.cancel_payment_link(key_id, key_secret, stale.provider_link_id)
        stale.status = "cancelled"
        stale.cancelled_at = now
        stale.cancel_reason = "balance_changed"

    customer = await customers.get(session, org_id, invoice.client_id)
    ref_id = f"{invoice.id.hex[:24]}-{secrets.token_hex(4)}"
    description = f"Invoice {invoice.invoice_no}" if invoice.invoice_no else "Invoice payment"
    created = await client.create_payment_link(
        key_id,
        key_secret,
        amount_minor=to_minor_units(payable, invoice.currency),
        currency=invoice.currency,
        description=description,
        reference_id=ref_id,
        customer_name=customer.name if customer else None,
        notes={
            "organization_id": str(org_id),
            "invoice_id": str(invoice.id),
            "invoice_no": invoice.invoice_no or "",
        },
    )

    row = PaymentLink(
        organization_id=org_id,
        invoice_id=invoice.id,
        provider="razorpay",
        provider_link_id=created.id,
        short_url=created.short_url,
        amount=payable,
        currency=invoice.currency.upper(),
        status="active",
        reference_id=ref_id,
        created_by=user_id,
    )
    session.add(row)
    await session.flush()
    return PaymentLinkResponse.model_validate(row)


async def cancel_active_link(
    session: AsyncSession,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    client: RazorpayClient,
    *,
    reason: str = "manual_cancel",
) -> PaymentLinkResponse:
    """Explicitly cancel the active payment link on Razorpay and mark it cancelled locally."""
    await _load_invoice(session, org_id, invoice_id)
    active_rows = await _active_link_rows(session, org_id, invoice_id)
    if not active_rows:
        raise PaymentLinkNotFoundError()

    key_id, key_secret = await _credentials(session, org_id)
    now = _utcnow()
    for row in active_rows:
        await client.cancel_payment_link(key_id, key_secret, row.provider_link_id)
        row.status = "cancelled"
        row.cancelled_at = now
        row.cancel_reason = reason[:200]
    await session.flush()
    return PaymentLinkResponse.model_validate(active_rows[0])


async def cancel_for_balance_change(
    session: AsyncSession,
    org_id: uuid.UUID,
    invoice_id: uuid.UUID,
    client: Optional[RazorpayClient],
    *,
    reason: str,
) -> int:
    """Best-effort auto-cancel when a credit note, write-off, or payment changes an invoice's balance.
    Never blocks or rolls back the accounting document if Razorpay is unreachable or disabled."""
    active_rows = await _active_link_rows(session, org_id, invoice_id)
    if not active_rows:
        return 0

    key_id: Optional[str] = None
    key_secret: Optional[str] = None
    if client is not None:
        conn = await gateway_settings.get_by_org(session, org_id)
        if conn is not None and conn.key_id and conn.key_secret_encrypted:
            try:
                key_id = conn.key_id
                key_secret = crypto.decrypt(conn.key_secret_encrypted)
            except EncryptionUnavailableError:
                logger.warning("Skipping remote payment link cancel for invoice %s: encryption unavailable", invoice_id)

    now = _utcnow()
    for row in active_rows:
        if client is not None and key_id and key_secret:
            try:
                await client.cancel_payment_link(key_id, key_secret, row.provider_link_id)
            except GatewayRequestError as exc:
                logger.warning("Remote cancel failed for payment link %s: %s", row.provider_link_id, exc.detail)
        row.status = "cancelled"
        row.cancelled_at = now
        row.cancel_reason = reason[:200]
    await session.flush()
    return len(active_rows)
