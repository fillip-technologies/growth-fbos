"""
Proforma invoices: what the customer will be billed, sent before the tax invoice so they can
pay or approve it. Made like a draft invoice (POST /invoices with doc_type "proforma"), with
its taxes shown, and numbered in its own series (PF-2026-0001), never the tax invoices'.

It is not a tax document: it owes nothing (balance_due 0), takes no payment or TDS, is never
issued, and stays out of GST reports, receivables and revenue (each of those counts only tax
invoices, debit and credit notes: services/revenue_rules.py).

draft -> sent (POST /invoices/{id}/send) -> converted (POST /invoices/{id}/convert: a draft tax
invoice with the same lines, taxed again as of today; the two point at each other). A draft or
sent proforma can be cancelled (POST /invoices/{id}/cancel). Converting twice is refused.
"""
from datetime import date, datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    InvalidStateTransitionError,
    InvoiceNotFoundError,
    NotAProformaError,
    ProformaAlreadyConvertedError,
    ProformaNotConvertibleError,
)
from models.invoice import Invoice, InvoiceLine
from schemas.invoice import InvoiceResponse
from services import customers, pdf_render, revenue_client
from services.customers import require_billing_address
from services.invoice_service import (
    PROFORMA,
    DraftLine,
    InvoiceService,
    _check_version,
    _lines_of,
    _specs_from_stored,
    CustomerPo,
    create_draft,
)

SENDABLE = ("draft",)
CANCELLABLE = ("draft", "sent")
CONVERTIBLE = ("draft", "sent")


async def _proforma(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID, lock: bool = False) -> Invoice:
    query = select(Invoice).where(Invoice.id == invoice_id, Invoice.organization_id == org_id)
    invoice = (await session.execute(query.with_for_update() if lock else query)).scalars().first()
    if invoice is None:
        raise InvoiceNotFoundError(str(invoice_id))
    if invoice.doc_type != PROFORMA:
        raise NotAProformaError(invoice.doc_type)
    return invoice


async def send(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID, if_match: Optional[str]) -> InvoiceResponse:
    """The proforma goes to the customer: marked sent (its PDF is then no longer a draft)."""
    invoice = await _proforma(session, org_id, invoice_id, lock=True)
    _check_version(if_match, invoice.version)
    if invoice.status not in SENDABLE:
        raise InvalidStateTransitionError(invoice.status, "send")
    require_billing_address(await customers.get(session, org_id, invoice.client_id), "sending the proforma invoice")
    invoice.status = "sent"
    invoice.sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
    invoice.version += 1
    await session.flush()
    return await InvoiceService.get_invoice(session, invoice.id, org_id)


async def cancel(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID, if_match: Optional[str]) -> InvoiceResponse:
    invoice = await _proforma(session, org_id, invoice_id, lock=True)
    _check_version(if_match, invoice.version)
    if invoice.status not in CANCELLABLE:
        raise InvalidStateTransitionError(invoice.status, "cancel")
    invoice.status = "cancelled"
    invoice.version += 1
    await session.flush()
    return await InvoiceService.get_invoice(session, invoice.id, org_id)


def _draft_lines(stored: list[InvoiceLine]) -> list[DraftLine]:
    return [
        DraftLine(description=line.description, offering_id=line.offering_id, spec=spec)
        for line, spec in zip(stored, _specs_from_stored(stored))
    ]


async def convert(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, invoice_id: uuid.UUID, if_match: Optional[str]
) -> InvoiceResponse:
    """
    The tax invoice the proforma becomes: a draft with the same lines and customer, taxed again as
    of today, to be issued the usual way. The proforma is locked while this happens, so two
    requests at once can't both convert it.
    """
    proforma = await _proforma(session, org_id, invoice_id, lock=True)
    if proforma.converted_to_id is not None:
        raise ProformaAlreadyConvertedError(proforma.converted_to_id)
    _check_version(if_match, proforma.version)
    if proforma.status not in CONVERTIBLE:
        raise ProformaNotConvertibleError(proforma.status)

    client = await customers.get(session, org_id, proforma.client_id)
    created = await create_draft(
        session, org_id, user_id, client, _draft_lines(await _lines_of(session, proforma.id)),
        contract_id=proforma.contract_id, registration_id=proforma.tax_registration_id, currency=proforma.currency,
        converted_from_id=proforma.id,
        customer_po=CustomerPo(proforma.customer_po_number, proforma.customer_po_date),
    )
    proforma.status = "converted"
    proforma.converted_to_id = created.id
    proforma.version += 1
    await session.flush()
    return created


def pdf_name(invoice: Invoice) -> str:
    return f"Proforma invoice {invoice.invoice_no}.pdf"


async def pdf(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID) -> tuple[bytes, str]:
    """The proforma as a PDF titled "Proforma invoice", marked Draft until it is sent."""
    invoice = await _proforma(session, org_id, invoice_id)
    response = await InvoiceService.get_invoice(session, invoice.id, org_id)
    client = await customers.get(session, org_id, invoice.client_id)
    org = await pdf_render.letterhead(session, org_id, invoice.tax_registration_id)
    images = await _letterhead_images(org_id)
    dated: Optional[date] = (invoice.sent_at or invoice.created_at).date() if (invoice.sent_at or invoice.created_at) else None
    html = pdf_render.proforma_html(
        org, pdf_render.customer(client), response, dated, draft=invoice.status == "draft", images=images
    )
    return await pdf_render.to_pdf(html), pdf_name(invoice)


async def _letterhead_images(org_id: uuid.UUID) -> Optional[pdf_render.LetterheadImages]:
    """The organization's letterhead images (kept by the CRM); none when it has none or can't be reached."""
    revenue = revenue_client.current()
    if revenue is None:
        return None
    return pdf_render.LetterheadImages.from_json(await revenue.letterhead_images(org_id))
