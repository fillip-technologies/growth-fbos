"""
Emailing an issued invoice (or credit/debit note) or a statement to the customer (Money plan 7.7).

Draft: the sender, the customer's contacts (from the CRM, primary ticked), a subject and message.
Send: the PDF attached, the portal link and the invoice's pay link added to the message, handed to
communication's `/internal/emails`, then recorded in `document_emails`.

The row is claimed (`sending`) and committed first, keyed by the caller's Idempotency-Key, so a
second click can't send a second email. The links are made and committed before the email goes: a
Razorpay link is never left made at Razorpay but missing here, and the invoice is not kept locked
while the mail server answers. If the email then fails, the row is marked `failed`, the links stay,
and both are reused next time.
"""
import base64
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
import html
import logging
from typing import AsyncIterator, Optional
import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    EmailAlreadySendingError,
    FinanceServiceError,
    IdempotencyKeyReusedError,
    InvoiceNotFoundError,
    MailUnavailableError,
    NotEmailableError,
    ValidationFailedError,
)
from finance import policies
from finance.money import ZERO, round_money, to_decimal
from finance.receivables import settlement
from models.collection import CollectionCase, CollectionFollowup
from models.document_email import DocumentEmail, utcnow
from models.invoice import Invoice
from schemas.customer_email import (
    CustomerEmailDraft,
    DocumentEmailList,
    DocumentEmailResponse,
    EmailContact,
    EmailSenderInfo,
    InvoiceEmailCreate,
    StatementEmailCreate,
)
from services import (
    collection_service,
    customer_portal,
    customer_statements,
    customers,
    mail_client,
    payment_links,
    pdf_render,
    revenue_client,
)
from services.identity_client import Actor
from services.invoice_service import InvoiceService
from services.razorpay_client import RazorpayClient

logger = logging.getLogger("finance.customer_emails")

# Who a portal link made by the reminder runner is recorded as made by.
SYSTEM_USER_ID = uuid.UUID(int=0)
MAIL_ACCOUNT_MANAGE_PERMISSION = "communication.mail_account.manage"
EMAILABLE_DOC_TYPES = ("tax_invoice", "debit_note", "credit_note")
NOT_EMAILABLE_STATUSES = ("draft", "pending_approval", "cancelled")
DOC_LABELS = {"tax_invoice": "Invoice", "debit_note": "Debit note", "credit_note": "Credit note"}
PORTAL_LINE = "View your invoices and statement online:"
PAY_LINE = "Pay this invoice online:"
# Keys starting like this are the reminder runner's own.
REMINDER_KEY_PREFIX = "reminder:"


def _money(amount: Decimal, currency: str) -> str:
    return f"{currency.upper()} {round_money(to_decimal(amount), currency):,.2f}"


def _date(value: Optional[date]) -> str:
    return value.strftime("%d %b %Y") if value else ""


def _can_use_any(actor: Actor) -> bool:
    return actor.has(MAIL_ACCOUNT_MANAGE_PERMISSION)


async def _sender(actor: Actor) -> EmailSenderInfo:
    client = mail_client.current()
    if client is None:
        return EmailSenderInfo()
    return EmailSenderInfo(**await client.sender(actor.organization_id, actor.user_id, _can_use_any(actor)))


async def _contacts(org_id: uuid.UUID, customer_id: uuid.UUID) -> tuple[list[EmailContact], bool]:
    crm = revenue_client.current()
    found = await crm.contacts(org_id, customer_id) if crm else None
    if found is None:
        return [], False
    contacts = [
        EmailContact(
            name=str(item.get("name") or item["email"]),
            email=str(item["email"]).strip(),
            designation=item.get("designation"),
            is_primary=bool(item.get("is_primary")),
        )
        for item in found
    ]
    return contacts, True


def _primary(contacts: list[EmailContact]) -> Optional[EmailContact]:
    return next((c for c in contacts if c.is_primary), contacts[0] if contacts else None)


def _greeting(contact: Optional[EmailContact]) -> str:
    return f"Dear {contact.name}," if contact else "Dear Sir/Madam,"


async def _company_name(session: AsyncSession, org_id: uuid.UUID, registration_id: Optional[uuid.UUID] = None) -> str:
    org = await pdf_render.letterhead(session, org_id, registration_id)
    return org.name if org else ""


