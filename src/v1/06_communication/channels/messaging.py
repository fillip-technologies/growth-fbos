"""
SMS and WhatsApp. Each is a channel whose providers sit behind it; the organization picks one in
`notification_channels`. Only the `fake` provider exists until a real one is chosen: it sends
nothing, logs the message, and keeps it in `FakeProvider.sent` so everything can be tried end to end.
WhatsApp can also go through Waalfa (`waalfa`), with the organization's own API token.
"""

import json
import logging

import httpx
from collections.abc import Mapping, Sequence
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
    async def send_message(
        self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str],
        template_id: Optional[str] = None, values: Sequence[str] = (),
    ) -> SendResult: ...

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]: ...


class FakeProvider:
    """Sends nothing. For development and tests, and for trying the screens before a provider is chosen."""

    sent: ClassVar[list[dict]] = []

    async def send_message(
        self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str],
        template_id: Optional[str] = None, values: Sequence[str] = (),
    ) -> SendResult:
        masked = f"{to[:3]}{'*' * max(len(to) - 5, 0)}{to[-2:]}"
        logger.info("Fake provider: message to %s (%d characters)", masked, len(text))
        message_id = f"fake-{uuid.uuid4()}"
        FakeProvider.sent.append(
            {"to": to, "text": text, "from": sender_identity, "id": message_id, "template_id": template_id, "values": list(values)}
        )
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

    def _body(self, to: str, text: str, sender_identity: str, phone_number_id: str, template_id: Optional[str], values: Sequence[str]) -> dict:
        # Waalfa takes the number with its country code and no "+": 919876543210.
        body = {"to": to.lstrip("+"), "name": "FBOS", "phone_number_id": phone_number_id}
        # The message's own template wins over the channel's ("text" there means plain text).
        template = (template_id or sender_identity).strip()
        if template.lower() == "text":
            return {**body, "message_type": "text", "text": {"body": text}}
        # A template variable may not hold a line break, and at most 1,024 characters.
        params = [" ".join(v.split())[:1024] for v in values] if template_id and values else [" ".join(text.split())[:1024]]
        return {**body, "message_type": "template", "template_name": template, "templateParams": params}

    async def send_message(
        self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str],
        template_id: Optional[str] = None, values: Sequence[str] = (),
    ) -> SendResult:
        token = credentials.get("api_token", "")
        try:
            async with httpx.AsyncClient(base_url=self.BASE_URL, timeout=self.TIMEOUT_SECONDS) as http:
                response = await http.post(
                    "/messages/send",
                    json=self._body(to, text, sender_identity, credentials.get("phone_number_id", "").strip(), template_id, values),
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


# ── Indian SMS (DLT) ──────────────────────────────────────────────────────────────────
# In India every business SMS goes through a template registered on the operators' DLT portal. Each
# message names its template (`template_id`, set on the message in FBOS) and fills its variables in
# order (`values`); a value is one line and at most DLT_VALUE_MAX characters.
DLT_VALUE_MAX = 30
NO_TEMPLATE = "No template ID: set the DLT template for this message (or the SMS default) under Notifications"


def _dlt_values(values: Sequence[str], text: str) -> list[str]:
    return [" ".join(v.split())[:DLT_VALUE_MAX] for v in (values or [text])]


def _json(response: httpx.Response) -> dict:
    try:
        parsed = response.json()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _busy(status: int) -> bool:
    return status == 429 or status >= 500


def _reason(value: object, fallback: str) -> str:
    if isinstance(value, list):
        value = "; ".join(str(v) for v in value)
    if isinstance(value, dict):
        value = value.get("message") or json.dumps(value)
    return str(value or fallback)[:200]


class Msg91Provider:
    """
    SMS through MSG91's Flow API: POST /api/v5/flow/ with the `authkey` header. `template_id` is the MSG91
    flow ID; the DLT template is mapped to the flow in MSG91's panel. Variables go as VAR1, VAR2... in
    order, so the flow's variables must be named that way.
    """

    URL = "https://control.msg91.com/api/v5/flow/"
    TIMEOUT_SECONDS = 15.0

    async def send_message(
        self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str],
        template_id: Optional[str] = None, values: Sequence[str] = (),
    ) -> SendResult:
        if not template_id:
            return SendResult(ok=False, error=NO_TEMPLATE)
        recipient: dict[str, str] = {"mobiles": to.lstrip("+")}
        for i, value in enumerate(_dlt_values(values, text), start=1):
            recipient[f"VAR{i}"] = value
        body = {"flow_id": template_id, "sender": sender_identity.strip(), "recipients": [recipient]}
        try:
            async with httpx.AsyncClient(timeout=self.TIMEOUT_SECONDS) as http:
                response = await http.post(
                    self.URL, json=body, headers={"authkey": credentials.get("authkey", ""), "Accept": "application/json"}
                )
        except httpx.HTTPError as exc:
            return SendResult(ok=False, error=f"MSG91 could not be reached: {type(exc).__name__}", retryable=True)
        parsed = _json(response)
        if response.status_code >= 400 or parsed.get("type") != "success":
            reason = _reason(parsed.get("message"), response.text[:200] or "no reason given")
            return SendResult(ok=False, error=f"MSG91 refused it ({response.status_code}): {reason}", retryable=_busy(response.status_code))
        return SendResult(ok=True, provider_message_id=str(parsed.get("message") or "") or None, response={"provider": "msg91"})

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        return []  # MSG91 delivery reports are not received yet.


