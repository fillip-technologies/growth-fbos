import logging
import uuid

import httpx
import pytest

from config import settings
from schemas.auth import PasswordForgotRequest
from services.auth_service import auth_service
from services.communication_mail_client import CommunicationMailClient, communication_mail_client
from services.email_service import email_service
from services.event_publisher import event_publisher
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


def _smtp_spy(monkeypatch: pytest.MonkeyPatch) -> list:
    smtp_sent: list = []

    def fake_send_sync(msg):
        smtp_sent.append(msg)

    monkeypatch.setattr(email_service, "_send_sync", fake_send_sync)
    return smtp_sent


def _enable_smtp(monkeypatch: pytest.MonkeyPatch, *, configured: bool = True) -> None:
    monkeypatch.setattr(settings, "mail_enabled", True)
    monkeypatch.setattr(settings, "mail_host", "smtp.identity.example" if configured else "")
    monkeypatch.setattr(settings, "mail_username", "noreply@identity.example" if configured else "")
    monkeypatch.setattr(settings, "mail_from_address", "noreply@identity.example" if configured else "")


async def test_mail_disabled_calls_neither_communication_nor_smtp(monkeypatch):
    monkeypatch.setattr(settings, "mail_enabled", False)
    smtp_sent = _smtp_spy(monkeypatch)
    comm_calls: list[dict] = []

    async def fake_comm(email: dict):
        comm_calls.append(email)
        return "sent"

    monkeypatch.setattr(communication_mail_client, "send", fake_comm)
    ok = await email_service.send(
        "user@example.com",
        "Welcome",
        "Body",
        "<p>Body</p>",
        organization_id=str(TEST_ORG_ID),
        source="identity.invitation",
    )
    assert ok is False
    assert comm_calls == []
    assert smtp_sent == []


async def test_company_mail_sent_skips_smtp_even_without_identity_smtp_settings(monkeypatch):
    _enable_smtp(monkeypatch, configured=False)
    smtp_sent = _smtp_spy(monkeypatch)
    comm_calls: list[dict] = []

    async def fake_comm(email: dict):
        comm_calls.append(email)
        return "sent"

    monkeypatch.setattr(communication_mail_client, "send", fake_comm)
    ok = await email_service.send(
        "user@example.com",
        "Hello",
        "Plain",
        "<p>Rich</p>",
        organization_id=str(TEST_ORG_ID),
        source="identity.invitation",
    )
    assert ok is True
    assert smtp_sent == []
    assert comm_calls == [
        {
            "to": ["user@example.com"],
            "subject": "Hello",
            "text": "Plain",
            "html": "<p>Rich</p>",
            "organization_id": str(TEST_ORG_ID),
            "source": "identity.invitation",
            "can_use_any": False,
            "log_body": False,
        }
    ]


@pytest.mark.parametrize("outcome", ["no_account", "failed", None])
async def test_fallback_to_server_smtp_when_communication_not_sent(monkeypatch, outcome):
    _enable_smtp(monkeypatch, configured=True)
    smtp_sent = _smtp_spy(monkeypatch)

    async def fake_comm(email: dict):
        return outcome

    monkeypatch.setattr(communication_mail_client, "send", fake_comm)
    ok = await email_service.send(
        "user@example.com",
        "Fallback",
        "Plain",
        "<p>Rich</p>",
        organization_id=str(TEST_ORG_ID),
        source="identity.invitation",
    )
    assert ok is True
    assert len(smtp_sent) == 1
    assert smtp_sent[0]["To"] == "user@example.com"


async def test_unstarted_client_falls_back_to_smtp(monkeypatch):
    _enable_smtp(monkeypatch, configured=True)
    smtp_sent = _smtp_spy(monkeypatch)
    communication_mail_client.stop()
    ok = await email_service.send(
        "user@example.com",
        "No URL",
        "Plain",
        organization_id=str(TEST_ORG_ID),
        source="identity.password_reset",
    )
    assert ok is True
    assert len(smtp_sent) == 1


