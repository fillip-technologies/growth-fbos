"""
SMS and WhatsApp. Each is a channel whose providers sit behind it; the organization picks one in
`notification_channels`. Only the `fake` provider exists until a real one is chosen: it sends
nothing, logs the message, and keeps it in `FakeProvider.sent` so everything can be tried end to end.
WhatsApp can also go through Waalfa (`waalfa`), with the organization's own API token.
"""

import json
import logging

import httpx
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


class WaalfaProvider:
    """
    WhatsApp through Waalfa (waalfa.com), per its OpenAPI spec: POST /api/v1/messages/send with the
    organization's API token as a bearer token and its WhatsApp phone number ID (Waalfa refuses a send
    without it, though its public docs leave it out). `sender_identity` is the name of a template Meta has
    approved, whose one variable takes the message; or the word "text" to send plain text, which
    WhatsApp only delivers to someone who wrote to the business in the last 24 hours.
    """

    BASE_URL = "https://waalfa.com/api/v1"
    TIMEOUT_SECONDS = 15.0

    def _body(self, to: str, text: str, sender_identity: str, phone_number_id: str) -> dict:
        # Waalfa takes the number with its country code and no "+": 919876543210.
        body = {"to": to.lstrip("+"), "name": "FBOS", "phone_number_id": phone_number_id}
        template = sender_identity.strip()
        if template.lower() == "text":
            return {**body, "message_type": "text", "text": {"body": text}}
        # A template variable may not hold a line break, and at most 1,024 characters.
        param = " ".join(text.split())[:1024]
        return {**body, "message_type": "template", "template_name": template, "templateParams": [param]}

    async def send_message(self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str]) -> SendResult:
        token = credentials.get("api_token", "")
        try:
            async with httpx.AsyncClient(base_url=self.BASE_URL, timeout=self.TIMEOUT_SECONDS) as http:
                response = await http.post(
                    "/messages/send",
                    json=self._body(to, text, sender_identity, credentials.get("phone_number_id", "").strip()),
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            return SendResult(ok=False, error=f"Waalfa could not be reached: {type(exc).__name__}", retryable=True)
        try:
            parsed = response.json()
        except ValueError:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        if response.status_code >= 400:
            reason = parsed.get("message") or parsed.get("error") or response.text[:200] or "no reason given"
            if isinstance(reason, dict):
                reason = reason.get("message") or json.dumps(reason)[:200]
            busy = response.status_code == 429 or response.status_code >= 500
            return SendResult(ok=False, error=f"Waalfa refused it ({response.status_code}): {reason}", retryable=busy)
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        message_id = next(
            (str(v) for v in (parsed.get("msg_id"), parsed.get("message_id"), data.get("message_id"), data.get("id"), parsed.get("id")) if v),
            None,
        )
        return SendResult(ok=True, provider_message_id=message_id, response={"provider": "waalfa", "status": response.status_code})

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        # Waalfa's delivery-status callback is not documented yet; nothing in FBOS receives it so far.
        return []


PROVIDERS: dict[str, MessagingProvider] = {"fake": FakeProvider(), "waalfa": WaalfaProvider()}
# Which providers each channel offers, and the credentials each needs.
CHANNEL_PROVIDERS: dict[str, dict[str, tuple[str, ...]]] = {
    "sms": {"fake": ()},
    "whatsapp": {"fake": (), "waalfa": ("api_token", "phone_number_id")},
}


class _PhoneChannel(ChannelSender):
    sender_identity_label = "Sender number or name"
    bad_address_reason = "bad phone number"

    def address_for(self, recipient: Recipient) -> Optional[str]:
        return recipient.phone or None

    def normalize_address(self, address: str) -> Optional[str]:
        return normalize_phone(address, self.config.phone_country_code)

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
    providers = CHANNEL_PROVIDERS["whatsapp"]
    sender_identity_label = 'Approved template name, or "text"'


@register
class SmsSender(_PhoneChannel):
    channel_type = "sms"
    label = "SMS"
    providers = CHANNEL_PROVIDERS["sms"]
