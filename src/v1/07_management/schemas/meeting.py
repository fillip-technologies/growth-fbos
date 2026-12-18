import re
import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.common import UserRef

# Deliberately loose: matches 02_revenue/schemas/customer_email.py without requiring email-validator.
EMAIL_PATTERN = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")

MeetingKind = Literal["internal", "client", "board", "review"]
MeetingStatus = Literal["scheduled", "held", "minutes_review", "approved", "cancelled"]
AttendeeRole = Literal["chair", "minute_taker", "member", "guest"]
AttendanceStatus = Literal["invited", "present", "absent", "apologies"]
SeriesFrequency = Literal["weekly", "monthly"]
RelatedType = Literal[
    "revenue.client",
    "revenue.lead",
    "revenue.opportunity",
    "revenue.contract",
    "delivery.work_unit",
    "management.goal",
    "management.initiative",
    "management.committee",
]
ActionPriority = Literal["p1", "p2", "p3", "p4"]
ActionStatus = Literal["open", "in_progress", "done", "dropped"]
MineFilter = Literal["needs_approval", "action_items"]


def normalize_email(raw: str) -> str:
    value = raw.strip().lower()
    if "\r" in value or "\n" in value or not EMAIL_PATTERN.match(value):
        raise ValueError(f"'{raw}' is not a valid email address")
    return value


class AttendeeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: Optional[uuid.UUID] = None
    external_name: Optional[str] = Field(None, min_length=1, max_length=255)
    external_email: Optional[str] = Field(None, max_length=255)
    external_company: Optional[str] = Field(None, max_length=255)
    role: Optional[AttendeeRole] = None

    @field_validator("external_name", "external_company")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("external_email")
    @classmethod
    def _validate_email(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        return normalize_email(cleaned)

    @model_validator(mode="after")
    def _exactly_one_identity(self) -> "AttendeeInput":
        has_user = self.user_id is not None
        has_email = self.external_email is not None
        if has_user == has_email:
            raise ValueError("Provide either user_id or external_email, never both or neither.")
        if has_email and self.role in ("chair", "minute_taker", "member"):
            raise ValueError("External guests cannot hold an internal attendee role.")
        if has_user and self.role == "guest":
            raise ValueError("Internal users cannot use role 'guest'.")
        if has_user and (self.external_name is not None or self.external_company is not None):
            raise ValueError("External guest fields are only valid when external_email is set.")
        return self


class AttendeesSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attendees: list[AttendeeInput] = Field(default_factory=list)


class AgendaItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Optional[uuid.UUID] = None
    title: str = Field(..., min_length=1, max_length=255)
    presenter_user_id: Optional[uuid.UUID] = None
    duration_minutes: Optional[int] = Field(None, ge=1, le=1440)
    standing: bool = False

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Agenda title must not be blank.")
        return cleaned


class AgendaSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AgendaItemInput] = Field(default_factory=list)


class MeetingRepeatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frequency: SeriesFrequency
    interval: int = Field(1, ge=1, le=12)
    weekday: Optional[int] = Field(None, ge=0, le=6)
    day_of_month: Optional[int] = Field(None, ge=1, le=31)
    ends_on: Optional[date] = None

    @model_validator(mode="after")
    def _validate_rule(self) -> "MeetingRepeatInput":
        if self.frequency == "weekly" and self.day_of_month is not None:
            raise ValueError("day_of_month is only valid for monthly series.")
        if self.frequency == "monthly" and self.weekday is not None:
            raise ValueError("weekday is only valid for weekly series.")
        return self


class MeetingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    kind: MeetingKind
    starts_at: datetime
    ends_at: datetime
    location: Optional[str] = Field(None, max_length=255)
    meeting_link: Optional[str] = Field(None, max_length=500)
    chair_user_id: uuid.UUID
    minute_taker_user_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = None
    related_type: Optional[RelatedType] = None
    related_id: Optional[uuid.UUID] = None
    purpose: Optional[str] = None
    attendees: list[AttendeeInput] = Field(default_factory=list)
    agenda: list[AgendaItemInput] = Field(default_factory=list)
    repeat: Optional[MeetingRepeatInput] = None

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_fields(self) -> "MeetingCreate":
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValueError("starts_at and ends_at need a time zone offset.")
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at.")
        if (self.related_type is None) != (self.related_id is None):
            raise ValueError("related_type and related_id must both be provided or both omitted.")
        if self.related_type == "revenue.client":
            if self.client_id is None:
                self.client_id = self.related_id
            elif self.client_id != self.related_id:
                raise ValueError("client_id must match related_id when related_type is 'revenue.client'.")
        if self.repeat and self.repeat.ends_on and self.repeat.ends_on < self.starts_at.date():
            raise ValueError("repeat.ends_on cannot be before the meeting start date.")
        return self


class MeetingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    kind: Optional[MeetingKind] = None
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    location: Optional[str] = Field(None, max_length=255)
    meeting_link: Optional[str] = Field(None, max_length=500)
    chair_user_id: Optional[uuid.UUID] = None
    minute_taker_user_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = None
    related_type: Optional[RelatedType] = None
    related_id: Optional[uuid.UUID] = None
    purpose: Optional[str] = None

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_times(self) -> "MeetingUpdate":
        for required_field in ("title", "kind", "starts_at", "ends_at", "chair_user_id"):
            if required_field in self.model_fields_set and getattr(self, required_field) is None:
                raise ValueError(f"{required_field} cannot be null.")
        if self.starts_at is not None and self.starts_at.tzinfo is None:
            raise ValueError("starts_at needs a time zone offset.")
        if self.ends_at is not None and self.ends_at.tzinfo is None:
            raise ValueError("ends_at needs a time zone offset.")
        if self.starts_at is not None and self.ends_at is not None and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at.")
        return self


class MeetingCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = None


class AttendanceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attendee_id: uuid.UUID
    attendance: AttendanceStatus


class ProceedingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proceedings: Optional[str] = None


class OtherBusinessUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    other_business: Optional[str] = None


class DecisionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agenda_item_id: Optional[uuid.UUID] = None
    text: str = Field(..., min_length=1)
    position: Optional[int] = Field(None, ge=1)

    @field_validator("text")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Decision text must not be blank.")
        return cleaned


class DecisionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agenda_item_id: Optional[uuid.UUID] = None
    text: Optional[str] = Field(None, min_length=1)
    position: Optional[int] = Field(None, ge=1)

    @field_validator("text")
    @classmethod
    def _strip_text(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Decision text must not be blank.")
        return cleaned


class ActionItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agenda_item_id: Optional[uuid.UUID] = None
    decision_id: Optional[uuid.UUID] = None
    description: str = Field(..., min_length=1)
    owner_user_id: Optional[uuid.UUID] = None
    owner_attendee_id: Optional[uuid.UUID] = None
    due_on: Optional[date] = None
    priority: ActionPriority = "p3"

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Action item description must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _single_owner(self) -> "ActionItemCreate":
        if self.owner_user_id is not None and self.owner_attendee_id is not None:
            raise ValueError("Provide either owner_user_id or owner_attendee_id, not both.")
        return self


class ActionItemUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agenda_item_id: Optional[uuid.UUID] = None
    decision_id: Optional[uuid.UUID] = None
    description: Optional[str] = Field(None, min_length=1)
    owner_user_id: Optional[uuid.UUID] = None
    owner_attendee_id: Optional[uuid.UUID] = None
    due_on: Optional[date] = None
    priority: Optional[ActionPriority] = None
    status: Optional[ActionStatus] = None
    closure_note: Optional[str] = None

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Action item description must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _single_owner(self) -> "ActionItemUpdate":
        if self.owner_user_id is not None and self.owner_attendee_id is not None:
            raise ValueError("Provide either owner_user_id or owner_attendee_id, not both.")
        return self


class ActionItemOwnerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Optional[ActionStatus] = None
    closure_note: Optional[str] = None


class MeetingAttendeeResponse(BaseModel):
    id: uuid.UUID
    user_id: Optional[uuid.UUID] = None
    user: Optional[UserRef] = None
    external_name: Optional[str] = None
    external_email: Optional[str] = None
    external_company: Optional[str] = None
    role: str
    attendance: str


class MeetingAgendaItemResponse(BaseModel):
    id: uuid.UUID
    position: int
    title: str
    presenter_user_id: Optional[uuid.UUID] = None
    presenter: Optional[UserRef] = None
    duration_minutes: Optional[int] = None
    standing: bool
    proceedings: Optional[str] = None
    carried_from_action_item_id: Optional[uuid.UUID] = None


class MeetingDecisionResponse(BaseModel):
    id: uuid.UUID
    agenda_item_id: Optional[uuid.UUID] = None
    text: str
    position: int
    created_at: datetime


class MeetingActionItemResponse(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    agenda_item_id: Optional[uuid.UUID] = None
    decision_id: Optional[uuid.UUID] = None
    description: str
    owner_user_id: Optional[uuid.UUID] = None
    owner: Optional[UserRef] = None
    owner_attendee_id: Optional[uuid.UUID] = None
    owner_name: Optional[str] = None
    due_on: Optional[date] = None
    priority: str
    status: str
    closure_note: Optional[str] = None
    delivery_task_id: Optional[uuid.UUID] = None
    task_sync: str
    created_at: datetime


class MeetingActionItemSummaryResponse(MeetingActionItemResponse):
    meeting_code: str
    meeting_title: str
    meeting_status: str
    meeting_starts_at: datetime


class MeetingMinutesVersionResponse(BaseModel):
    id: uuid.UUID
    version: int
    approved_by: uuid.UUID
    approver: Optional[UserRef] = None
    approved_at: datetime
    document_id: Optional[uuid.UUID] = None
    reopen_reason: Optional[str] = None
    sent_at: Optional[datetime] = None
    sent_to: Optional[list[str]] = None


class MeetingSummaryResponse(BaseModel):
    id: uuid.UUID
    code: str
    series_id: Optional[uuid.UUID] = None
    title: str
    kind: str
    status: str
    starts_at: datetime
    ends_at: datetime
    location: Optional[str] = None
    meeting_link: Optional[str] = None
    chair: UserRef
    minute_taker: Optional[UserRef] = None
    organizer: UserRef
    client_id: Optional[uuid.UUID] = None
    related_type: Optional[str] = None
    related_id: Optional[uuid.UUID] = None
    purpose: Optional[str] = None
    current_minutes_version: int
    attendee_count: int
    action_item_count: int
    open_action_item_count: int
    created_at: datetime
    updated_at: datetime


class MinutesSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_empty: bool = False


class MinutesSendBack(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(..., min_length=1)

    @field_validator("note")
    @classmethod
    def _strip_note(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Review note must not be blank.")
        return cleaned


class MinutesReopen(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Reopen reason must not be blank.")
        return cleaned


class MinutesSendEmail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    extra_emails: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("extra_emails")
    @classmethod
    def _validate_extra_emails(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            addr = raw.strip().lower()
            if not EMAIL_PATTERN.match(addr):
                raise ValueError(f"Invalid email address '{raw}'.")
            if addr not in seen:
                seen.add(addr)
                cleaned.append(addr)
        return cleaned


class MeetingDetailResponse(MeetingSummaryResponse):
    cancel_reason: Optional[str] = None
    other_business: Optional[str] = None
    review_note: Optional[str] = None
    history_sync: str = "none"
    attendees: list[MeetingAttendeeResponse]
    agenda: list[MeetingAgendaItemResponse]
    decisions: list[MeetingDecisionResponse]
    action_items: list[MeetingActionItemResponse]
    minutes_versions: list[MeetingMinutesVersionResponse]
    can_edit: bool
    can_take_minutes: bool
    can_approve: bool


class MinutesActionResponse(MeetingDetailResponse):
    pdf_stored: bool = True


class MeetingSeriesCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    kind: MeetingKind
    frequency: SeriesFrequency
    interval: int = Field(1, ge=1, le=12)
    weekday: Optional[int] = Field(None, ge=0, le=6)
    day_of_month: Optional[int] = Field(None, ge=1, le=31)
    ends_on: Optional[date] = None
    starts_at: datetime
    ends_at: datetime
    location: Optional[str] = Field(None, max_length=255)
    meeting_link: Optional[str] = Field(None, max_length=500)
    default_chair_user_id: uuid.UUID
    default_minute_taker_user_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = None
    related_type: Optional[RelatedType] = None
    related_id: Optional[uuid.UUID] = None
    purpose: Optional[str] = None
    default_attendees: list[AttendeeInput] = Field(default_factory=list)
    agenda: list[AgendaItemInput] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_series(self) -> "MeetingSeriesCreate":
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValueError("starts_at and ends_at need a time zone offset.")
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at.")
        if self.frequency == "weekly" and self.day_of_month is not None:
            raise ValueError("day_of_month is only valid for monthly series.")
        if self.frequency == "monthly" and self.weekday is not None:
            raise ValueError("weekday is only valid for weekly series.")
        if (self.related_type is None) != (self.related_id is None):
            raise ValueError("related_type and related_id must both be provided or both omitted.")
        if self.related_type == "revenue.client":
            if self.client_id is None:
                self.client_id = self.related_id
            elif self.client_id != self.related_id:
                raise ValueError("client_id must match related_id when related_type is 'revenue.client'.")
        if self.ends_on is not None and self.ends_on < self.starts_at.date():
            raise ValueError("ends_on cannot be before the first meeting start date.")
        return self


class MeetingSeriesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    kind: Optional[MeetingKind] = None
    frequency: Optional[SeriesFrequency] = None
    interval: Optional[int] = Field(None, ge=1, le=12)
    weekday: Optional[int] = Field(None, ge=0, le=6)
    day_of_month: Optional[int] = Field(None, ge=1, le=31)
    ends_on: Optional[date] = None
    default_chair_user_id: Optional[uuid.UUID] = None
    default_minute_taker_user_id: Optional[uuid.UUID] = None
    default_attendees: Optional[list[AttendeeInput]] = None
    is_active: Optional[bool] = None

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Title must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_non_nulls(self) -> "MeetingSeriesUpdate":
        for req in ("title", "kind", "frequency", "interval", "default_chair_user_id", "default_attendees", "is_active"):
            if req in self.model_fields_set and getattr(self, req) is None:
                raise ValueError(f"{req} cannot be null.")
        return self


class MeetingSeriesNextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    location: Optional[str] = Field(None, max_length=255)
    meeting_link: Optional[str] = Field(None, max_length=500)

    @model_validator(mode="after")
    def _validate_override_times(self) -> "MeetingSeriesNextInput":
        if self.starts_at is not None and self.starts_at.tzinfo is None:
            raise ValueError("starts_at needs a time zone offset.")
        if self.ends_at is not None and self.ends_at.tzinfo is None:
            raise ValueError("ends_at needs a time zone offset.")
        if self.starts_at is not None and self.ends_at is not None and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at.")
        return self


class MeetingSeriesResponse(BaseModel):
    id: uuid.UUID
    title: str
    kind: str
    frequency: str
    interval: int
    weekday: Optional[int] = None
    day_of_month: Optional[int] = None
    ends_on: Optional[date] = None
    default_chair_user_id: uuid.UUID
    default_chair: UserRef
    default_minute_taker_user_id: Optional[uuid.UUID] = None
    default_minute_taker: Optional[UserRef] = None
    default_attendees: list[AttendeeInput]
    is_active: bool
    created_by: uuid.UUID
    creator: UserRef
    meeting_count: int = 0
    next_starts_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class MeetingSeriesCreateResponse(MeetingSeriesResponse):
    first_meeting: MeetingDetailResponse


class MeetingPersonResponse(BaseModel):
    id: uuid.UUID
    name: str

