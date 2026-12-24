"""Request and response schemas for company announcements (author/manager and reader views)."""

import re
import uuid
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

AnnouncementLabel = Literal["info", "important", "must_read"]
AnnouncementStatus = Literal["draft", "scheduled", "published", "ended", "withdrawn"]
AudienceKind = Literal["everyone", "units", "people"]
ReaderFilter = Literal["read", "unread", "confirmed", "unconfirmed"]
ReaderState = Literal["current", "past"]

_TITLE_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MESSAGE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _check_title(value: str) -> str:
    if _TITLE_CONTROL.search(value):
        raise ValueError("Title must not contain control characters.")
    stripped = value.strip()
    if not stripped:
        raise ValueError("Title is required.")
    return stripped


def _check_message(value: str) -> str:
    if _MESSAGE_CONTROL.search(value):
        raise ValueError("Message must not contain control characters.")
    if not value.strip():
        raise ValueError("Message is required.")
    return value


UTCDateTime = Annotated[datetime, AfterValidator(_ensure_utc)]
OptionalUTCDateTime = Annotated[Optional[datetime], AfterValidator(lambda v: _ensure_utc(v) if v is not None else None)]
CleanTitle = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_check_title)]
CleanMessage = Annotated[str, Field(min_length=1, max_length=5000), AfterValidator(_check_message)]


class AudienceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audience_kind: AudienceKind
    audience_unit_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)
    audience_user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=5000)

    @model_validator(mode="after")
    def _validate_audience(self) -> "AudienceInput":
        if self.audience_kind == "units" and not self.audience_unit_ids:
            raise ValueError("Choose at least one unit for a unit audience.")
        if self.audience_kind == "people" and not self.audience_user_ids:
            raise ValueError("Choose at least one person for a people audience.")
        return self


class AnnouncementCreate(AudienceInput):
    title: CleanTitle
    message: CleanMessage
    label: AnnouncementLabel = "info"
    publish_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None


class AnnouncementUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[CleanTitle] = None
    message: Optional[CleanMessage] = None
    label: Optional[AnnouncementLabel] = None
    audience_kind: Optional[AudienceKind] = None
    audience_unit_ids: Optional[list[uuid.UUID]] = Field(default=None, max_length=500)
    audience_user_ids: Optional[list[uuid.UUID]] = Field(default=None, max_length=5000)
    publish_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    confirm_again: bool = False


class AnnouncementPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    publish_at: Optional[datetime] = None


class AnnouncementFileUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_name: str = Field(..., min_length=1, max_length=255)
    content_base64: str = Field(..., min_length=1)


class AnnouncementFileOut(BaseModel):
    id: uuid.UUID
    name: str
    mime_type: str
    size_bytes: int
    uploaded_at: UTCDateTime


class AnnouncementFileLinkOut(BaseModel):
    url: str
    expires_at: str
    file_name: str


class AnnouncementTotals(BaseModel):
    recipients: int
    read: int
    confirmed: int


class AnnouncementOut(BaseModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    title: str
    message: str
    label: AnnouncementLabel
    status: AnnouncementStatus
    audience_kind: AudienceKind
    audience_unit_ids: list[uuid.UUID]
    audience_user_ids: list[uuid.UUID]
    expanded_unit_ids: list[uuid.UUID]
    without_login_count: Optional[int] = None
    publish_at: OptionalUTCDateTime = None
    published_at: OptionalUTCDateTime = None
    ends_at: OptionalUTCDateTime = None
    ended_at: OptionalUTCDateTime = None
    version: int
    confirm_version: int
    edited_at: OptionalUTCDateTime = None
    author_user_id: uuid.UUID
    author_name: str
    files: list[AnnouncementFileOut] = Field(default_factory=list)
    totals: Optional[AnnouncementTotals] = None
    created_at: UTCDateTime
    updated_at: UTCDateTime


class AudiencePreviewResponse(BaseModel):
    recipient_count: int
    without_login_count: Optional[int] = None


class AnnouncementReaderOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    name: Optional[str] = None
    joined_later: bool
    notified_at: OptionalUTCDateTime = None
    first_read_at: OptionalUTCDateTime = None
    confirmed_at: OptionalUTCDateTime = None
    confirmed_version: Optional[int] = None
    is_confirmed: bool
    last_reminded_at: OptionalUTCDateTime = None


class AnnouncementReadersPage(BaseModel):
    data: list[AnnouncementReaderOut]
    totals: AnnouncementTotals
    next_cursor: Optional[str] = None
    has_more: bool = False
    limit: int = 25


class RemindResponse(BaseModel):
    reminded: int


class ReaderAnnouncementOut(BaseModel):
    """Reader-facing announcement shape: never contains audience lists or counts."""

    id: uuid.UUID
    title: str
    message: str
    label: AnnouncementLabel
    status: Literal["published", "ended"]
    published_at: OptionalUTCDateTime = None
    ends_at: OptionalUTCDateTime = None
    ended_at: OptionalUTCDateTime = None
    version: int
    confirm_version: int
    edited_at: OptionalUTCDateTime = None
    author_name: str
    files: list[AnnouncementFileOut] = Field(default_factory=list)
    first_read_at: OptionalUTCDateTime = None
    confirmed_at: OptionalUTCDateTime = None
    confirmed_version: Optional[int] = None
    needs_confirmation: bool = False
    created_at: UTCDateTime
