import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from schemas.catalog import EventDefResponse

# A channel type is a short lowercase code ("in_app", "email", "whatsapp", ...). New channels are
# plug-ins, so the set is not fixed here.
CHANNEL = r"^[a-z][a-z0-9_]{1,29}$"
RECIPIENT = r"^[a-z][a-z0-9_]{1,39}$"


class NotificationSettingUpdate(BaseModel):
    """What an admin saves for one event. Every field is replaced."""

    enabled: bool
    staff_channels: list[str] = Field(default_factory=list, max_length=10)
    customer_channels: list[str] = Field(default_factory=list, max_length=10)
    fallback_channel: Optional[str] = Field(None, pattern=CHANNEL)
    recipients: list[str] = Field(default_factory=list, max_length=20)
    locked: bool = False


class NotificationSettingBulkItem(NotificationSettingUpdate):
    event_type: str = Field(..., min_length=1, max_length=100)


class NotificationSettingsBulkUpdate(BaseModel):
    items: list[NotificationSettingBulkItem] = Field(..., min_length=1, max_length=200)


class NotificationSettingResponse(BaseModel):
    event_type: str
    enabled: bool
    staff_channels: list[str]
    customer_channels: list[str]
    fallback_channel: Optional[str]
    recipients: list[str]
    locked: bool
    # True while the organization has saved nothing for this event (the catalog default applies).
    is_default: bool
    updated_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None


class NotificationSettingEvent(EventDefResponse):
    setting: NotificationSettingResponse


class NotificationSettingsModule(BaseModel):
    module: str
    label: str
    events: list[NotificationSettingEvent]


class NotificationSettingsResponse(BaseModel):
    modules: list[NotificationSettingsModule]


class MyNotificationCategory(BaseModel):
    """One kind of notice as a person sees it: where it can reach them, and whether they can switch it off."""

    category: str
    label: str
    # Channels switched on for at least one enabled event of this kind, and set up for the organization.
    channels: list[str]
    # At least one enabled event of this kind is locked: the person's own choice is ignored for it.
    locked: bool


class MyNotificationsResponse(BaseModel):
    categories: list[MyNotificationCategory]
