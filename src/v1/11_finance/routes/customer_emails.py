"""
Emailing invoices and statements to customers (Money plan step 7.7), draft-then-send like the
CRM's quotation emails:
- `GET /invoices/{id}/email-draft`, `POST /invoices/{id}/emails`, `GET /invoices/{id}/emails`;
- `GET /customers/{id}/statement/email-draft`, `POST /customers/{id}/statement/emails`;
- `GET /customers/{id}/emails`: every invoice and statement email the customer was sent;
- `GET`/`PUT /customers/{id}/reminder-settings`: the customer's opt-out from payment reminders.
Both POSTs need an `Idempotency-Key`: a repeat answers 200 with the first record and sends nothing.
"""
from datetime import date
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import (
    CurrentActor,
    DatabaseSession,
    OrgId,
    get_razorpay_client,
    require_idempotency_key,
    require_permission,
)
import permissions
from schemas.customer_email import (
    CustomerEmailDraft,
    DocumentEmailList,
    DocumentEmailResponse,
    InvoiceEmailCreate,
    ReminderSettings,
    StatementEmailCreate,
)
from services import customer_emails, customers
from services.razorpay_client import RazorpayClient

CAN_READ = Depends(require_permission(permissions.INVOICE_READ))
CAN_WRITE = Depends(require_permission(permissions.INVOICE_WRITE))
CAN_READ_COLLECTIONS = Depends(require_permission(permissions.COLLECTION_READ))
CAN_WRITE_COLLECTIONS = Depends(require_permission(permissions.COLLECTION_WRITE))
RzpClient = Annotated[Optional[RazorpayClient], Depends(get_razorpay_client)]
# One key per opening of the send form: repeating it never sends twice (200 with the first record).
IdempotencyKey = Annotated[Optional[str], Header(alias="Idempotency-Key", max_length=100)]

router = APIRouter(tags=["customer emails"])


@router.get(
    "/invoices/{invoice_id}/email-draft",
    response_model=CustomerEmailDraft,
    dependencies=[CAN_READ],
    summary="What the send-by-email form starts from: sender, the customer's contacts, subject, message, links",
)
async def get_invoice_email_draft(invoice_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> CustomerEmailDraft:
    return await customer_emails.invoice_draft(session, actor, invoice_id)


@router.post(
    "/invoices/{invoice_id}/emails",
    response_model=DocumentEmailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
    summary="Email the invoice's PDF to the customer, with the portal and pay links",
)
async def email_invoice(
    invoice_id: uuid.UUID,
    payload: InvoiceEmailCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    rzp_client: RzpClient,
    response: Response,
    idempotency_key: IdempotencyKey = None,
) -> DocumentEmailResponse:
    key = require_idempotency_key(idempotency_key)
    sent, repeated = await customer_emails.send_invoice(session, actor, invoice_id, payload, key, rzp_client)
    if repeated:
        response.status_code = status.HTTP_200_OK
    return sent


@router.get(
    "/invoices/{invoice_id}/emails",
    response_model=DocumentEmailList,
    dependencies=[CAN_READ],
    summary="Emails sent about this invoice, newest first",
)
async def list_invoice_emails(invoice_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> DocumentEmailList:
    return await customer_emails.invoice_emails(session, org_id, invoice_id)


@router.get(
    "/customers/{customer_id}/statement/email-draft",
    response_model=CustomerEmailDraft,
    dependencies=[CAN_READ],
    summary="What the email-statement form starts from",
)
async def get_statement_email_draft(
    customer_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    from_date: Optional[date] = Query(None, alias="from"),
    to_date: Optional[date] = Query(None, alias="to"),
    currency: Optional[str] = Query(None, min_length=3, max_length=3),
) -> CustomerEmailDraft:
    return await customer_emails.statement_draft(session, actor, customer_id, from_date, to_date, currency)


@router.post(
    "/customers/{customer_id}/statement/emails",
    response_model=DocumentEmailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
    summary="Email the customer's statement of account (PDF attached, portal link in the message)",
)
async def email_statement(
    customer_id: uuid.UUID,
    payload: StatementEmailCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    response: Response,
    idempotency_key: IdempotencyKey = None,
) -> DocumentEmailResponse:
    key = require_idempotency_key(idempotency_key)
    sent, repeated = await customer_emails.send_statement(session, actor, customer_id, payload, key)
    if repeated:
        response.status_code = status.HTTP_200_OK
    return sent


@router.get(
    "/customers/{customer_id}/emails",
    response_model=DocumentEmailList,
    dependencies=[CAN_READ],
    summary="Invoice and statement emails the customer was sent, newest first",
)
async def list_customer_emails(customer_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> DocumentEmailList:
    return await customer_emails.customer_emails(session, org_id, customer_id)


@router.get(
    "/customers/{customer_id}/reminder-settings",
    response_model=ReminderSettings,
    dependencies=[CAN_READ_COLLECTIONS],
    summary="Whether the customer gets payment reminders",
)
async def get_reminder_settings(customer_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> ReminderSettings:
    customer = await customers.get(session, org_id, customer_id)
    return ReminderSettings(opted_out=customer.reminders_opted_out)


@router.put(
    "/customers/{customer_id}/reminder-settings",
    response_model=ReminderSettings,
    dependencies=[CAN_WRITE_COLLECTIONS],
    summary="Stop or resume payment reminders to the customer",
)
async def update_reminder_settings(
    customer_id: uuid.UUID, payload: ReminderSettings, session: DatabaseSession, org_id: OrgId
) -> ReminderSettings:
    customer = await customers.get(session, org_id, customer_id)
    customer.reminders_opted_out = payload.opted_out
    await session.commit()
    return payload
