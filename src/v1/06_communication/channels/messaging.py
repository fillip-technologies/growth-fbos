"""
SMS and WhatsApp. Each is a channel whose providers sit behind it; the organization picks one in
`notification_channels`. Only the `fake` provider exists until a real one is chosen: it sends
nothing, logs the message, and keeps it in `FakeProvider.sent` so everything can be tried end to end.
"""

import json
import logging
from collections.abc import Mapping
from typing import ClassVar, Optional, Protocol
import uuid

from channels.base import (
    ChannelSender,
    OutboundDelivery,
    ProviderEvent,
    Recipient,
    Rendered,
    SendResult,
)
from channels.registry import register
from services.phone import normalize_phone

logger = logging.getLogger("communication.channels.messaging")
MAX_TEXT = 1000


class MessagingProvider(Protocol):
    async def send_message(self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str]) -> SendResult: ...

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]: ...


class FakeProvider:
    """Sends nothing. For development and tests, and for trying the screens before a provider is chosen."""

    sent: ClassVar[list[dict]] = []

    async def send_message(self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str]) -> SendResult:
        masked = f"{to[:3]}{'*' * max(len(to) - 5, 0)}{to[-2:]}"
        logger.info("Fake provider: message to %s (%d characters)", masked, len(text))
        message_id = f"fake-{uuid.uuid4()}"
        FakeProvider.sent.append({"to": to, "text": text, "from": sender_identity, "id": message_id})
        return SendResult(ok=True, provider_message_id=message_id, response={"provider": "fake"})

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        """{"events": [{"id": ..., "status": "delivered"|"failed"|"bounced"|"unsubscribed", "to": ...}]}"""
        try:
            parsed = json.loads(body)
            events = parsed["events"]
            return [
                ProviderEvent(provider_message_id=str(e["id"]), status=e["status"], address=e.get("to"), error=e.get("error"))
                for e in events
                if e.get("status") in ("delivered", "failed", "bounced", "unsubscribed")
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            return []


PROVIDERS: dict[str, MessagingProvider] = {"fake": FakeProvider()}


class _PhoneChannel(ChannelSender):
    providers = {name: () for name in PROVIDERS}
    sender_identity_label = "Sender number or name"
    bad_address_reason = "bad phone number"

    def address_for(self, recipient: Recipient) -> Optional[str]:
        return recipient.phone or None

    def normalize_address(self, address: str) -> Optional[str]:
        return normalize_phone(address)

    async def send(self, delivery: OutboundDelivery, rendered: Rendered) -> SendResult:
        provider = PROVIDERS.get(self.config.provider)
        if provider is None:
            return SendResult(ok=False, error=f"Unknown provider '{self.config.provider}'")
        to = self.normalize_address(delivery.address)
        if to is None:
            return SendResult(ok=False, error=self.bad_address_reason)
        text = rendered.text[:MAX_TEXT]
        return await provider.send_message(to, text, self.config.sender_identity, self.config.credentials)

    def parse_webhook(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        provider = PROVIDERS.get(self.config.provider)
        return provider.parse_callback(headers, body) if provider else []


@register
class WhatsAppSender(_PhoneChannel):
    channel_type = "whatsapp"
    label = "WhatsApp"


@register
class SmsSender(_PhoneChannel):
    channel_type = "sms"
    label = "SMS"
