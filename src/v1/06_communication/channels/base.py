"""
What every outside channel is: one small class that knows how to address and send one kind of
message. The event, settings, recipients, retry and log code never changes when one is added:
write a `ChannelSender`, decorate it with `@register`, and import its module in `registry.py`.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Optional
import uuid


@dataclass(frozen=True)
class Recipient:
    """Who a message is for, with every contact detail that is known."""

    type: Literal["user", "customer"]
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


@dataclass(frozen=True)
class Rendered:
    """The words of one message: a subject (email, push), plain text, and optional HTML."""

    subject: str
    text: str
    html: Optional[str] = None
    # A template registered with the provider (an Indian DLT template, an MSG91 flow, a WhatsApp template)
    # and the values that fill its variables, in order. Empty when the message is free text.
    provider_template_id: Optional[str] = None
    template_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutboundDelivery:
    """What a sender needs to know about the delivery. Plain values only, so senders are easy to test."""

    id: uuid.UUID
    organization_id: uuid.UUID
    notification_id: uuid.UUID
    channel_type: str
    address: str
    recipient_type: str
    event_type: str
    title: str
    body: str
    action_url: Optional[str] = None
    user_id: Optional[uuid.UUID] = None
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChannelConfig:
    """The organization's setup of a channel: provider, sender identity and decrypted credentials."""

    provider: str = ""
    sender_identity: str = ""
    credentials: Mapping[str, str] = field(default_factory=dict)
    channel_id: Optional[uuid.UUID] = None
    # Phone channels: the country a number without a country code is in (the organization's default).
    phone_country_code: Optional[str] = None
    # Whatever a built-in channel needs besides (email: the organization's SMTP account).
    extra: Any = None


@dataclass(frozen=True)
class SendResult:
    ok: bool
    provider_message_id: Optional[str] = None
    error: Optional[str] = None
    # A failure worth trying again (provider busy or down); False means give up now.
    retryable: bool = False
    # Kept on the delivery attempt. Never put a secret in it.
    response: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderEvent:
    """A provider's later word on a message it accepted (from its webhook)."""

    provider_message_id: str
    status: Literal["delivered", "failed", "bounced", "unsubscribed"]
    address: Optional[str] = None
    error: Optional[str] = None


class ChannelSender(ABC):
    channel_type: ClassVar[str]
    label: ClassVar[str]
    # Built-in channels need no row in `notification_channels` (in-app, email through the mail accounts).
    built_in: ClassVar[bool] = False
    # provider code -> the credential names it needs. A channel with no providers has none to choose.
    providers: ClassVar[dict[str, tuple[str, ...]]] = {}
    # What `sender_identity` means for this channel (shown by the settings screen).
    sender_identity_label: ClassVar[str] = "Sender"
    # The reason a delivery is skipped when the address is there but unusable.
    bad_address_reason: ClassVar[str] = "bad address"

    def __init__(self, config: Optional[ChannelConfig] = None) -> None:
        self.config = config or ChannelConfig()

    @classmethod
    def config_schema(cls) -> dict[str, Any]:
        """What an admin fills in to connect this channel."""
        return {
            "channel_type": cls.channel_type,
            "label": cls.label,
            "built_in": cls.built_in,
            "sender_identity_label": cls.sender_identity_label,
            "providers": {name: list(keys) for name, keys in cls.providers.items()},
        }

    @abstractmethod
    def address_for(self, recipient: Recipient) -> Optional[str]:
        """Where to reach this recipient on this channel, or None when they have no such address."""

    def normalize_address(self, address: str) -> Optional[str]:
        """The address in the form the provider takes, or None if it is unusable."""
        return address.strip() or None

    @abstractmethod
    async def send(self, delivery: OutboundDelivery, rendered: Rendered) -> SendResult:
        """Send one message. Never raises for a provider's refusal: say so in the result."""

    def parse_webhook(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        """A provider's callback (delivered, bounced, ...). Channels without callbacks return nothing."""
        return []