async def test_send_invitation_passes_org_and_source_and_never_logs_tokens(monkeypatch, caplog):
    _enable_smtp(monkeypatch, configured=False)
    smtp_sent = _smtp_spy(monkeypatch)
    captured: list[dict] = []
    secret_token = "inv_super_secret_token_987654"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/emails"
        assert request.headers["X-FBOS-Internal-Token"] == "secret-tok"
        import json

        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"message_id": "<1@acme.test>", "from_address": "a@acme.test", "from_name": "Acme", "recipients": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://comm") as http:
        communication_mail_client.start(http, "secret-tok")
        try:
            with caplog.at_level(logging.DEBUG, logger="identity"):
                ok = await email_service.send_invitation(
                    {
                        "email": "invitee@example.com",
                        "invitation_token": secret_token,
                        "organization_id": str(TEST_ORG_ID),
                        "organization_name": "Acme Org",
                        "user_type": "employee",
                    }
                )
        finally:
            communication_mail_client.stop()

    assert ok is True
    assert smtp_sent == []
    assert len(captured) == 1
    assert captured[0]["organization_id"] == str(TEST_ORG_ID)
    assert captured[0]["source"] == "identity.invitation"
    assert captured[0]["log_body"] is False
    assert secret_token in captured[0]["text"]
    assert all(secret_token not in record.getMessage() for record in caplog.records)

    assert settings.communication_timeout_seconds == 45.0


async def test_communication_client_return_codes_and_reset_event_carries_org_id(db_session, monkeypatch, caplog):
    # Check CommunicationMailClient HTTP/exception return values directly.
    client = CommunicationMailClient()
    assert await client.send({"to": ["a@b.test"], "subject": "S", "text": "B"}) is None

    async def call_with(handler) -> str | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://comm") as http:
            client.start(http, "tok")
            try:
                return await client.send(
                    {"to": ["a@b.test"], "subject": "S", "text": "tok_secret_body", "organization_id": str(TEST_ORG_ID), "source": "identity.password_reset"}
                )
            finally:
                client.stop()

    assert (
        await call_with(
            lambda req: httpx.Response(422, json={"detail": {"code": "MAIL_ACCOUNT_REQUIRED", "message": "None"}})
        )
        == "no_account"
    )
    assert await call_with(lambda req: httpx.Response(502, json={"detail": {"code": "MAIL_SEND_FAILED"}})) == "failed"

    def raise_connect(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=req)

    assert await call_with(raise_connect) == "failed"
    assert await call_with(lambda req: httpx.Response(500, content=b"not-json")) == "failed"

    # Password reset event includes organization_id and dispatches send_password_reset with it.
    events: list[tuple[str, dict]] = []
    dispatched: list[tuple[str, str, str | None]] = []

    async def fake_publish(event_type: str, data: dict):
        events.append((event_type, data))
        return await original_publish(event_type, data)

    async def fake_reset_send(to: str, token: str, organization_id: str | None = None) -> bool:
        dispatched.append((to, token, organization_id))
        return True

    original_publish = event_publisher.publish
    monkeypatch.setattr(event_publisher, "publish", fake_publish)
    monkeypatch.setattr(email_service, "send_password_reset", fake_reset_send)

    with caplog.at_level(logging.DEBUG, logger="identity"):
        await auth_service.forgot_password(db_session, PasswordForgotRequest(email="test@example.com"))

    import asyncio

    if event_publisher._tasks:
        await asyncio.gather(*event_publisher._tasks)

    assert len(events) == 1
    assert events[0][0] == "identity.password.reset_requested.v1"
    assert events[0][1]["organization_id"] == str(TEST_ORG_ID)
    reset_token = events[0][1]["token"]
    assert dispatched == [("test@example.com", reset_token, str(TEST_ORG_ID))]
    assert all(reset_token not in record.getMessage() and "tok_secret_body" not in record.getMessage() for record in caplog.records)
