"""The channel plug-ins, each with a fake transport, plus phone numbers, template rendering and masking."""
import json
import uuid

import pytest

import services.mail_service as mail_service
import services.masking as masking
import services.template_renderer as renderer
import services.webhook_service as webhook_service
from channels import registry
from channels.base import ChannelConfig, OutboundDelivery, Recipient, Rendered
from channels.mail import EmailSender, SmtpAccount
from channels.messaging import FakeProvider
from channels.webhook import WebhookSender
from exceptions import MailSendFailedError
from services.phone import normalize_phone

pytestmark = pytest.mark.asyncio

ORG = uuid.uuid4()


def _delivery(channel: str, address: str, **kw) -> OutboundDelivery:
    return OutboundDelivery(
        id=uuid.uuid4(), organization_id=ORG, notification_id=uuid.uuid4(), channel_type=channel, address=address,
        recipient_type=kw.pop("recipient_type", "user"), event_type="delivery.task.assigned.v1", title="Task assigned",
        body="TSK-1", action_url="/tasks/1", **kw,
    )


def _smtp() -> SmtpAccount:
    return SmtpAccount(mail_service.SmtpConfig("smtp.example.com", 587, "tls", "u", "p"), "FBOS", "noreply@example.com")


# ── registry ──────────────────────────────────────────────────────────────────────


async def test_registry_knows_the_five_channels():
    assert set(registry.channel_types()) == {"in_app", "email", "whatsapp", "sms", "webhook"}
    assert registry.build("nope") is None
    schema = registry.sender_class("webhook").config_schema()
    assert schema["providers"] == {"signed_post": ["secret"]} and schema["built_in"] is False


async def test_a_channel_cannot_be_registered_twice():
    with pytest.raises(ValueError):
        registry.register(registry.sender_class("sms"))


async def test_a_new_channel_is_one_class(monkeypatch):
    from channels.base import ChannelSender, SendResult

    class Slack(ChannelSender):
        channel_type, label = "slack", "Slack"

        def address_for(self, recipient):
            return recipient.email

        async def send(self, delivery, rendered):
            return SendResult(ok=True)

    monkeypatch.setitem(registry._SENDERS, "slack", Slack)
    assert "slack" in registry.channel_types()
    assert registry.build("slack").address_for(Recipient(type="user", email="a@b.co")) == "a@b.co"


# ── in app ────────────────────────────────────────────────────────────────────────


async def test_in_app_has_nothing_to_send():
    sender = registry.build("in_app")
    assert (await sender.send(_delivery("in_app", "x"), Rendered("s", "t"))).ok is True
    assert sender.address_for(Recipient(type="user", email="a@b.co")) is None


# ── email ─────────────────────────────────────────────────────────────────────────


async def test_email_sends_through_the_mail_service(monkeypatch):
    sent = []

    async def fake_deliver(content, config, from_name, from_address, reply_to=None, **kw):
        sent.append((content, from_address))
        return "<msg-1>"

    async def public(host):
        return True

    monkeypatch.setattr(mail_service, "deliver", fake_deliver)
    monkeypatch.setattr("services.public_hosts.resolves_to_public", public)
    sender = EmailSender(ChannelConfig(extra=_smtp()))
    result = await sender.send(_delivery("email", "asha@example.com"), Rendered("Hi", "Body", "<p>Body</p>"))
    assert result.ok and result.provider_message_id == "<msg-1>"
    content, from_address = sent[0]
    assert content.to == ["asha@example.com"] and content.subject == "Hi" and from_address == "noreply@example.com"


async def test_email_failures_are_retryable_and_bad_addresses_are_not(monkeypatch):
    async def boom(*a, **k):
        raise MailSendFailedError("421 try later")

    async def public(host):
        return True

    monkeypatch.setattr(mail_service, "deliver", boom)
    monkeypatch.setattr("services.public_hosts.resolves_to_public", public)
    sender = EmailSender(ChannelConfig(extra=_smtp()))
    failed = await sender.send(_delivery("email", "asha@example.com"), Rendered("Hi", "Body"))
    assert not failed.ok and failed.retryable
    bad = await sender.send(_delivery("email", "not-an-address"), Rendered("Hi", "Body"))
    assert not bad.ok and not bad.retryable and bad.error == "bad email address"
    assert sender.normalize_address("not an address") is None
    assert sender.normalize_address(" a@b.co ") == "a@b.co"
    assert sender.address_for(Recipient(type="user", email="a@b.co")) == "a@b.co"


async def test_email_without_an_account_says_so():
    result = await EmailSender().send(_delivery("email", "a@b.co"), Rendered("s", "t"))
    assert not result.ok and "No email account" in result.error


# ── webhook ───────────────────────────────────────────────────────────────────────


async def test_webhook_posts_signed_json(monkeypatch):
    calls = []

    async def fake_post(url, raw_body, headers):
        calls.append((url, raw_body, headers))
        return True, 200, None

    monkeypatch.setattr(webhook_service, "_post_webhook", fake_post)
    sender = WebhookSender(ChannelConfig(provider="signed_post", sender_identity="https://hooks.example.com/x", credentials={"secret": "s3cret"}))
    result = await sender.send(_delivery("webhook", "https://hooks.example.com/x"), Rendered("s", "t"))
    assert result.ok
    url, raw, headers = calls[0]
    assert url == "https://hooks.example.com/x"
    assert headers["X-FBOS-Signature"] == webhook_service.sign_payload("s3cret", raw)
    body = json.loads(raw)
    assert body["event"] == "delivery.task.assigned.v1" and body["data"]["title"] == "Task assigned"
    assert sender.address_for(Recipient(type="user")) == "https://hooks.example.com/x"


