"""
Customer portal links (Money plan step 7.6, decision P7-h).

Staff make, list and revoke a customer's link. The public side resolves a token to exactly one
company and customer and only ever reads that customer's issued documents. Unknown, revoked and
malformed tokens all answer the same 404, and so does an invoice of another customer.
"""
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import secrets
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import (
    GatewayNotConfiguredError,
    InvoiceNotFoundError,
    OnlinePaymentUnavailableError,
    PortalLinkConflictError,
    PortalLinkNotFoundError,
)
from finance import policies
from finance.money import ZERO, round_money, to_decimal
from finance.receivables import settlement
from models.customer import Customer
from models.invoice import Invoice
from models.portal import CustomerPortalLink
from schemas.portal import (
    PortalBalance,
    PortalInvoice,
    PortalInvoiceList,
    PortalLinkList,
    PortalLinkResponse,
    PortalPaymentLink,
    PortalSummary,
)
from services import collection_service, crypto, customers, gateway_settings, payment_links, pdf_render
from services.razorpay_client import RazorpayClient

PORTAL_DOC_TYPES = ("tax_invoice", "debit_note", "credit_note")
HIDDEN_STATUSES = ("draft", "pending_approval", "cancelled")
# token_urlsafe(32) gives 43 characters; anything far longer is not one of ours.
MAX_TOKEN_LENGTH = 64


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def portal_url(token: str) -> str:
    return f"{settings.portal_base_url.rstrip('/')}/{token}"


def _to_response(row: CustomerPortalLink, *, with_url: bool = True) -> PortalLinkResponse:
    active = row.revoked_at is None
    return PortalLinkResponse(
        id=row.id,
        customer_id=row.customer_id,
        status="active" if active else "revoked",
        url=portal_url(crypto.decrypt(row.token_encrypted)) if active and with_url else None,
        token_preview=row.token_preview,
        created_by=row.created_by,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        revoked_by=row.revoked_by,
        last_opened_at=row.last_opened_at,
        open_count=row.open_count or 0,
    )


async def _active_rows(session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID) -> list[CustomerPortalLink]:
    return list(
        (
            await session.execute(
                select(CustomerPortalLink).where(
                    CustomerPortalLink.organization_id == org_id,
                    CustomerPortalLink.customer_id == customer_id,
                    CustomerPortalLink.revoked_at.is_(None),
                )
            )
        ).scalars().all()
    )


# --------------------------------------------------------------------------- staff


def _revoke(row: CustomerPortalLink, user_id: uuid.UUID, now: datetime) -> None:
    row.revoked_at = now
    row.revoked_by = user_id
    row.active_customer_id = None


async def list_links(session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID) -> PortalLinkList:
    await customers.get(session, org_id, customer_id)
    rows = (
        await session.execute(
            select(CustomerPortalLink)
            .where(CustomerPortalLink.organization_id == org_id, CustomerPortalLink.customer_id == customer_id)
            .order_by(CustomerPortalLink.created_at.desc())
        )
    ).scalars().all()
    return PortalLinkList(items=[_to_response(row) for row in rows])


