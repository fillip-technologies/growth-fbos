import re
import uuid
from collections.abc import Iterable
from typing import Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

# Template variables: plain values only, so a template can never reach into an object.
DataValue = Union[str, int, float, bool, None]
MAX_DATA_KEYS = 50
MAX_DATA_TEXT = 2000
MAX_ROLES = 20
ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


class SubjectInput(BaseModel):
    type: str = Field(..., min_length=1, max_length=100)
    id: uuid.UUID


class CustomerInput(BaseModel):
    """The customer's contact an event can also reach (a proposal sent, a meeting booked)."""

    contact_id: Optional[uuid.UUID] = None
    name: Optional[str] = Field(None, max_length=200)
    email: Optional[str] = Field(None, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone: Optional[str] = Field(None, max_length=32, pattern=r"^\+?[0-9][0-9 ()\-]{5,31}$")


class NotificationCreate(BaseModel):
    """
    A notification another service raises for the people of an organization and, optionally, a
    customer. Old callers send only `recipient_user_ids`, a title and a body; everything else is optional.
    """

    organization_id: uuid.UUID
    recipient_user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    # People the producer thinks should hear about it, beside `recipient_user_ids`: sent like them.
    suggested_recipient_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    # Everyone the producer can name, by the role they have in this event ("assignee", "reviewer",
    # "watchers", "unit_head", ...; the codes the settings screen offers). Communication sends to a role
    # only when the organization's setting for the event lists it. `recipient_user_ids` are always sent.
    recipients_by_role: dict[str, list[uuid.UUID]] = Field(default_factory=dict)
    # Who did it, when a person did: left out of the `admins` role, which communication resolves itself.
    actor_user_id: Optional[uuid.UUID] = None
    event_type: str = Field(..., min_length=1, max_length=100, description="e.g. revenue.lead.assigned.v1")
    event_category: Optional[str] = Field(None, min_length=1, max_length=100)
    title: str = Field(..., min_length=1, max_length=255)
    body: str = Field("", max_length=2000)
    # A path inside the web console (e.g. /leads/<id>): never an absolute or protocol-relative
    # URL (`//host`, `/\host`), so a notification can't send the reader off-site.
    action_url: Optional[str] = Field(None, max_length=512, pattern=r"^/([^/\\].*)?$")
    subject: Optional[SubjectInput] = None
    urgency: Literal["low", "normal", "high", "urgent"] = "normal"
    # The producer's event id: a retried call with the same id creates nothing new.
    source_event_id: Optional[uuid.UUID] = None
    # Variables for the message templates ({{customer_name}}, {{document_link}}, ...).
    data: dict[str, DataValue] = Field(default_factory=dict)
    customer: Optional[CustomerInput] = None

    @field_validator("data")
    @classmethod
    def _check_data(cls, value: dict[str, DataValue]) -> dict[str, DataValue]:
        if len(value) > MAX_DATA_KEYS:
            raise ValueError(f"data may have at most {MAX_DATA_KEYS} keys")
        for key, item in value.items():
            if not key or len(key) > 64:
                raise ValueError("data keys must be 1 to 64 characters")
            if isinstance(item, str) and len(item) > MAX_DATA_TEXT:
                raise ValueError(f"data['{key}'] is longer than {MAX_DATA_TEXT} characters")
        return value

    @field_validator("recipients_by_role")
    @classmethod
    def _check_roles(cls, value: dict[str, list[uuid.UUID]]) -> dict[str, list[uuid.UUID]]:
        if len(value) > MAX_ROLES:
            raise ValueError(f"recipients_by_role may have at most {MAX_ROLES} roles")
        for role, ids in value.items():
            if not ROLE_PATTERN.match(role):
                raise ValueError(f"'{role}' is not a role code")
            if len(ids) > 200:
                raise ValueError(f"role '{role}' names more than 200 people")
        return value

    @model_validator(mode="after")
    def _someone_to_tell(self) -> "NotificationCreate":
        has_role_ids = bool(self.recipients_by_role)  # a role named with nobody in it still lets the setting add people (admins)
        if not (self.recipient_user_ids or self.suggested_recipient_ids or has_role_ids or self.customer):
            raise ValueError(
                "Give at least one of recipient_user_ids, suggested_recipient_ids, recipients_by_role or customer"
            )
        return self

    def staff_user_ids(self, selected_roles: Iterable[str] = ()) -> list[uuid.UUID]:
        """
        Everyone to tell as staff, once each: those always sent, plus the people of the roles in
        `selected_roles` (the organization's setting for the event).
        """
        chosen = set(selected_roles)
        from_roles = [uid for role, ids in self.recipients_by_role.items() if role in chosen for uid in ids]
        return list(dict.fromkeys([*self.recipient_user_ids, *self.suggested_recipient_ids, *from_roles]))


class NotificationCreated(BaseModel):
    id: uuid.UUID
    # In-app: how many inboxes it reached (what it always meant).
    recipients: int
    # Every delivery row made, on any channel (including ones skipped for a missing address).
    deliveries: int = 0
    # Set when nothing went out for the whole event: "event off" or "no channels chosen".
    skipped_reason: Optional[str] = None
