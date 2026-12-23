"""
Emailing an invoice or a statement to the customer (Money plan step 7.7).

Same draft-then-send shape as the CRM's quotation emails (`EmailSenderInfo`, `EmailContact`,
`to/cc/bcc/subject/message/mail_account_id`), so the console reuses that form. Money adds the
two links it can put in the email: the customer's portal and the invoice's online payment link.
"""
from datetime import date, datetime
import re
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Deliberately loose: the mail server is the real judge, this only catches typing slips.
EMAIL_PATTERN = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def _clean_addresses(addresses: list[str]) -> list[str]:
    cleaned: list[str] = []
    for address in (a.strip() for a in addresses):
        if not EMAIL_PATTERN.match(address):
            raise ValueError(f"'{address}' is not an email address")
        if address.lower() not in {a.lower() for a in cleaned}:
            cleaned.append(address)
    return cleaned


class _EmailBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: list[str] = Field(..., min_length=1, max_length=50)
    cc: list[str] = Field(default_factory=list, max_length=50)
    bcc: list[str] = Field(default_factory=list, max_length=50)
    subject: str = Field(..., min_length=1, max_length=255)
    message: str = Field(..., min_length=1, max_length=20000)
    mail_account_id: Optional[uuid.UUID] = None
    # Add the customer's portal link (made if they have none).
    include_portal_link: bool = True

    @field_validator("to", "cc", "bcc")
    @classmethod
    def _addresses(cls, value: list[str]) -> list[str]:
        return _clean_addresses(value)

    @field_validator("subject")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("must not contain line breaks")
        return value


class InvoiceEmailCreate(_EmailBase):
    """POST /invoices/{id}/emails: the invoice's PDF goes attached."""

    # Add the link to pay this invoice online (made or reused); ignored when it can't be paid online.
    include_pay_link: bool = True


class StatementEmailCreate(_EmailBase):
    """POST /customers/{id}/statement/emails: the statement's PDF goes attached."""

    period_from: Optional[date] = None
    period_to: Optional[date] = None
    currency: Optional[str] = Field(None, min_length=3, max_length=3)


class ReminderSettings(BaseModel):
    """Whether payment reminders go to this customer (Money plan step 7.8)."""

    model_config = ConfigDict(extra="forbid")

    opted_out: bool


class SenderAccount(BaseModel):
    id: uuid.UUID
    name: str
    from_name: str
    from_address: str
    is_default: bool = False


class EmailSenderInfo(BaseModel):
    address: Optional[str] = None
    name: str = ""
    enabled: bool = False
    accounts: list[SenderAccount] = Field(default_factory=list)
    default_account_id: Optional[uuid.UUID] = None


class EmailContact(BaseModel):
    name: str
    email: str
    designation: Optional[str] = None
    is_primary: bool = False


class CustomerEmailDraft(BaseModel):
    """What the send-by-email form starts from."""

    sender: EmailSenderInfo
    contacts: list[EmailContact]
    # False when the customer's contacts could not be read just now (type the address instead).
    contacts_available: bool = True
    to: list[str]
    subject: str
    message: str
    emailable: bool
    attachment_name: str
    # The customer's live portal link, if they have one (sending can make one).
    portal_url: Optional[str] = None
    # Invoices only: whether a pay link can go in, and the live one if already made.
    can_pay_online: bool = False
    pay_link_url: Optional[str] = None


class DocumentEmailResponse(BaseModel):
    id: uuid.UUID
    kind: Literal["invoice", "statement"]
    customer_id: uuid.UUID
    invoice_id: Optional[uuid.UUID] = None
    period_from: Optional[date] = None
    period_to: Optional[date] = None
    currency: Optional[str] = None
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    attachments: list[str]
    portal_url_included: bool
    pay_link_url: Optional[str] = None
    from_address: Optional[str] = None
    from_name: Optional[str] = None
    message_id: Optional[str] = None
    source: str
    sent_by: Optional[uuid.UUID] = None
    sent_at: datetime


class DocumentEmailList(BaseModel):
    items: list[DocumentEmailResponse] = Field(default_factory=list)