async def test_webhook_server_errors_retry_and_client_errors_do_not(monkeypatch):
    sender = WebhookSender(ChannelConfig(provider="signed_post", credentials={"secret": "s"}))
    for status_code, retryable in ((503, True), (429, True), (None, True), (400, False), (404, False)):
        async def fake_post(url, raw_body, headers, code=status_code):
            return False, code, "nope"

        monkeypatch.setattr(webhook_service, "_post_webhook", fake_post)
        result = await sender.send(_delivery("webhook", "https://h.example.com"), Rendered("s", "t"))
        assert result.ok is False and result.retryable is retryable, status_code
    assert (await WebhookSender().send(_delivery("webhook", "https://h"), Rendered("s", "t"))).ok is False


# ── whatsapp and sms with the fake provider ───────────────────────────────────────


async def test_whatsapp_and_sms_send_through_the_fake_provider():
    FakeProvider.sent.clear()
    for channel in ("whatsapp", "sms"):
        sender = registry.build(channel, ChannelConfig(provider="fake", sender_identity="FBOS"))
        result = await sender.send(_delivery(channel, "98765 43210", recipient_type="customer"), Rendered("s", "Hello"))
        assert result.ok and result.provider_message_id.startswith("fake-")
    assert [m["to"] for m in FakeProvider.sent] == ["+919876543210", "+919876543210"]
    assert FakeProvider.sent[0]["text"] == "Hello"


async def test_messaging_refuses_bad_numbers_and_unknown_providers():
    sender = registry.build("whatsapp", ChannelConfig(provider="fake"))
    bad = await sender.send(_delivery("whatsapp", "12345"), Rendered("s", "t"))
    assert not bad.ok and bad.error == "bad phone number" and not bad.retryable
    other = registry.build("sms", ChannelConfig(provider="ghost"))
    assert (await other.send(_delivery("sms", "9876543210"), Rendered("s", "t"))).ok is False
    assert sender.address_for(Recipient(type="user", phone="9876543210")) == "9876543210"


async def test_fake_provider_callbacks_are_parsed():
    sender = registry.build("whatsapp", ChannelConfig(provider="fake"))
    body = json.dumps({"events": [{"id": "m1", "status": "delivered"}, {"id": "m2", "status": "bounced", "to": "+9198"}, {"id": "m3", "status": "weird"}]}).encode()
    events = sender.parse_webhook({}, body)
    assert [(e.provider_message_id, e.status) for e in events] == [("m1", "delivered"), ("m2", "bounced")]
    assert sender.parse_webhook({}, b"not json") == []
    assert registry.build("email").parse_webhook({}, body) == []


# ── phone numbers ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+91 98765-43210", "+919876543210"),
        ("9876543210", "+919876543210"),
        ("09876543210", "+919876543210"),
        ("(98765) 43210", "+919876543210"),
        ("0091 98765 43210", "+919876543210"),
        ("+14155552671", "+14155552671"),
        ("12345", None),
        ("98765432", None),
        ("abc", None),
        ("+0123456789", None),
        ("", None),
        (None, None),
    ],
)
async def test_phone_numbers_are_normalised_to_e164(raw, expected):
    assert normalize_phone(raw) == expected


async def test_default_country_can_change():
    assert normalize_phone("4155552671", "1") == "+14155552671"


# ── templates ─────────────────────────────────────────────────────────────────────


async def test_render_replaces_variables_and_nothing_else():
    values = {"name": "Asha", "n": 3, "ok": True, "x": "{{name}}"}
    assert renderer.render("Hi {{name}} {{ n }} {{ok}} {{missing}}!", values) == "Hi Asha 3 yes !"
    # A value is inserted once and never read again.
    assert renderer.render("{{x}}", values) == "{{name}}"
    # No expressions, attributes or code: these are not variables, so they stay as written.
    for text in ("{{1+1}}", "{{name.__class__}}", "{{ name|upper }}", "{% if 1 %}x{% endif %}", "${name}"):
        assert renderer.render(text, values) == text
    assert renderer.render("{{__class__}}{{__import__}}", values) == ""
    assert renderer.variables_in("{{a}} {{ b }} {{a}} {{1x}}") == ["a", "b"]


async def test_subject_is_one_line():
    subject = renderer.render_subject("Hello {{name}}", {"name": "Asha\r\nBcc: evil@example.com"})
    assert "\n" not in subject and "\r" not in subject
    assert renderer.one_line("a\nb\r\nc") == "a b c"


async def test_event_values_carry_title_body_and_customer_name():
    values = renderer.event_values({"x": 1, "title": "From data"}, title="T", body="B", customer={"name": "Asha"})
    assert values == {"title": "From data", "body": "B", "customer_name": "Asha", "x": 1}


# ── masking ───────────────────────────────────────────────────────────────────────


async def test_masking():
    assert masking.mask_email("asha@example.com") == "a***@e***.com"
    assert masking.mask_phone("+919800000001") == "+91********01"
    assert masking.mask_phone("123") == "***"
    assert masking.mask_address("asha@example.com") == "a***@e***.com"
    assert masking.mask_address("+919800000001") == "+91********01"
    assert masking.mask_in_text("rejected asha@example.com now", "asha@example.com") == "rejected a***@e***.com now"
    assert masking.mask_in_text(None, "x") is None


async def test_local_numbers_follow_the_countrys_length():
    assert normalize_phone("0501234567", "971") == "+971501234567"
    assert normalize_phone("81234567", "65") == "+6581234567"
    assert normalize_phone("812345", "65") is None
    assert normalize_phone("612345678", "33") == "+33612345678"  # a country not listed: 6 to 12 digits