async def create_link(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, customer_id: uuid.UUID
) -> PortalLinkResponse:
    """A new link for the customer; any active one is revoked (one live link per customer)."""
    await customers.get(session, org_id, customer_id)
    token = secrets.token_urlsafe(32)
    # Encrypt first: with no key nothing changes (the old link stays live).
    encrypted = crypto.encrypt(token)
    # Two clicks at once queue here (P7R.14); the unique key on active_customer_id backs it up.
    await session.execute(
        select(Customer.id).where(Customer.id == customer_id, Customer.organization_id == org_id).with_for_update()
    )
    now = _utcnow()
    for old in await _active_rows(session, org_id, customer_id):
        _revoke(old, user_id, now)
    await session.flush()  # the old link gives up its active slot before the new one takes it
    row = CustomerPortalLink(
        organization_id=org_id,
        customer_id=customer_id,
        active_customer_id=customer_id,
        token_hash=hash_token(token),
        token_encrypted=encrypted,
        token_preview=token[:6],
        created_by=user_id,
        created_at=now,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        raise PortalLinkConflictError() from None
    return _to_response(row)


async def active_link_url(session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID) -> Optional[str]:
    """The customer's live portal URL, or None (used by invoice emails, step 7.7)."""
    rows = await _active_rows(session, org_id, customer_id)
    return portal_url(crypto.decrypt(rows[0].token_encrypted)) if rows else None


async def revoke_link(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, customer_id: uuid.UUID, link_id: uuid.UUID
) -> None:
    row = await session.get(CustomerPortalLink, link_id)
    if row is None or row.organization_id != org_id or row.customer_id != customer_id:
        raise PortalLinkNotFoundError()
    if row.revoked_at is None:
        _revoke(row, user_id, _utcnow())
        await session.flush()


# --------------------------------------------------------------------------- public


async def resolve(session: AsyncSession, token: str, *, count_open: bool = False) -> CustomerPortalLink:
    """The live link for a token, with its last-opened time updated; 404 for anything else."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        raise PortalLinkNotFoundError()
    digest = hash_token(token)
    row = (
        await session.execute(select(CustomerPortalLink).where(CustomerPortalLink.token_hash == digest))
    ).scalars().first()
    if row is None or not hmac.compare_digest(row.token_hash, digest) or row.revoked_at is not None:
        raise PortalLinkNotFoundError()
    customer = await session.get(Customer, row.customer_id)
    if customer is None or customer.organization_id != row.organization_id:
        raise PortalLinkNotFoundError()
    row.last_opened_at = _utcnow()
    if count_open:
        row.open_count = (row.open_count or 0) + 1
    await session.flush()
    return row


async def _visible_invoices(
    session: AsyncSession, link: CustomerPortalLink, *, open_only: bool = False
) -> list[Invoice]:
    query = select(Invoice).where(
        Invoice.organization_id == link.organization_id,
        Invoice.client_id == link.customer_id,
        Invoice.doc_type.in_(PORTAL_DOC_TYPES),
    )
    if open_only:
        query = query.where(
            Invoice.doc_type.in_(payment_links.PAYABLE_DOC_TYPES), Invoice.status.in_(settlement.OPEN_STATUSES)
        )
    else:
        query = query.where(Invoice.status.notin_(HIDDEN_STATUSES))
    return list(
        (await session.execute(query.order_by(Invoice.issue_date.desc(), Invoice.created_at.desc()))).scalars().all()
    )


def _is_open(invoice: Invoice) -> bool:
    return invoice.doc_type in payment_links.PAYABLE_DOC_TYPES and invoice.status in settlement.OPEN_STATUSES


def _is_overdue(invoice: Invoice, today: date) -> bool:
    return _is_open(invoice) and invoice.due_date is not None and invoice.due_date < today


async def gateway_ready(session: AsyncSession, org_id: uuid.UUID) -> bool:
    conn = await gateway_settings.get_by_org(session, org_id)
    return bool(conn and conn.enabled and conn.key_id and conn.key_secret_encrypted)


async def _amounts_to_pay(session: AsyncSession, invoices: list[Invoice], net_of_tds: bool) -> dict[uuid.UUID, Decimal]:
    return {
        invoice.id: round_money(
            await collection_service.amount_to_chase(session, [invoice], net_of_tds), invoice.currency
        )
        for invoice in invoices
        if _is_open(invoice)
    }


async def summary(session: AsyncSession, link: CustomerPortalLink) -> PortalSummary:
    org_id = link.organization_id
    customer = await session.get(Customer, link.customer_id)
    billing = await policies.load_settings(session, org_id)
    org = await pdf_render.letterhead(session, org_id)
    open_invoices = await _visible_invoices(session, link, open_only=True)
    to_pay = await _amounts_to_pay(session, open_invoices, billing.collections_on_net)
    today = date.today()

    totals: dict[str, dict] = defaultdict(lambda: {"outstanding": ZERO, "to_pay": ZERO, "overdue": ZERO, "count": 0})
    for invoice in open_invoices:
        bucket = totals[invoice.currency.upper()]
        balance = to_decimal(invoice.balance_due)
        bucket["outstanding"] += balance
        bucket["to_pay"] += max(to_pay.get(invoice.id, ZERO), ZERO)
        bucket["count"] += 1
        if _is_overdue(invoice, today):
            bucket["overdue"] += balance

    return PortalSummary(
        company_name=org.name if org else None,
        customer_name=(customer.legal_name or customer.name) if customer else "",
        balances=[
            PortalBalance(
                currency=currency,
                outstanding=round_money(values["outstanding"], currency),
                amount_to_pay=round_money(values["to_pay"], currency),
                overdue=round_money(values["overdue"], currency),
                open_invoices=values["count"],
            )
            for currency, values in sorted(totals.items())
        ],
        can_pay_online=await gateway_ready(session, org_id),
        upi_id=billing.upi_id,
        upi_payee_name=billing.upi_payee_name or (org.name if org else None),
    )


async def list_invoices(
    session: AsyncSession, link: CustomerPortalLink, *, open_only: bool, limit: int, offset: int
) -> PortalInvoiceList:
    org_id = link.organization_id
    billing = await policies.load_settings(session, org_id)
    rows = await _visible_invoices(session, link, open_only=open_only)
    page = rows[offset : offset + limit]
    to_pay = await _amounts_to_pay(session, page, billing.collections_on_net)
    online = await gateway_ready(session, org_id)
    today = date.today()
    items = [
        PortalInvoice(
            id=invoice.id,
            invoice_no=invoice.invoice_no,
            doc_type=invoice.doc_type,
            issue_date=invoice.issue_date,
            due_date=invoice.due_date,
            currency=invoice.currency.upper(),
            grand_total=to_decimal(invoice.grand_total),
            balance_due=to_decimal(invoice.balance_due),
            amount_to_pay=max(to_pay.get(invoice.id, ZERO), ZERO),
            status="overdue" if _is_overdue(invoice, today) else invoice.status,
            is_overdue=_is_overdue(invoice, today),
            can_pay_online=online and to_pay.get(invoice.id, ZERO) > ZERO,
        )
        for invoice in page
    ]
    return PortalInvoiceList(items=items, total=len(rows))


async def visible_invoice(session: AsyncSession, link: CustomerPortalLink, invoice_id: uuid.UUID) -> Invoice:
    """One of this customer's issued documents; any other invoice is 'not found'."""
    invoice = await session.get(Invoice, invoice_id)
    if (
        invoice is None
        or invoice.organization_id != link.organization_id
        or invoice.client_id != link.customer_id
        or invoice.doc_type not in PORTAL_DOC_TYPES
        or invoice.status in HIDDEN_STATUSES
    ):
        raise InvoiceNotFoundError()
    return invoice


async def pay_link(
    session: AsyncSession, link: CustomerPortalLink, invoice_id: uuid.UUID, client: Optional[RazorpayClient]
) -> PortalPaymentLink:
    """The invoice's Razorpay payment link (made or reused through step 7.4's service)."""
    await visible_invoice(session, link, invoice_id)
    if client is None or not await gateway_ready(session, link.organization_id):
        raise OnlinePaymentUnavailableError()
    try:
        created = await payment_links.create_or_replace_link(session, link.organization_id, None, invoice_id, client)
    except GatewayNotConfiguredError:
        raise OnlinePaymentUnavailableError() from None
    return PortalPaymentLink(url=created.short_url, amount=created.amount, currency=created.currency)