async def _invoice(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice:
    invoice = await session.get(Invoice, invoice_id)
    if invoice is None or invoice.organization_id != org_id or invoice.doc_type not in EMAILABLE_DOC_TYPES:
        raise InvoiceNotFoundError(str(invoice_id))
    return invoice


def _emailable(invoice: Invoice) -> bool:
    return invoice.status not in NOT_EMAILABLE_STATUSES


async def _payable_now(session: AsyncSession, invoice: Invoice) -> Decimal:
    if invoice.doc_type not in payment_links.PAYABLE_DOC_TYPES or invoice.status not in settlement.OPEN_STATUSES:
        return ZERO
    billing = await policies.load_settings(session, invoice.organization_id)
    return round_money(
        await collection_service.amount_to_chase(session, [invoice], billing.collections_on_net), invoice.currency
    )


def _invoice_text(invoice: Invoice, payable: Decimal, contact: Optional[EmailContact], company: str) -> tuple[str, str]:
    label = DOC_LABELS[invoice.doc_type]
    number = invoice.invoice_no or ""
    subject = f"{label} {number} from {company}".replace("  ", " ").strip() if company else f"{label} {number}".strip()
    lines = [_greeting(contact), ""]
    what = f"Please find attached {label.lower()} {number}".rstrip()
    if invoice.issue_date:
        what += f" dated {_date(invoice.issue_date)}"
    what += f" for {_money(invoice.grand_total, invoice.currency)}."
    lines.append(what)
    if payable > ZERO:
        due = f", due by {_date(invoice.due_date)}" if invoice.due_date else ""
        lines.append(f"Amount to pay: {_money(payable, invoice.currency)}{due}.")
    lines += ["", "Regards,", company] if company else ["", "Regards,"]
    return subject, "\n".join(lines).rstrip()


def _with_links(message: str, portal_url: Optional[str], pay_url: Optional[str]) -> tuple[str, list[tuple[str, str]]]:
    """The message with the link lines added (unless already pasted in), and the links for the HTML."""
    links: list[tuple[str, str]] = []
    extra: list[str] = []
    for label, url in ((PAY_LINE, pay_url), (PORTAL_LINE, portal_url)):
        if url and url not in message:
            extra.append(f"{label} {url}")
            links.append((label, url))
    text = message.rstrip() + ("\n\n" + "\n".join(extra) if extra else "")
    return text, links


def _html(message: str, links: list[tuple[str, str]]) -> str:
    paragraphs = "".join(
        f'<p style="margin:0 0 12px;line-height:1.5">{html.escape(block).replace(chr(10), "<br>")}</p>'
        for block in message.split("\n\n")
        if block.strip()
    )
    anchors = "".join(
        f'<p style="margin:0 0 8px;line-height:1.5">{html.escape(label)} '
        f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a></p>'
        for label, url in links
    )
    return (
        '<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#0f172a;max-width:640px">'
        f"{paragraphs}{anchors}</div>"
    )


async def _portal_url(
    session: AsyncSession, actor: Actor, customer_id: uuid.UUID, wanted: bool
) -> Optional[str]:
    if not wanted:
        return None
    existing = await customer_portal.active_link_url(session, actor.organization_id, customer_id)
    if existing:
        return existing
    made = await customer_portal.create_link(session, actor.organization_id, actor.user_id, customer_id)
    return made.url


async def _deliver(
    org_id: uuid.UUID, user_id: Optional[uuid.UUID], can_use_any: bool,
    data: InvoiceEmailCreate | StatementEmailCreate, text: str, links: list[tuple[str, str]],
    attachment: tuple[bytes, str], source: str,
) -> dict:
    client = mail_client.current()
    if client is None:
        raise MailUnavailableError()
    content, file_name = attachment
    return await client.send(
        {
            "to": data.to,
            "cc": data.cc,
            "bcc": data.bcc,
            "subject": data.subject,
            "text": text,
            "html": _html(data.message.rstrip(), links),
            "attachments": [
                {
                    "file_name": file_name,
                    "mime_type": "application/pdf",
                    "content_base64": base64.b64encode(content).decode("ascii"),
                }
            ],
            "organization_id": str(org_id),
            "user_id": str(user_id) if user_id else None,
            "mail_account_id": str(data.mail_account_id) if data.mail_account_id else None,
            "source": source,
            "can_use_any": can_use_any,
        }
    )


def _to_response(row: DocumentEmail) -> DocumentEmailResponse:
    return DocumentEmailResponse(
        id=row.id,
        kind=row.kind,
        customer_id=row.customer_id,
        invoice_id=row.invoice_id,
        period_from=row.period_from,
        period_to=row.period_to,
        currency=row.currency,
        to=row.to_addresses,
        cc=row.cc_addresses,
        bcc=row.bcc_addresses,
        subject=row.subject,
        attachments=row.attachments,
        portal_url_included=row.portal_url_included,
        pay_link_url=row.pay_link_url,
        from_address=row.from_address,
        from_name=row.from_name,
        message_id=row.message_id,
        source=row.source,
        sent_by=row.sent_by,
        sent_at=row.sent_at,
    )


def _refuse_reserved_key(key: str) -> None:
    """A staff send must never take a reminder's key. Case-blind, as the database's unique key may be."""
    if key.lower().startswith(REMINDER_KEY_PREFIX):
        raise ValidationFailedError("Idempotency-Key", f"must not start with '{REMINDER_KEY_PREFIX}'")


async def _previous(
    session: AsyncSession, org_id: uuid.UUID, key: str, *, kind: str, customer_id: uuid.UUID,
    invoice_id: Optional[uuid.UUID] = None, period: Optional[tuple[date, date, str]] = None,
) -> Optional[DocumentEmail]:
    """The email already recorded under this key, which must be about the same document."""
    row = (
        await session.execute(
            select(DocumentEmail).where(
                DocumentEmail.organization_id == org_id, DocumentEmail.idempotency_key == key
            )
        )
    ).scalar_one_or_none()
    if row is not None and (
        (row.kind, row.customer_id, row.invoice_id) != (kind, customer_id, invoice_id)
        or (row.period_from, row.period_to, row.currency) != (period or (None, None, None))
    ):
        raise IdempotencyKeyReusedError()
    return row


async def _claim(
    session: AsyncSession, org_id: uuid.UUID, sent_by: Optional[uuid.UUID],
    data: InvoiceEmailCreate | StatementEmailCreate, key: str,
    previous: Optional[DocumentEmail], *, kind: str, customer_id: uuid.UUID, source: str = "staff",
    invoice_id: Optional[uuid.UUID] = None, period: Optional[tuple[date, date, str]] = None,
) -> uuid.UUID:
    """
    Commit the email as `sending` before anything goes out. Of two requests with one key, only one
    gets here: the other fails on the unique key, or finds the row no longer `failed`.
    """
    values = {
        "to_addresses": data.to,
        "cc_addresses": data.cc,
        "bcc_addresses": data.bcc,
        "subject": data.subject,
        "message": data.message,
        "period_from": period[0] if period else None,
        "period_to": period[1] if period else None,
        "currency": period[2] if period else None,
        "sent_by": sent_by,
        "status": "sending",
    }
    if previous is None:
        row = DocumentEmail(
            organization_id=org_id, customer_id=customer_id, kind=kind, invoice_id=invoice_id,
            idempotency_key=key, attachments=[], source=source, **values,
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise EmailAlreadySendingError() from error
        return row.id
    email_id = previous.id
    taken = await session.execute(
        update(DocumentEmail).where(DocumentEmail.id == email_id, DocumentEmail.status == "failed").values(**values)
    )
    if taken.rowcount != 1:
        raise EmailAlreadySendingError()
    await session.commit()
    return email_id


@asynccontextmanager
async def _failed_unless_sent(session: AsyncSession, email_id: uuid.UUID) -> AsyncIterator[None]:
    """Whatever stops the send, leave the row `failed` so the same key can try again."""
    sent = False
    try:
        yield
        sent = True
    finally:
        if not sent:
            await session.rollback()
            await session.execute(
                update(DocumentEmail).where(DocumentEmail.id == email_id).values(status="failed")
            )
            await session.commit()


async def _mark_sent(
    session: AsyncSession, email_id: uuid.UUID, *, text: str, file_name: str, portal_url: Optional[str],
    pay_url: Optional[str], sent: dict,
) -> DocumentEmailResponse:
    row = await session.get(DocumentEmail, email_id, populate_existing=True)
    row.status = "sent"
    row.message = text
    row.attachments = [file_name]
    row.portal_url_included = bool(portal_url and portal_url in text)
    row.pay_link_url = pay_url if pay_url and pay_url in text else None
    row.from_address = sent.get("from_address")
    row.from_name = sent.get("from_name")
    row.message_id = sent.get("message_id")
    row.sent_at = utcnow()
    await session.commit()
    return _to_response(row)


# --------------------------------------------------------------------------- invoices


async def invoice_draft(session: AsyncSession, actor: Actor, invoice_id: uuid.UUID) -> CustomerEmailDraft:
    org_id = actor.organization_id
    invoice = await _invoice(session, org_id, invoice_id)
    contacts, contacts_available = await _contacts(org_id, invoice.client_id)
    primary = _primary(contacts)
    company = await _company_name(session, org_id, invoice.tax_registration_id)
    payable = await _payable_now(session, invoice)
    subject, message = _invoice_text(invoice, payable, primary, company)
    active = await payment_links.get_active_link(session, org_id, invoice.id)
    return CustomerEmailDraft(
        sender=await _sender(actor),
        contacts=contacts,
        contacts_available=contacts_available,
        to=[primary.email] if primary else [],
        subject=subject,
        message=message,
        emailable=_emailable(invoice),
        attachment_name=pdf_render.safe_pdf_filename(
            {"tax_invoice": "Tax invoice"}.get(invoice.doc_type, DOC_LABELS[invoice.doc_type]), invoice.invoice_no
        ),
        portal_url=await customer_portal.active_link_url(session, org_id, invoice.client_id),
        can_pay_online=payable > ZERO and await customer_portal.gateway_ready(session, org_id),
        pay_link_url=active.short_url if active else None,
    )


async def send_invoice(
    session: AsyncSession, actor: Actor, invoice_id: uuid.UUID, data: InvoiceEmailCreate, key: str,
    rzp_client: Optional[RazorpayClient],
) -> tuple[DocumentEmailResponse, bool]:
    """The email's record, and whether it is an earlier send being repeated (nothing sent now)."""
    _refuse_reserved_key(key)
    org_id = actor.organization_id
    invoice = await _invoice(session, org_id, invoice_id)
    customer_id = invoice.client_id
    previous = await _previous(session, org_id, key, kind="invoice", customer_id=customer_id, invoice_id=invoice_id)
    if previous is not None and previous.status == "sent":
        return _to_response(previous), True
    if not _emailable(invoice):
        raise NotEmailableError(invoice.status)
    if mail_client.current() is None:
        raise MailUnavailableError()
    email_id = await _claim(
        session, org_id, actor.user_id, data, key, previous,
        kind="invoice", customer_id=customer_id, invoice_id=invoice_id,
    )

    async with _failed_unless_sent(session, email_id):
        invoice = await _invoice(session, org_id, invoice_id)
        pay_url: Optional[str] = None
        if (
            data.include_pay_link
            and rzp_client is not None
            and await _payable_now(session, invoice) > ZERO
            and await customer_portal.gateway_ready(session, org_id)
        ):
            link = await payment_links.create_or_replace_link(session, org_id, actor.user_id, invoice_id, rzp_client)
            pay_url = link.short_url
        portal_url = await _portal_url(session, actor, customer_id, data.include_portal_link)
        await session.commit()  # links kept even if the email fails; invoice lock released before the send

        attachment = await InvoiceService.get_invoice_pdf(session, invoice_id, org_id)
        text, links = _with_links(data.message, portal_url, pay_url)
        sent = await _deliver(
            org_id, actor.user_id, _can_use_any(actor), data, text, links, attachment, source="finance.invoice"
        )
    record = await _mark_sent(
        session, email_id, text=text, file_name=attachment[1], portal_url=portal_url, pay_url=pay_url, sent=sent
    )
    return record, False


async def invoice_emails(session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID) -> DocumentEmailList:
    await _invoice(session, org_id, invoice_id)
    rows = (
        await session.execute(
            select(DocumentEmail)
            .where(
                DocumentEmail.organization_id == org_id,
                DocumentEmail.invoice_id == invoice_id,
                DocumentEmail.status == "sent",
            )
            .order_by(DocumentEmail.sent_at.desc())
        )
    ).scalars().all()
    return DocumentEmailList(items=[_to_response(row) for row in rows])


# --------------------------------------------------------------------------- reminders


def _days(count: int) -> str:
    return f"{count} day" if count == 1 else f"{count} days"


async def reminder_email(session: AsyncSession, invoice: Invoice, today: date) -> Optional[InvoiceEmailCreate]:
    """
    The reminder for an unpaid invoice, to the customer's primary contact; None when there is
    nothing to pay or nobody to write to.
    """
    payable = await _payable_now(session, invoice)
    if payable <= ZERO:
        return None
    contacts, _ = await _contacts(invoice.organization_id, invoice.client_id)
    contact = _primary(contacts)
    if contact is None:
        return None
    company = await _company_name(session, invoice.organization_id, invoice.tax_registration_id)
    number = invoice.invoice_no or ""
    overdue = (today - invoice.due_date).days
    if overdue < 0:
        when = f"is due on {_date(invoice.due_date)}, in {_days(-overdue)}"
    elif overdue == 0:
        when = f"is due today, {_date(invoice.due_date)}"
    else:
        when = f"was due on {_date(invoice.due_date)} and is now {_days(overdue)} overdue"
    subject = f"Payment reminder: invoice {number}" + (f" from {company}" if company else "")
    lines = [
        _greeting(contact),
        "",
        f"This is a reminder that invoice {number} {when}.",
        f"Amount to pay: {_money(payable, invoice.currency)}.",
        "",
        "If you have already paid, please ignore this message.",
        "",
        "Regards,",
    ] + ([company] if company else [])
    return InvoiceEmailCreate(
        to=[contact.email], subject=" ".join(subject.split())[:255], message="\n".join(lines)
    )


async def _reminder_links(
    session: AsyncSession, invoice: Invoice, rzp_client: Optional[RazorpayClient]
) -> tuple[Optional[str], Optional[str]]:
    """(pay link, portal link), each left out if it can't be made: the reminder still goes."""
    org_id, invoice_id, customer_id = invoice.organization_id, invoice.id, invoice.client_id
    pay_url: Optional[str] = None
    portal_url: Optional[str] = None
    if rzp_client is not None and await customer_portal.gateway_ready(session, org_id):
        try:
            pay_url = (await payment_links.create_or_replace_link(session, org_id, None, invoice_id, rzp_client)).short_url
            await session.commit()
        except FinanceServiceError as error:
            await session.rollback()
            logger.warning("No pay link in the reminder for invoice %s: %s", invoice_id, error.detail)
    try:
        portal_url = await customer_portal.active_link_url(session, org_id, customer_id)
        if portal_url is None:
            made = await customer_portal.create_link(session, org_id, SYSTEM_USER_ID, customer_id)
            portal_url = made.url
        await session.commit()
    except FinanceServiceError as error:
        await session.rollback()
        logger.warning("No portal link in the reminder for invoice %s: %s", invoice_id, error.detail)
    return pay_url, portal_url


async def send_reminder(
    session: AsyncSession, org_id: uuid.UUID, invoice_id: uuid.UUID, data: InvoiceEmailCreate, key: str,
    rzp_client: Optional[RazorpayClient], *, follow_up: Optional[CollectionFollowup], level: int,
) -> None:
    """
    Send one reminder stage. The caller's claim on the invoice is committed with the `sending`
    row; the follow-up and the case's dunning level are committed with `sent`.
    """
    invoice = await _invoice(session, org_id, invoice_id)
    customer_id = invoice.client_id
    previous = await _previous(session, org_id, key, kind="invoice", customer_id=customer_id, invoice_id=invoice_id)
    email_id = await _claim(
        session, org_id, None, data, key, previous, kind="invoice", customer_id=customer_id,
        invoice_id=invoice_id, source="reminder",
    )

    async with _failed_unless_sent(session, email_id):
        pay_url, portal_url = await _reminder_links(session, await _invoice(session, org_id, invoice_id), rzp_client)
        attachment = await InvoiceService.get_invoice_pdf(session, invoice_id, org_id)
        text, links = _with_links(data.message, portal_url, pay_url)
        sent = await _deliver(org_id, None, False, data, text, links, attachment, source="finance.reminder")
    if follow_up is not None:
        session.add(follow_up)
        live = await session.get(CollectionCase, follow_up.case_id, populate_existing=True)
        if live is not None:
            live.dunning_level = max(live.dunning_level, level)
    await _mark_sent(
        session, email_id, text=text, file_name=attachment[1], portal_url=portal_url, pay_url=pay_url, sent=sent
    )


# --------------------------------------------------------------------------- statements


async def statement_draft(
    session: AsyncSession, actor: Actor, customer_id: uuid.UUID,
    period_from: Optional[date], period_to: Optional[date], currency: Optional[str],
) -> CustomerEmailDraft:
    org_id = actor.organization_id
    statement = await customer_statements.build_statement(session, org_id, customer_id, period_from, period_to, currency)
    contacts, contacts_available = await _contacts(org_id, customer_id)
    primary = _primary(contacts)
    company = await _company_name(session, org_id)
    lines = [
        _greeting(primary),
        "",
        f"Please find attached your statement of account for {_date(statement.from_date)} to {_date(statement.to_date)}.",
        f"Balance as of {_date(statement.to_date)}: {_money(statement.closing_balance, statement.currency)}.",
        "",
        "Regards,",
    ] + ([company] if company else [])
    return CustomerEmailDraft(
        sender=await _sender(actor),
        contacts=contacts,
        contacts_available=contacts_available,
        to=[primary.email] if primary else [],
        subject=f"Statement of account from {company}" if company else "Statement of account",
        message="\n".join(lines),
        emailable=True,
        attachment_name=customer_statements.statement_filename(
            statement.customer.name, statement.from_date, statement.to_date
        ),
        portal_url=await customer_portal.active_link_url(session, org_id, customer_id),
    )


async def send_statement(
    session: AsyncSession, actor: Actor, customer_id: uuid.UUID, data: StatementEmailCreate, key: str
) -> tuple[DocumentEmailResponse, bool]:
    _refuse_reserved_key(key)
    org_id = actor.organization_id
    statement = await customer_statements.build_statement(
        session, org_id, customer_id, data.period_from, data.period_to, data.currency
    )
    period = (statement.from_date, statement.to_date, statement.currency)
    previous = await _previous(session, org_id, key, kind="statement", customer_id=customer_id, period=period)
    if previous is not None and previous.status == "sent":
        return _to_response(previous), True
    if mail_client.current() is None:
        raise MailUnavailableError()
    email_id = await _claim(
        session, org_id, actor.user_id, data, key, previous, kind="statement", customer_id=customer_id,
        period=period,
    )

    async with _failed_unless_sent(session, email_id):
        portal_url = await _portal_url(session, actor, customer_id, data.include_portal_link)
        await session.commit()

        attachment = await customer_statements.statement_pdf(
            session, org_id, customer_id, statement.from_date, statement.to_date, statement.currency
        )
        text, links = _with_links(data.message, portal_url, None)
        sent = await _deliver(
            org_id, actor.user_id, _can_use_any(actor), data, text, links, attachment, source="finance.statement"
        )
    record = await _mark_sent(
        session, email_id, text=text, file_name=attachment[1], portal_url=portal_url, pay_url=None, sent=sent
    )
    return record, False


async def customer_emails(session: AsyncSession, org_id: uuid.UUID, customer_id: uuid.UUID) -> DocumentEmailList:
    await customers.get(session, org_id, customer_id)
    rows = (
        await session.execute(
            select(DocumentEmail)
            .where(
                DocumentEmail.organization_id == org_id,
                DocumentEmail.customer_id == customer_id,
                DocumentEmail.status == "sent",
            )
            .order_by(DocumentEmail.sent_at.desc())
        )
    ).scalars().all()
    return DocumentEmailList(items=[_to_response(row) for row in rows])
