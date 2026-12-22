"""Indian SMS (DLT) through MSG91, Fast2SMS and Twilio; provider templates on messages; the SMS default template."""
import json
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx
import pytest

import channels.messaging as messaging
from channels.base import ChannelConfig, OutboundDelivery, Rendered
from channels.messaging import Fast2SmsProvider, Msg91Provider, SmsSender, TwilioProvider, WaalfaProvider
from dependencies import get_actor
from main import app
from models.notification import NotificationTemplate
from services.channel_worker import Context, Job, render_for
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

TEMPLATES = "/api/communication/v1/notification-templates"
TASK_EVENT = "delivery.task.assigned.v1"


@pytest.fixture
def provider_http(monkeypatch):
    """Answers every call with `reply` and records the requests."""
    state = {"requests": [], "reply": httpx.Response(200, json={})}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    real = httpx.AsyncClient
    monkeypatch.setattr(messaging.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


def _body(state):
    return json.loads(state["requests"][-1].content)


# ── MSG91 ──────────────────────────────────────────────────────────────────────────


async def test_msg91_sends_the_flow_with_its_variables_in_order(provider_http):
    provider_http["reply"] = httpx.Response(200, json={"type": "success", "message": "5762846b4f8d"})
    result = await Msg91Provider().send_message(
        "+919876543210", "ignored", "FILLIP", {"authkey": "k"}, template_id="flow1", values=["TSK-104", "Asha Rao"]
    )
    assert result.ok and result.provider_message_id == "5762846b4f8d"
    request = provider_http["requests"][0]
    assert str(request.url) == "https://control.msg91.com/api/v5/flow/" and request.headers["authkey"] == "k"
    assert _body(provider_http) == {
        "flow_id": "flow1", "sender": "FILLIP", "recipients": [{"mobiles": "919876543210", "VAR1": "TSK-104", "VAR2": "Asha Rao"}],
    }


async def test_msg91_error_says_why(provider_http):
    provider_http["reply"] = httpx.Response(200, json={"type": "error", "message": "flow id missing"})
    result = await Msg91Provider().send_message("+919876543210", "x", "FILLIP", {"authkey": "k"}, template_id="f")
    assert not result.ok and not result.retryable and "flow id missing" in result.error


# ── Fast2SMS ───────────────────────────────────────────────────────────────────────


async def test_fast2sms_sends_the_dlt_message_to_ten_digits(provider_http):
    provider_http["reply"] = httpx.Response(200, json={"return": True, "request_id": "lwdtp7cjyqxvfe9", "message": ["sent"]})
    result = await Fast2SmsProvider().send_message(
        "+919876543210", "x", "FSTSMS", {"api_key": "key"}, template_id="111111", values=["A|B", "C"]
    )
    assert result.ok and result.provider_message_id == "lwdtp7cjyqxvfe9"
    assert provider_http["requests"][0].headers["authorization"] == "key"
    assert _body(provider_http) == {
        "route": "dlt", "sender_id": "FSTSMS", "message": 111111, "variables_values": "A/B|C", "numbers": "9876543210",
    }


async def test_fast2sms_refuses_numbers_outside_india_without_calling(provider_http):
    result = await Fast2SmsProvider().send_message("+14155552671", "x", "FSTSMS", {"api_key": "k"}, template_id="1")
    assert not result.ok and provider_http["requests"] == []


async def test_fast2sms_false_return_is_a_failure(provider_http):
    provider_http["reply"] = httpx.Response(400, json={"return": False, "message": "Invalid Message ID"})
    result = await Fast2SmsProvider().send_message("+919876543210", "x", "S", {"api_key": "k"}, template_id="1")
    assert not result.ok and "Invalid Message ID" in result.error and not result.retryable


# ── Twilio ─────────────────────────────────────────────────────────────────────────


async def test_twilio_sends_the_text_as_written(provider_http):
    provider_http["reply"] = httpx.Response(201, json={"sid": "SM123", "status": "queued"})
    result = await TwilioProvider().send_message(
        "+919876543210", "Task TSK-104 is assigned to you. -FILLIP", "FILLIP", {"account_sid": "AC1", "auth_token": "tok"}
    )
    assert result.ok and result.provider_message_id == "SM123"
    request = provider_http["requests"][0]
    assert str(request.url) == "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages.json"
    assert request.headers["Authorization"].startswith("Basic ")
    form = parse_qs(request.content.decode())
    assert form == {"To": ["+919876543210"], "From": ["FILLIP"], "Body": ["Task TSK-104 is assigned to you. -FILLIP"]}


async def test_twilio_error_is_read_and_busy_is_retried(provider_http):
    provider_http["reply"] = httpx.Response(400, json={"code": 21211, "message": "Invalid 'To' Phone Number"})
    result = await TwilioProvider().send_message("+919876543210", "x", "S", {"account_sid": "A", "auth_token": "secret"})
    assert not result.ok and "Invalid 'To'" in result.error and "secret" not in result.error
    provider_http["reply"] = httpx.Response(503, text="")
    assert (await TwilioProvider().send_message("+919876543210", "x", "S", {"account_sid": "A", "auth_token": "t"})).retryable


# ── shared ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider", [Msg91Provider(), Fast2SmsProvider()])
async def test_dlt_providers_need_a_template_id_and_say_where_to_set_it(provider_http, provider):
    result = await provider.send_message("+919876543210", "x", "S", {"authkey": "k", "api_key": "k"})
    assert not result.ok and "DLT template" in result.error and provider_http["requests"] == []


@pytest.mark.parametrize("provider", [Msg91Provider(), Fast2SmsProvider(), TwilioProvider()])
async def test_unreachable_is_retried(provider_http, provider):
    provider_http["reply"] = httpx.ConnectError("down")
    result = await provider.send_message("+919876543210", "x", "S", {"authkey": "k", "api_key": "k", "account_sid": "A"}, template_id="1")
    assert not result.ok and result.retryable


async def test_values_are_one_line_and_at_most_30_characters(provider_http):
    provider_http["reply"] = httpx.Response(200, json={"type": "success", "message": "m"})
    await Msg91Provider().send_message("+919876543210", "x", "S", {"authkey": "k"}, template_id="f", values=["a\nb " + "x" * 40])
    assert _body(provider_http)["recipients"][0]["VAR1"] == ("a b " + "x" * 40)[:30]


async def test_sms_offers_the_three_providers_with_their_keys():
    assert SmsSender.providers == {
        "fake": (), "msg91": ("authkey",), "fast2sms": ("api_key",), "twilio": ("account_sid", "auth_token"),
    }


async def test_the_sms_channel_passes_the_messages_template(provider_http):
    provider_http["reply"] = httpx.Response(200, json={"type": "success", "message": "m"})
    sender = SmsSender(ChannelConfig(provider="msg91", sender_identity="FILLIP", credentials={"authkey": "k"}))
    delivery = OutboundDelivery(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), notification_id=uuid.uuid4(), channel_type="sms",
        address="9876543210", recipient_type="user", event_type="e", title="t", body="b",
    )
    result = await sender.send(delivery, Rendered(subject="s", text="t", provider_template_id="flow9", template_values=("v1",)))
    assert result.ok and _body(provider_http)["flow_id"] == "flow9"


