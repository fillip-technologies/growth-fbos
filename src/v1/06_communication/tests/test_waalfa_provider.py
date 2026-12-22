"""WhatsApp through Waalfa: what is sent, and how its answers are read. No network: httpx is mocked."""
import json

import httpx
import pytest

import channels.messaging as messaging
from channels.base import ChannelConfig, OutboundDelivery, Rendered
from channels.messaging import WaalfaProvider, WhatsAppSender, SmsSender

pytestmark = pytest.mark.asyncio


@pytest.fixture
def waalfa(monkeypatch):
    """Answers every call with `reply` and records the requests."""
    state = {"requests": [], "reply": httpx.Response(200, json={"msg_id": "wamid.ABC"})}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        return reply

    real = httpx.AsyncClient
    monkeypatch.setattr(messaging.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


async def test_a_template_message_carries_the_text_as_its_one_variable(waalfa):
    result = await WaalfaProvider().send_message("+919876543210", "Task TSK-1\nis yours", "fbos_notice", {"api_token": "tok", "phone_number_id": "1234"})
    assert result.ok and result.provider_message_id == "wamid.ABC"
    request = waalfa["requests"][0]
    assert str(request.url) == "https://waalfa.com/api/v1/messages/send"
    assert request.headers["Authorization"] == "Bearer tok"
    assert json.loads(request.content) == {
        "to": "919876543210", "name": "FBOS", "phone_number_id": "1234", "message_type": "template",
        "template_name": "fbos_notice", "templateParams": ["Task TSK-1 is yours"],
    }


async def test_text_sends_plain_text(waalfa):
    await WaalfaProvider().send_message("+919876543210", "Hello", "TEXT", {"api_token": "tok", "phone_number_id": "1234"})
    body = json.loads(waalfa["requests"][0].content)
    assert body["message_type"] == "text" and body["text"] == {"body": "Hello"}


async def test_the_message_id_is_found_where_waalfa_puts_it(waalfa):
    waalfa["reply"] = httpx.Response(200, json={"data": {"message_id": "wamid.XYZ"}})
    assert (await WaalfaProvider().send_message("+911234567890", "x", "t", {"api_token": "t"})).provider_message_id == "wamid.XYZ"


@pytest.mark.parametrize(("reply", "retryable"), [
    (httpx.Response(401, json={"message": "Invalid token"}), False),
    (httpx.Response(429, text="slow down"), True),
    (httpx.Response(503, text=""), True),
    (httpx.ConnectError("down"), True),
])
async def test_a_refusal_says_why_and_whether_to_try_again(waalfa, reply, retryable):
    waalfa["reply"] = reply
    result = await WaalfaProvider().send_message("+919876543210", "x", "t", {"api_token": "bad"})
    assert not result.ok and result.retryable is retryable
    assert "Waalfa" in result.error and "bad" not in result.error


async def test_whatsapp_offers_waalfa_with_a_token_and_sms_does_not():
    assert WhatsAppSender.providers["waalfa"] == ("api_token", "phone_number_id")
    assert "waalfa" not in SmsSender.providers


async def test_the_whatsapp_channel_sends_through_waalfa(waalfa):
    sender = WhatsAppSender(ChannelConfig(provider="waalfa", sender_identity="fbos_notice", credentials={"api_token": "tok", "phone_number_id": "1234"}))
    import uuid
    delivery = OutboundDelivery(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), notification_id=uuid.uuid4(), channel_type="whatsapp",
        address="98765 43210", recipient_type="user", event_type="e", title="t", body="b",
    )
    result = await sender.send(delivery, Rendered(subject=None, text="Hi"))
    assert result.ok and json.loads(waalfa["requests"][0].content)["to"] == "919876543210"
