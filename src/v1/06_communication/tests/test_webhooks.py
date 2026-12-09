"""U4 Communication outbound webhook settings: create, mask secrets, update, rotate, signed test & dispatch."""
import asyncio
import uuid

import pytest

from dependencies import get_actor
from main import app
from services import webhook_service
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"


def _act_as(user_type: str) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID,
        organization_id=TEST_ORG_ID,
        user_type=user_type,
        name="Org Admin" if user_type == "client_admin" else "Employee",
    )


async def test_webhook_crud_secret_masking_rotation_and_url_validation(async_client):
    # Non-admin employee is denied.
    res = await async_client.get(f"{BASE}/webhook-subscriptions")
    assert res.status_code == 403

    _act_as("client_admin")
    admin_client = async_client

    # SSRF / unsafe / invalid URLs are rejected.
    bad = await admin_client.post(
        f"{BASE}/webhook-subscriptions",
        json={"url": "http://127.0.0.1:9000/hook", "event_types": ["revenue.lead.created.v1"]},
    )
    assert bad.status_code == 422

    # Creation reveals the full signing secret once.
    created = await admin_client.post(
        f"{BASE}/webhook-subscriptions",
        json={
            "url": "https://hooks.acme.example/fbos",
            "event_types": ["revenue.lead.created.v1", "revenue.quotation.approved.v1"],
            "description": "CRM Sync",
        },
    )
    assert created.status_code == 201, created.text
    sub = created.json()
    full_secret = sub["secret"]
    assert full_secret.startswith("whsec_") and "•" not in full_secret
    assert sub["description"] == "CRM Sync" and sub["status"] == "active"

    # List & get mask the signing secret.
    listed = (await admin_client.get(f"{BASE}/webhook-subscriptions")).json()["data"]
    assert len(listed) == 1
    assert listed[0]["secret"] == f"whsec_••••{full_secret[-4:]}"
    fetched = (await admin_client.get(f"{BASE}/webhook-subscriptions/{sub['id']}")).json()
    assert fetched["secret"] == f"whsec_••••{full_secret[-4:]}"

    # Update URL, events, description, and pause status.
    updated = await admin_client.patch(
        f"{BASE}/webhook-subscriptions/{sub['id']}",
        json={
            "url": "https://hooks.acme.example/v2/fbos",
            "event_types": ["revenue.lead.created.v1"],
            "description": "CRM Sync v2",
            "status": "paused",
        },
    )
    assert updated.status_code == 200, updated.text
    up_body = updated.json()
    assert (up_body["url"], up_body["event_types"], up_body["description"], up_body["status"]) == (
        "https://hooks.acme.example/v2/fbos",
        ["revenue.lead.created.v1"],
        "CRM Sync v2",
        "paused",
    )
    assert up_body["secret"] == f"whsec_••••{full_secret[-4:]}"

    # Rotate secret reveals new full secret once and changes future masked tail.
    rotated = await admin_client.post(f"{BASE}/webhook-subscriptions/{sub['id']}/rotate-secret")
    assert rotated.status_code == 200
    new_secret = rotated.json()["secret"]
    assert new_secret.startswith("whsec_") and new_secret != full_secret and "•" not in new_secret
    listed_after = (await admin_client.get(f"{BASE}/webhook-subscriptions")).json()["data"]
    assert listed_after[0]["secret"] == f"whsec_••••{new_secret[-4:]}"

    # Delete removes subscription.
    deleted = await admin_client.delete(f"{BASE}/webhook-subscriptions/{sub['id']}")
    assert deleted.status_code == 204
    assert (await admin_client.get(f"{BASE}/webhook-subscriptions/{sub['id']}")).status_code == 404


async def test_webhook_test_and_notification_event_dispatch_with_hmac_signature(async_client, monkeypatch):
    _act_as("client_admin")
    admin_client = async_client
    sent: list[tuple[str, bytes, dict[str, str]]] = []

    async def fake_post(url: str, raw_body: bytes, headers: dict[str, str]):
        sent.append((url, raw_body, headers))
        if "fail" in url:
            return False, 502, "Webhook endpoint returned HTTP 502"
        return True, 200, None

    monkeypatch.setattr(webhook_service, "_post_webhook", fake_post)

    sub1 = (
        await admin_client.post(
            f"{BASE}/webhook-subscriptions",
            json={"url": "https://hooks.acme.example/events", "event_types": ["revenue.lead.assigned.v1"]},
        )
    ).json()
    sub2 = (
        await admin_client.post(
            f"{BASE}/webhook-subscriptions",
            json={"url": "https://hooks.acme.example/paused", "event_types": ["*"]},
        )
    ).json()
    await admin_client.patch(f"{BASE}/webhook-subscriptions/{sub2['id']}", json={"status": "paused"})

    # Test delivery sends real HMAC-SHA256 signed POST and returns synchronous delivery status.
    test_res = await admin_client.post(f"{BASE}/webhook-subscriptions/{sub1['id']}/test")
    assert test_res.status_code == 200, test_res.text
    tbody = test_res.json()
    assert tbody["delivered"] is True and tbody["status_code"] == 200
    assert len(sent) == 1
    url, raw_body, headers = sent[0]
    assert url == "https://hooks.acme.example/events"
    assert headers["X-FBOS-Event"] == "webhook.test"
    assert headers["X-FBOS-Signature"] == webhook_service.sign_payload(sub1["secret"], raw_body)

    # Notification dispatch hits active matching subscriptions only, ignoring paused ones.
    sent.clear()
    notif = await admin_client.post(
        "/internal/notifications",
        json={
            "organization_id": str(TEST_ORG_ID),
            "recipient_user_ids": [str(TEST_USER_ID)],
            "event_type": "revenue.lead.assigned.v1",
            "title": "New Lead Assigned",
            "subject": {"type": "lead", "id": str(uuid.uuid4())},
        },
    )
    assert notif.status_code == 201
    assert len(sent) == 1
    _, nbody, nheaders = sent[0]
    assert nheaders["X-FBOS-Event"] == "revenue.lead.assigned.v1"
    assert nheaders["X-FBOS-Signature"] == webhook_service.sign_payload(sub1["secret"], nbody)

    # Non-matching event does not trigger sub1.
    sent.clear()
    other_notif = await admin_client.post(
        "/internal/notifications",
        json={
            "organization_id": str(TEST_ORG_ID),
            "recipient_user_ids": [str(TEST_USER_ID)],
            "event_type": "people.leave.requested.v1",
            "title": "Leave Request",
        },
    )
    assert other_notif.status_code == 201 and sent == []


async def test_webhooks_never_reach_private_or_internal_addresses(async_client, monkeypatch):
    _act_as("client_admin")
    for url in (
        "http://10.0.0.5/hook",
        "http://192.168.1.10/hook",
        "http://[::1]/hook",
        "http://identity:8001/api/identity/v1/internal/people",
        "http://metadata.google.internal/",
    ):
        res = await async_client.post(f"{BASE}/webhook-subscriptions", json={"url": url, "event_types": ["*"]})
        assert res.status_code == 422, (url, res.text)

    # A public-looking name that resolves to a private address is refused when sending, not just when saved.
    async def private_lookup(host, port, **kwargs):
        return [(None, None, None, "", ("10.1.2.3", 0))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", private_lookup)
    delivered, status_code, error = await webhook_service._post_webhook("https://hooks.acme.example/x", b"{}", {})
    assert (delivered, status_code) == (False, None) and "public address" in error