class Fast2SmsProvider:
    """
    SMS through Fast2SMS's DLT route: POST /dev/bulkV2 with the API key in `authorization`. `template_id`
    is the message ID Fast2SMS's DLT Manager shows for the approved template; the sender ID must be added
    there too. Indian numbers only, sent as 10 digits; values are joined with "|".
    """

    URL = "https://www.fast2sms.com/dev/bulkV2"
    TIMEOUT_SECONDS = 15.0

    async def send_message(
        self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str],
        template_id: Optional[str] = None, values: Sequence[str] = (),
    ) -> SendResult:
        if not template_id:
            return SendResult(ok=False, error=NO_TEMPLATE)
        if not to.startswith("+91") or len(to) != 13:
            return SendResult(ok=False, error="Fast2SMS sends only to Indian numbers")
        joined = "|".join(v.replace("|", "/") for v in _dlt_values(values, text))
        body = {
            "route": "dlt", "sender_id": sender_identity.strip(),
            "message": int(template_id) if template_id.isdigit() else template_id,
            "variables_values": joined, "numbers": to[3:],
        }
        try:
            async with httpx.AsyncClient(timeout=self.TIMEOUT_SECONDS) as http:
                response = await http.post(
                    self.URL, json=body, headers={"authorization": credentials.get("api_key", ""), "Accept": "application/json"}
                )
        except httpx.HTTPError as exc:
            return SendResult(ok=False, error=f"Fast2SMS could not be reached: {type(exc).__name__}", retryable=True)
        parsed = _json(response)
        if response.status_code >= 400 or parsed.get("return") is not True:
            reason = _reason(parsed.get("message"), response.text[:200] or "no reason given")
            return SendResult(ok=False, error=f"Fast2SMS refused it ({response.status_code}): {reason}", retryable=_busy(response.status_code))
        return SendResult(ok=True, provider_message_id=str(parsed.get("request_id") or "") or None, response={"provider": "fast2sms"})

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        return []  # Fast2SMS delivery webhooks are not received yet.


class TwilioProvider:
    """
    SMS through Twilio's Messages API, with the account SID and auth token. For India, Twilio takes no
    template ID: the sender ID and templates are registered with Twilio, and the message text must match
    the registered template word for word, so the message in FBOS is written exactly as registered.
    """

    BASE_URL = "https://api.twilio.com/2010-04-01"
    TIMEOUT_SECONDS = 15.0

    async def send_message(
        self, to: str, text: str, sender_identity: str, credentials: Mapping[str, str],
        template_id: Optional[str] = None, values: Sequence[str] = (),
    ) -> SendResult:
        sid = credentials.get("account_sid", "").strip()
        url = f"{self.BASE_URL}/Accounts/{sid}/Messages.json"
        form = {"To": to, "From": sender_identity.strip(), "Body": text}
        try:
            async with httpx.AsyncClient(timeout=self.TIMEOUT_SECONDS) as http:
                response = await http.post(url, data=form, auth=(sid, credentials.get("auth_token", "")))
        except httpx.HTTPError as exc:
            return SendResult(ok=False, error=f"Twilio could not be reached: {type(exc).__name__}", retryable=True)
        parsed = _json(response)
        if response.status_code >= 400:
            reason = _reason(parsed.get("message"), response.text[:200] or "no reason given")
            return SendResult(ok=False, error=f"Twilio refused it ({response.status_code}): {reason}", retryable=_busy(response.status_code))
        return SendResult(ok=True, provider_message_id=str(parsed.get("sid") or "") or None, response={"provider": "twilio"})

    def parse_callback(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        return []  # Twilio status callbacks are not received yet.


PROVIDERS: dict[str, MessagingProvider] = {"fake": FakeProvider(), "waalfa": WaalfaProvider(),
    "msg91": Msg91Provider(), "fast2sms": Fast2SmsProvider(), "twilio": TwilioProvider(),
}
# Which providers each channel offers, and the credentials each needs.
CHANNEL_PROVIDERS: dict[str, dict[str, tuple[str, ...]]] = {
    "sms": {
        "fake": (), "msg91": ("authkey",), "fast2sms": ("api_key",), "twilio": ("account_sid", "auth_token"),
    },
    "whatsapp": {"fake": (), "waalfa": ("api_token", "phone_number_id")},
}


class _PhoneChannel(ChannelSender):
    sender_identity_label = "Sender ID (as registered on DLT)"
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
        return await provider.send_message(
            to, text, self.config.sender_identity, self.config.credentials,
            template_id=rendered.provider_template_id, values=rendered.template_values,
        )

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
