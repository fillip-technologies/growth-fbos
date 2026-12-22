import uuid
from datetime import date
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, get_razorpay_client, require_idempotency_key, require_permission
import permissions
from schemas.common import PageResponse
from schemas.invoice import (
    CreditNoteCreate,
    DebitNoteCreate,
    InvoiceDraftCreate,
    InvoiceIssue,
    InvoiceResponse,
    InvoiceUpdate,
    WriteOffCreate,
)
from schemas.payment_link import PaymentLinkResponse
from services import payment_links, proforma_service
from services.invoice_service import InvoiceService
from services.razorpay_client import RazorpayClient

router = APIRouter(prefix="/invoices", tags=["invoices"])

CAN_READ = Depends(require_permission(permissions.INVOICE_READ))
CAN_WRITE = Depends(require_permission(permissions.INVOICE_WRITE))
CAN_WRITE_OFF = Depends(require_permission(permissions.INVOICE_WRITE_OFF))
RzpClient = Annotated[Optional[RazorpayClient], Depends(get_razorpay_client)]


@router.get(
    "", response_model=PageResponse[InvoiceResponse],
    dependencies=[CAN_READ],
)
async def list_invoices(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[str] = Query(None, description="Filter by status: draft, pending_approval, issued, partially_paid, paid, overdue, cancelled, written_off"),
    client_id: Optional[uuid.UUID] = Query(None, description="Filter by client id"),
    contract_id: Optional[uuid.UUID] = Query(None, description="Filter by contract id"),
    issue_from: Optional[date] = Query(None, description="Issue date range start"),
    issue_to: Optional[date] = Query(None, description="Issue date range end"),
    doc_type: Optional[Literal["tax_invoice", "credit_note", "debit_note", "proforma"]] = Query(None, description="Filter by document type"),
    q: Optional[str] = Query(None, description="Invoice number, customer or opportunity name contains (2 characters or more)"),
    limit: int = Query(25, ge=1, le=100, description="Page limit (1-100)"),
    cursor: Optional[str] = Query(None, description="Opaque cursor token"),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[InvoiceResponse]:
    """List invoices with cursor pagination and multi-field filtering."""
    return await InvoiceService.list_invoices(
        session=session,
        org_id=org_id,
        status=status,
        client_id=client_id,
        contract_id=contract_id,
        issue_from=issue_from,
        issue_to=issue_to,
        limit=limit,
        cursor=cursor,
        page=page,
        doc_type=doc_type,
        q=q,
    )


@router.post(
    "", response_model=InvoiceResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_draft_invoice(
    payload: InvoiceDraftCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> InvoiceResponse:
    """Create a draft GST invoice with calculated line totals, or a proforma invoice (doc_type "proforma")."""
    invoice = await InvoiceService.create_draft_invoice(
        session=session,
        org_id=org_id,
        user_id=user_id,
        payload=payload,
    )
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    response.headers["Location"] = f"/api/revenue/v1/invoices/{invoice.id}"
    return invoice


@router.get(
    "/{invoice_id}", response_model=InvoiceResponse,
    dependencies=[CAN_READ],
)
async def get_invoice(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> InvoiceResponse:
    """Get full details of a GST invoice or credit note."""
    invoice = await InvoiceService.get_invoice(
        session=session,
        invoice_id=invoice_id,
        org_id=org_id,
    )
    response.headers["ETag"] = f'"{invoice.version}"'
    return invoice


@router.patch(
    "/{invoice_id}", response_model=InvoiceResponse,
    dependencies=[CAN_WRITE],
)
async def update_draft_invoice(
    invoice_id: uuid.UUID,
    payload: InvoiceUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> InvoiceResponse:
    """Set or correct the customer's PO number and date on a draft invoice or proforma."""
    invoice = await InvoiceService.update_draft(
        session=session, org_id=org_id, invoice_id=invoice_id, payload=payload, if_match=if_match,
    )
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    return invoice


@router.post(
    "/{invoice_id}/issue", response_model=InvoiceResponse,
    dependencies=[CAN_WRITE],
)
async def issue_invoice(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    payload: Optional[InvoiceIssue] = None,
) -> InvoiceResponse:
    """Issue a draft invoice, allocating a gapless sequence number and freezing it."""
    require_idempotency_key(idempotency_key)

    invoice = await InvoiceService.issue_invoice(
        session=session,
        invoice_id=invoice_id,
        org_id=org_id,
        user_id=user_id,
        if_match=if_match,
        payload=payload,
    )
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    return invoice


@router.post(
    "/{invoice_id}/credit-notes", response_model=InvoiceResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def issue_credit_note(
    invoice_id: uuid.UUID,
    payload: CreditNoteCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    rzp_client: RzpClient,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> InvoiceResponse:
    """Issue a credit note against an issued invoice with gapless numbering."""
    require_idempotency_key(idempotency_key)

    credit_note = await InvoiceService.issue_credit_note(
        session=session,
        invoice_id=invoice_id,
        org_id=org_id,
        user_id=user_id,
        payload=payload,
        razorpay_client=rzp_client,
    )
    await session.commit()
    response.headers["ETag"] = f'"{credit_note.version}"'
    response.headers["Location"] = f"/api/revenue/v1/invoices/{credit_note.id}"
    return credit_note


@router.post(
    "/{invoice_id}/debit-notes", response_model=InvoiceResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def issue_debit_note(
    invoice_id: uuid.UUID,
    payload: DebitNoteCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> InvoiceResponse:
    """Raise the amount owed on an issued invoice (undercharged, extra charges), taxed as the original was."""
    require_idempotency_key(idempotency_key)

    debit_note = await InvoiceService.issue_debit_note(
        session=session, invoice_id=invoice_id, org_id=org_id, user_id=user_id, payload=payload
    )
    await session.commit()
    response.headers["ETag"] = f'"{debit_note.version}"'
    response.headers["Location"] = f"/api/revenue/v1/invoices/{debit_note.id}"
    return debit_note


@router.post(
    "/{invoice_id}/write-offs", response_model=InvoiceResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE_OFF],
)
async def write_off_balance(
    invoice_id: uuid.UUID,
    payload: WriteOffCreate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    rzp_client: RzpClient,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> InvoiceResponse:
    """Stop expecting part of an invoice's balance. Accounting only: the GST already due is unchanged."""
    require_idempotency_key(idempotency_key)

    invoice = await InvoiceService.write_off(
        session=session,
        invoice_id=invoice_id,
        org_id=org_id,
        user_id=user_id,
        payload=payload,
        if_match=if_match,
        razorpay_client=rzp_client,
    )
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    return invoice


@router.get(
    "/{invoice_id}/pdf", response_model=None,
    dependencies=[CAN_READ],
    responses={
        200: {
            "content": {"application/pdf": {}},
            "description": "The document as a PDF on the organization's letterhead (proforma, tax invoice, credit note, or debit note)",
        },
    },
)
async def get_invoice_pdf(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    """Download a proforma, tax invoice, credit note, or debit note as a PDF."""
    invoice = await InvoiceService.get_invoice(session, invoice_id, org_id)
    if invoice.doc_type == "proforma":
        content, name = await proforma_service.pdf(session, org_id, invoice_id)
    else:
        content, name = await InvoiceService.get_invoice_pdf(
            session=session,
            invoice_id=invoice_id,
            org_id=org_id,
        )
    return Response(content=content, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"'})


# --- Payment links (services/payment_links.py) ----------------------------------------


@router.get("/{invoice_id}/payment-link", response_model=Optional[PaymentLinkResponse], dependencies=[CAN_READ])
async def get_payment_link(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Optional[PaymentLinkResponse]:
    """The active Razorpay payment link for this invoice, or null if none is active."""
    return await payment_links.get_active_link(session, org_id, invoice_id)


@router.post("/{invoice_id}/payment-link", response_model=PaymentLinkResponse, dependencies=[CAN_WRITE])
async def create_payment_link(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    rzp_client: RzpClient,
) -> PaymentLinkResponse:
    """Create a Razorpay payment link for this open invoice (reuses it if the payable amount matches,
    cancels and remakes it if the balance changed)."""
    if rzp_client is None:
        from exceptions import GatewayRequestError

        raise GatewayRequestError("Payment gateway client is not initialized.")
    link = await payment_links.create_or_replace_link(session, org_id, user_id, invoice_id, rzp_client)
    await session.commit()
    return link


@router.delete("/{invoice_id}/payment-link", response_model=PaymentLinkResponse, dependencies=[CAN_WRITE])
async def cancel_payment_link(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    rzp_client: RzpClient,
) -> PaymentLinkResponse:
    """Cancel the active Razorpay payment link for this invoice."""
    if rzp_client is None:
        from exceptions import GatewayRequestError

        raise GatewayRequestError("Payment gateway client is not initialized.")
    link = await payment_links.cancel_active_link(session, org_id, invoice_id, rzp_client)
    await session.commit()
    return link


# --- Proforma invoices (services/proforma_service.py) -------------------------------


@router.post("/{invoice_id}/send", response_model=InvoiceResponse, dependencies=[CAN_WRITE])
async def send_proforma(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> InvoiceResponse:
    """Mark a draft proforma invoice sent to the customer (proformas only)."""
    invoice = await proforma_service.send(session, org_id, invoice_id, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    return invoice


@router.post("/{invoice_id}/cancel", response_model=InvoiceResponse, dependencies=[CAN_WRITE])
async def cancel_proforma(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> InvoiceResponse:
    """Cancel a draft or sent proforma invoice (proformas only: a tax invoice is reversed by a credit note)."""
    invoice = await proforma_service.cancel(session, org_id, invoice_id, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    return invoice


@router.post(
    "/{invoice_id}/convert", response_model=InvoiceResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def convert_proforma(
    invoice_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> InvoiceResponse:
    """
    Turn a proforma invoice into a draft tax invoice with the same lines (taxed again as of today),
    to issue as usual. Both are linked (converted_to_id / converted_from_id) and the proforma is
    marked converted; converting it again is refused (409 PROFORMA_ALREADY_CONVERTED).
    """
    require_idempotency_key(idempotency_key)
    invoice = await proforma_service.convert(session, org_id, user_id, invoice_id, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{invoice.version}"'
    response.headers["Location"] = f"/api/revenue/v1/invoices/{invoice.id}"
    return invoice
