"""
Customer portal (Money plan step 7.6).

Staff: `/customers/{customer_id}/portal-links` (list, make, revoke).
Public, no login: `/public/portal/{token}/...`. The token decides the company and the customer;
nothing in these routes reads the caller's identity. Every public path is listed in
`tests/test_permissions.py::OPEN_PATHS`.
"""
from datetime import date
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import DatabaseSession, OrgId, UserId, get_razorpay_client, require_permission
import permissions
from schemas.portal import (
    PortalInvoiceList,
    PortalLinkList,
    PortalLinkResponse,
    PortalPaymentLink,
    PortalSummary,
)
from services import customer_portal, customer_statements
from services.invoice_service import InvoiceService
from services.razorpay_client import RazorpayClient

CAN_READ = Depends(require_permission(permissions.INVOICE_READ))
CAN_WRITE = Depends(require_permission(permissions.INVOICE_WRITE))
RzpClient = Annotated[Optional[RazorpayClient], Depends(get_razorpay_client)]
PDF_RESPONSES = {200: {"content": {"application/pdf": {}}, "description": "PDF"}}

staff_router = APIRouter(prefix="/customers", tags=["customer portal"])
public_router = APIRouter(prefix="/public/portal", tags=["customer portal (public)"])


def _pdf(content: bytes, filename: str) -> Response:
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"', "Cache-Control": "no-store"},
    )


# --------------------------------------------------------------------------- staff


@staff_router.get(
    "/{customer_id}/portal-links",
    response_model=PortalLinkList,
    dependencies=[CAN_READ],
    summary="The customer's portal links, newest first (the active one carries its URL)",
)
async def list_portal_links(customer_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> PortalLinkList:
    return await customer_portal.list_links(session, org_id, customer_id)


@staff_router.post(
    "/{customer_id}/portal-links",
    response_model=PortalLinkResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
    summary="Make a portal link for the customer (revokes the one they had)",
)
async def create_portal_link(
    customer_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> PortalLinkResponse:
    link = await customer_portal.create_link(session, org_id, user_id, customer_id)
    await session.commit()
    return link


@staff_router.delete(
    "/{customer_id}/portal-links/{link_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_WRITE],
    summary="Revoke a portal link (it stops working at once)",
)
async def revoke_portal_link(
    customer_id: uuid.UUID, link_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> Response:
    await customer_portal.revoke_link(session, org_id, user_id, customer_id, link_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- public


@public_router.get("/{token}", response_model=PortalSummary, summary="What the customer owes, per currency")
async def portal_summary(token: str, session: DatabaseSession) -> PortalSummary:
    link = await customer_portal.resolve(session, token, count_open=True)
    result = await customer_portal.summary(session, link)
    await session.commit()
    return result


@public_router.get("/{token}/invoices", response_model=PortalInvoiceList, summary="The customer's issued invoices and notes")
async def portal_invoices(
    token: str,
    session: DatabaseSession,
    open_only: bool = Query(False, alias="open"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> PortalInvoiceList:
    link = await customer_portal.resolve(session, token)
    result = await customer_portal.list_invoices(session, link, open_only=open_only, limit=limit, offset=offset)
    await session.commit()
    return result


@public_router.get("/{token}/invoices/{invoice_id}/pdf", response_model=None, responses=PDF_RESPONSES)
async def portal_invoice_pdf(token: str, invoice_id: uuid.UUID, session: DatabaseSession) -> Response:
    link = await customer_portal.resolve(session, token)
    invoice = await customer_portal.visible_invoice(session, link, invoice_id)
    content, filename = await InvoiceService.get_invoice_pdf(session, invoice.id, link.organization_id)
    await session.commit()
    return _pdf(content, filename)


@public_router.get("/{token}/statement.pdf", response_model=None, responses=PDF_RESPONSES)
async def portal_statement_pdf(
    token: str,
    session: DatabaseSession,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    currency: Optional[str] = Query(None, min_length=3, max_length=3),
) -> Response:
    link = await customer_portal.resolve(session, token)
    content, filename = await customer_statements.statement_pdf(
        session, link.organization_id, link.customer_id, from_date, to_date, currency
    )
    await session.commit()
    return _pdf(content, filename)


@public_router.post(
    "/{token}/invoices/{invoice_id}/payment-link",
    response_model=PortalPaymentLink,
    summary="The link to pay this invoice online (made, or reused while the amount is unchanged)",
)
async def portal_payment_link(
    token: str, invoice_id: uuid.UUID, session: DatabaseSession, rzp_client: RzpClient
) -> PortalPaymentLink:
    link = await customer_portal.resolve(session, token)
    result = await customer_portal.pay_link(session, link, invoice_id, rzp_client)
    await session.commit()
    return result
