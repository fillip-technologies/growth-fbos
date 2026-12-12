from datetime import datetime, timezone
from typing import Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.emails import MailAccountOption, _check_addresses

ALLOWED_SMTP_PORTS = {25, 465, 587, 2525}


def _reject_crlf(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError("must not contain line breaks")
    return value


def _clean_required_text(value: str) -> str:
    _reject_crlf(value)
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("must not be empty")
    return cleaned


def _clean_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    _reject_crlf(value)
    cleaned = value.strip()
    return cleaned or None


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """MySQL hands back naive datetimes stored in UTC; tag them so clients render UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


class AssignableUser(BaseModel):
    id: uuid.UUID
    name: str


class AssignableUsersResponse(BaseModel):
    data: list[AssignableUser]
    has_more: bool = False


class MailAccountBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("host", check_fields=False)
    @classmethod
    def _validate_host(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _clean_required_text(value).lower()

    @field_validator("port", check_fields=False)
    @classmethod
    def _validate_port(cls, value: Optional[int]) -> Optional[int]:
        if value is not None and value not in ALLOWED_SMTP_PORTS:
            raise ValueError(f"port must be one of {sorted(ALLOWED_SMTP_PORTS)}")
        return value

    @field_validator("name", "from_name", check_fields=False)
    @classmethod
    def _validate_names(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _clean_required_text(value)

    @field_validator("username", "description", check_fields=False)
    @classmethod
    def _validate_optional_texts(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)

    @field_validator("from_address", check_fields=False)
    @classmethod
    def _validate_from_address(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _check_addresses([value])[0]

    @field_validator("reply_to", check_fields=False)
    @classmethod
    def _validate_reply_to(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        return _check_addresses([value])[0]


class MailAccountCreate(MailAccountBase):
    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = Field(None, max_length=255)
    host: str = Field(..., min_length=1, max_length=255)
    port: int
    encryption: Literal["tls", "ssl", "none"]
    username: Optional[str] = Field(None, max_length=255)
    password: Optional[str] = Field(None, max_length=500)
    from_name: str = Field(..., min_length=1, max_length=255)
    from_address: str = Field(..., max_length=255)
    reply_to: Optional[str] = Field(None, max_length=255)
    is_default: bool = False
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)

    @field_validator("password")
    @classmethod
    def _normalize_password(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value == "":
            return None
        return value


class MailAccountUpdate(MailAccountBase):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = Field(None, max_length=255)
    host: Optional[str] = Field(None, min_length=1, max_length=255)
    port: Optional[int] = None
    encryption: Optional[Literal["tls", "ssl", "none"]] = None
    username: Optional[str] = Field(None, max_length=255)
    password: Optional[str] = Field(None, min_length=1, max_length=500)
    from_name: Optional[str] = Field(None, min_length=1, max_length=255)
    from_address: Optional[str] = Field(None, max_length=255)
    reply_to: Optional[str] = Field(None, max_length=255)
    is_default: Optional[bool] = None
    status: Optional[Literal["active", "paused"]] = None
    user_ids: Optional[list[uuid.UUID]] = Field(None, max_length=500)


class MailAccountResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str] = None
    host: str
    port: int
    encryption: str
    username: Optional[str] = None
    has_password: bool
    from_name: str
    from_address: str
    reply_to: Optional[str] = None
    is_default: bool
    status: str
    last_tested_at: Optional[datetime] = None
    last_test_ok: Optional[bool] = None
    last_test_error: Optional[str] = None
    users: list[AssignableUser] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @field_validator("last_tested_at", "created_at", "updated_at")
    @classmethod
    def _utc_dates(cls, value: Optional[datetime]) -> Optional[datetime]:
        return _as_utc(value)


class MailAccountMineResponse(BaseModel):
    data: list[MailAccountOption]


class MailAccountUsers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)


class MailAccountTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: Optional[str] = None

    @field_validator("to")
    @classmethod
    def _validate_to(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        return _check_addresses([value])[0]


class MailAccountTestResult(BaseModel):
    ok: bool
    error: Optional[str] = None
    tested_at: datetime

    @field_validator("tested_at")
    @classmethod
    def _utc_tested_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        return _as_utc(value)


class AttachmentMeta(BaseModel):
    file_name: str
    mime_type: str
    size_bytes: int


class MailMessageSummary(BaseModel):
    id: uuid.UUID
    mail_account_id: Optional[uuid.UUID] = None
    mail_account_name: Optional[str] = None
    sent_by_user_id: Optional[uuid.UUID] = None
    sent_by_name: Optional[str] = None
    source: str
    from_address: str
    to_addresses: list[str]
    cc_addresses: list[str]
    bcc_addresses: list[str]
    subject: str
    attachments_meta: list[AttachmentMeta] = Field(default_factory=list)
    status: str
    error_message: Optional[str] = None
    sent_at: datetime

    @field_validator("sent_at")
    @classmethod
    def _utc_sent_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        return _as_utc(value)


class MailMessageDetail(MailMessageSummary):
    from_name: str
    reply_to: Optional[str] = None
    body_text: str
    body_html: Optional[str] = None
    message_id: Optional[str] = None
