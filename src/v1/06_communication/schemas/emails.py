import re
import uuid
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Deliberately loose: the mail server is the real judge, this only catches typing slips.
EMAIL_PATTERN = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MAX_RECIPIENTS = 50


def _check_addresses(addresses: list[str]) -> list[str]:
    cleaned: list[str] = []
    for address in addresses:
        address = address.strip()
        if not EMAIL_PATTERN.match(address):
            raise ValueError(f"'{address}' is not an email address")
        if address.lower() not in {a.lower() for a in cleaned}:
            cleaned.append(address)
    return cleaned


def _no_crlf(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError("must not contain line breaks")
    return value


class EmailAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    mime_type: str = Field("application/octet-stream", max_length=255)
    content_base64: str

    @field_validator("file_name", "mime_type")
    @classmethod
    def _header_safe(cls, value: str) -> str:
        return _no_crlf(value)


class EmailContent(BaseModel):
    """Shared outbound email body, recipients and attachments."""

    model_config = ConfigDict(extra="forbid")

    to: list[str] = Field(..., min_length=1, max_length=MAX_RECIPIENTS)
    cc: list[str] = Field(default_factory=list, max_length=MAX_RECIPIENTS)
    bcc: list[str] = Field(default_factory=list, max_length=MAX_RECIPIENTS)
    reply_to: Optional[str] = None
    subject: str = Field(..., min_length=1, max_length=255)
    text: str = Field(..., min_length=1)
    html: Optional[str] = None
    attachments: list[EmailAttachment] = Field(default_factory=list, max_length=20)

    @field_validator("to", "cc", "bcc")
    @classmethod
    def _addresses(cls, value: list[str]) -> list[str]:
        return _check_addresses(value)

    @field_validator("reply_to")
    @classmethod
    def _reply_to(cls, value: Optional[str]) -> Optional[str]:
        return _check_addresses([value])[0] if value else None

    @field_validator("subject")
    @classmethod
    def _subject_no_crlf(cls, value: str) -> str:
        return _no_crlf(value)


class EmailCreate(EmailContent):
    """One email to send now (POST /internal/emails)."""

    organization_id: Optional[uuid.UUID] = None
    user_id: Optional[uuid.UUID] = None
    mail_account_id: Optional[uuid.UUID] = None
    source: str = Field("internal", max_length=50)
    can_use_any: bool = False
    log_body: bool = True


class MailSend(EmailContent):
    """One email composed by a user through a Mail Controller account (POST /mails)."""

    mail_account_id: uuid.UUID


class MailAccountOption(BaseModel):
    id: uuid.UUID
    name: str
    from_name: str
    from_address: str
    reply_to: Optional[str] = None
    is_default: bool = False


class EmailSender(BaseModel):
    address: Optional[str] = None
    name: str
    enabled: bool
    accounts: list[MailAccountOption] = Field(default_factory=list)
    default_account_id: Optional[uuid.UUID] = None


class EmailSent(BaseModel):
    message_id: str
    from_address: str
    from_name: str
    recipients: int
    mail_account_id: Optional[uuid.UUID] = None
