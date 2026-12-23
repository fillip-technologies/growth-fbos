import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

ChannelStatus = Literal["active", "disabled", "not_set_up"]


class ChannelResponse(BaseModel):
    """One channel as the settings screen shows it. Credentials are never included."""

    id: Optional[uuid.UUID] = None  # none for a built-in channel or one not connected yet
    channel_type: str
    label: str
    built_in: bool
    status: ChannelStatus
    provider: Optional[str] = None
    sender_identity: Optional[str] = None
    has_credentials: bool = False
    # What an admin fills in to connect it: providers and the credential names each needs.
    providers: dict[str, list[str]]
    sender_identity_label: str
    updated_at: Optional[datetime] = None


class ChannelCreate(BaseModel):
    channel_type: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,29}$")
    provider: str = Field(..., pattern=r"^[a-z][a-z0-9_]{1,49}$")
    sender_identity: str = Field(..., min_length=1, max_length=255)
    credentials: dict[str, str] = Field(default_factory=dict, max_length=10)


class ChannelUpdate(BaseModel):
    provider: Optional[str] = Field(None, pattern=r"^[a-z][a-z0-9_]{1,49}$")
    sender_identity: Optional[str] = Field(None, min_length=1, max_length=255)
    # Replaces all the credentials when given.
    credentials: Optional[dict[str, str]] = Field(None, max_length=10)
    status: Optional[Literal["active", "disabled"]] = None


class ChannelTest(BaseModel):
    # Where to send the test message (a phone number, an email). A webhook uses its own URL.
    address: Optional[str] = Field(None, max_length=255)


class ChannelTestResult(BaseModel):
    ok: bool
    error: Optional[str] = None
    provider_message_id: Optional[str] = None