async def test_waalfa_uses_the_messages_own_template_and_values(provider_http):
    provider_http["reply"] = httpx.Response(200, json={"msg_id": "w"})
    await WaalfaProvider().send_message(
        "+919876543210", "x", "channel_default", {"api_token": "t", "phone_number_id": "1"}, template_id="task_assigned", values=["TSK-1", "Asha"]
    )
    body = _body(provider_http)
    assert body["template_name"] == "task_assigned" and body["templateParams"] == ["TSK-1", "Asha"]


# ── templates in FBOS ──────────────────────────────────────────────────────────────


def _act_as():
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="client_admin", name="Admin", permissions=frozenset()
    )


async def test_a_message_keeps_its_template_id_and_values(async_client):
    _act_as()
    res = await async_client.put(
        f"{TEMPLATES}/{TASK_EVENT}/sms",
        json={"body": "Task {#alphanumeric#} is assigned to you. -FILLIP", "provider_template_id": " 1707123 ", "values": ["{{task_code}}"]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["provider_template_id"] == "1707123" and res.json()["values"] == ["{{task_code}}"]


async def test_template_values_may_use_only_the_events_variables(async_client):
    _act_as()
    res = await async_client.put(f"{TEMPLATES}/{TASK_EVENT}/sms", json={"body": "x", "provider_template_id": "1", "values": ["{{password}}"]})
    assert res.status_code == 422 and "password" in res.text


async def test_provider_templates_are_for_sms_and_whatsapp_only(async_client):
    _act_as()
    res = await async_client.put(f"{TEMPLATES}/{TASK_EVENT}/email", json={"body": "x", "provider_template_id": "1"})
    assert res.status_code == 422


async def test_the_default_template_is_for_sms_and_whatsapp_and_offers_the_built_in_variables(async_client):
    _act_as()
    ok = await async_client.put(
        f"{TEMPLATES}/default/sms", json={"body": "FBOS update: {#alphanumeric#} -FILLIP", "provider_template_id": "1707", "values": ["{{title}}"]}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["variables"] == ["title", "body", "customer_name"]
    assert [t["event_type"] for t in (await async_client.get(TEMPLATES)).json()] == ["default"]
    assert (await async_client.put(f"{TEMPLATES}/default/email", json={"body": "x"})).status_code == 422
    assert (await async_client.put(f"{TEMPLATES}/default/sms", json={"body": "x", "values": ["{{task_code}}"]})).status_code == 422
    assert (await async_client.delete(f"{TEMPLATES}/default/sms")).status_code == 204


def _job(event=TASK_EVENT, channel="sms"):
    return Job(
        delivery_id=uuid.uuid4(), organization_id=TEST_ORG_ID, notification_id=uuid.uuid4(), channel_type=channel,
        address="+919876543210", recipient_type="user", user_id=None, attempts=0, fallback_of_id=None, event_type=event,
        title="Task TSK-104 assigned to you", body="Update the pricing page", action_url=None,
        data={"task_code": "TSK-104"}, customer={}, notification_created_at=datetime.now(timezone.utc),
    )


def _template(code, body, template_id=None, values=None, channel="sms"):
    return NotificationTemplate(
        organization_id=TEST_ORG_ID, code=code, channel_type=channel, locale="en", version_no=1, body=body,
        provider_template_id=template_id, variables_schema={"values": values} if values else None, status="active",
    )


async def test_an_event_without_its_own_message_uses_the_sms_default():
    ctx = Context(templates={(TEST_ORG_ID, "default", "sms"): _template("default", "FBOS: {{title}}", "1707", ["{{title}}"])})
    rendered = render_for(_job(), "sms", ctx)
    assert rendered.provider_template_id == "1707" and rendered.template_values == ("Task TSK-104 assigned to you",)
    assert rendered.text == "FBOS: Task TSK-104 assigned to you"


async def test_an_events_own_message_wins_over_the_default():
    ctx = Context(templates={
        (TEST_ORG_ID, "default", "sms"): _template("default", "d", "1707"),
        (TEST_ORG_ID, TASK_EVENT, "sms"): _template(TASK_EVENT, "Task {{task_code}}", "1708", ["{{task_code}}"]),
    })
    rendered = render_for(_job(), "sms", ctx)
    assert rendered.provider_template_id == "1708" and rendered.template_values == ("TSK-104",)


async def test_a_default_template_without_values_sends_the_title():
    ctx = Context(templates={(TEST_ORG_ID, "default", "sms"): _template("default", "d", "1707")})
    assert render_for(_job(), "sms", ctx).template_values == ("Task TSK-104 assigned to you",)


async def test_email_never_uses_the_sms_default():
    ctx = Context(templates={(TEST_ORG_ID, "default", "sms"): _template("default", "d", "1707")})
    rendered = render_for(_job(channel="email"), "email", ctx)
    assert rendered.provider_template_id is None and rendered.template_values == ()


async def test_send_a_test_goes_through_the_channels_default_template(async_client, monkeypatch):
    import services.crypto as crypto
    from channels.messaging import FakeProvider
    monkeypatch.setattr(crypto.settings, "field_encryption_key", "kQ1zVn0cK6m0vS8mWc5W0b5P7y2m0w4s9m8x3b6l1Ck=")
    _act_as()
    channel = (await async_client.post(
        "/api/communication/v1/notification-channels",
        json={"channel_type": "sms", "provider": "fake", "sender_identity": "FILLIP", "credentials": {}},
    )).json()
    await async_client.put(f"{TEMPLATES}/default/sms", json={"body": "FBOS: {{title}}", "provider_template_id": "1707", "values": ["{{title}}"]})
    res = await async_client.post(f"/api/communication/v1/notification-channels/{channel['id']}/test", json={"address": "9876543210"})
    assert res.json()["ok"] is True
    sent = FakeProvider.sent[-1]
    assert sent["template_id"] == "1707" and sent["values"] == ["FBOS test message"] and sent["text"] == "FBOS: FBOS test message"
