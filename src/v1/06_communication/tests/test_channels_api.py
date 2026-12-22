"""Channels, templates and the delivery log: guards, secrets, validation, masking, tenancy and audit."""
import uuid

import pytest
from sqlalchemy import select

import services.crypto as crypto
import services.webhook_service as webhook_service
from channels.messaging import FakeProvider
from dependencies import get_actor
from main import app
from models.notification import Delivery, Notification, NotificationChannel
from services.audit_client import audit_client
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/communication/v1"
CHANNELS, TEMPLATES, DELIVERIES = f"{BASE}/notification-channels", f"{BASE}/notification-templates", f"{BASE}/notification-deliveries"
KEY = "kQ1zVn0cK6m0vS8mWc5W0b5P7y2m0w4s9m8x3b6l1Ck="
OTHER_ORG = uuid.UUID("0191f3a2-0011-7011-8077-0000001b9999")


def _act_as(user_type="client_admin", org=TEST_ORG_ID, perms=frozenset()):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=org, user_type=user_type, name="Admin", permissions=perms
    )


@pytest.fixture(autouse=True)
def _encryption_key(monkeypatch):
    monkeypatch.setattr(crypto.settings, "field_encryption_key", KEY)


@pytest.fixture
def audit_log(monkeypatch):
    calls = []
    monkeypatch.setattr(audit_client, "record", lambda org, **event: calls.append((org, event)))
    return calls


async def _connect(client, channel_type="whatsapp", **overrides):
    body = {"channel_type": channel_type, "provider": "fake", "sender_identity": "FBOS", "credentials": {}, **overrides}
    return await client.post(CHANNELS, json=body)


# ── guards ────────────────────────────────────────────────────────────────────────


async def test_employee_is_refused_everywhere(async_client):
    sid = uuid.uuid4()
    calls = [
        ("GET", CHANNELS, None), ("POST", CHANNELS, {}), ("PATCH", f"{CHANNELS}/{sid}", {}), ("POST", f"{CHANNELS}/{sid}/test", {}),
        ("GET", TEMPLATES, None), ("PUT", f"{TEMPLATES}/delivery.task.assigned.v1/email", {"body": "x"}),
        ("DELETE", f"{TEMPLATES}/delivery.task.assigned.v1/email", None), ("GET", DELIVERIES, None),
    ]
    for method, url, body in calls:
        res = await async_client.request(method, url, json=body)
        assert res.status_code == 403, (method, url)


async def test_permission_holder_is_allowed(async_client):
    _act_as("employee", perms=frozenset({"communication.notification.manage"}))
    assert (await async_client.get(CHANNELS)).status_code == 200
    assert (await async_client.get(DELIVERIES)).status_code == 200


# ── channels ──────────────────────────────────────────────────────────────────────


async def test_list_shows_every_channel_and_whether_it_is_set_up(async_client, monkeypatch):
    import services.mail_service as mail_service

    monkeypatch.setattr(mail_service.settings, "mail_host", "")
    monkeypatch.setattr(mail_service.settings, "mail_from_address", "")
    monkeypatch.setattr(mail_service.settings, "mail_username", "")
    _act_as()
    channels = {c["channel_type"]: c for c in (await async_client.get(CHANNELS)).json()}
    assert set(channels) == {"in_app", "email", "whatsapp", "sms", "webhook"}
    assert channels["in_app"]["status"] == "active" and channels["in_app"]["built_in"] is True
    assert channels["whatsapp"]["status"] == "not_set_up" and channels["whatsapp"]["built_in"] is False
    assert channels["webhook"]["providers"] == {"signed_post": ["secret"]}
    assert channels["email"]["status"] == "not_set_up"  # no mail account, no server SMTP settings
    monkeypatch.setattr(mail_service.settings, "mail_host", "smtp.example.com")
    monkeypatch.setattr(mail_service.settings, "mail_from_address", "noreply@example.com")
    again = {c["channel_type"]: c for c in (await async_client.get(CHANNELS)).json()}
    assert again["email"]["status"] == "active"


async def test_connect_then_list_and_secrets_never_come_back(async_client, db_session, audit_log):
    _act_as()
    created = await _connect(async_client, "webhook", provider="signed_post", sender_identity="https://hooks.example.com/in",
                             credentials={"secret": "topsecret-value"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "active" and body["has_credentials"] is True and body["id"]
    assert "topsecret" not in created.text and "credentials" not in body
    listed = await async_client.get(CHANNELS)
    assert "topsecret" not in listed.text

    row = (await db_session.execute(select(NotificationChannel))).scalar_one()
    assert "topsecret" not in row.credentials_encrypted
    assert crypto.load_json(row.credentials_encrypted) == {"secret": "topsecret-value"}
    assert any(e["event_type"] == "communication.notification_channel.changed" for _, e in audit_log)
    assert "topsecret" not in str(audit_log)


async def test_validation(async_client):
    _act_as()
    assert (await _connect(async_client, "nope")).status_code == 422
    assert (await _connect(async_client, "email")).status_code == 422  # built in
    assert (await _connect(async_client, "whatsapp", provider="ghost")).status_code == 422
    assert (await _connect(async_client, "whatsapp", credentials={"token": "x"})).status_code == 422  # not used
    assert (await _connect(async_client, "webhook", provider="signed_post", sender_identity="https://h.example.com")).status_code == 422  # no secret
    private = await _connect(async_client, "webhook", provider="signed_post", sender_identity="http://127.0.0.1/x", credentials={"secret": "s"})
    assert private.status_code == 422


async def test_one_channel_of_a_type_per_organization(async_client):
    _act_as()
    assert (await _connect(async_client)).status_code == 201
    assert (await _connect(async_client)).status_code == 409


async def test_channels_are_per_organization(async_client):
    _act_as()
    created = (await _connect(async_client)).json()
    _act_as(org=OTHER_ORG)
    assert {c["channel_type"]: c["status"] for c in (await async_client.get(CHANNELS)).json()}["whatsapp"] == "not_set_up"
    assert (await async_client.patch(f"{CHANNELS}/{created['id']}", json={"status": "disabled"})).status_code == 404
    assert (await async_client.post(f"{CHANNELS}/{created['id']}/test", json={"address": "9876543210"})).status_code == 404


async def test_disable_and_change(async_client, audit_log):
    _act_as()
    cid = (await _connect(async_client)).json()["id"]
    audit_log.clear()
    off = await async_client.patch(f"{CHANNELS}/{cid}", json={"status": "disabled", "sender_identity": "FBOS2"})
    assert off.status_code == 200 and off.json()["status"] == "disabled" and off.json()["sender_identity"] == "FBOS2"
    assert {c[0] for c in audit_log[0][1]["changes"]} == {"status", "sender_identity"}
    again = await async_client.patch(f"{CHANNELS}/{cid}", json={"status": "disabled"})
    assert again.status_code == 200 and len(audit_log) == 1  # nothing changed, nothing recorded
    bad = await async_client.patch(f"{CHANNELS}/{cid}", json={"provider": "ghost", "credentials": {}})
    assert bad.status_code == 422


async def test_changing_the_provider_needs_new_credentials(async_client):
    _act_as()
    cid = (await _connect(async_client)).json()["id"]
    res = await async_client.patch(f"{CHANNELS}/{cid}", json={"provider": "fake"})
    assert res.status_code == 200  # same provider: fine
    sms = (await _connect(async_client, "sms")).json()["id"]
    assert (await async_client.patch(f"{CHANNELS}/{sms}", json={"provider": "ghost"})).status_code == 422


async def test_test_message_goes_through_the_provider(async_client):
    _act_as()
    FakeProvider.sent.clear()
    cid = (await _connect(async_client)).json()["id"]
    ok = await async_client.post(f"{CHANNELS}/{cid}/test", json={"address": "98765 43210"})
    assert ok.status_code == 200 and ok.json()["ok"] is True
    assert FakeProvider.sent[0]["to"] == "+919876543210" and "test message" in FakeProvider.sent[0]["text"]
    bad = (await async_client.post(f"{CHANNELS}/{cid}/test", json={"address": "123"})).json()
    assert bad["ok"] is False and bad["error"] == "bad phone number"
    none = (await async_client.post(f"{CHANNELS}/{cid}/test", json={})).json()
    assert none["ok"] is False


async def test_webhook_test_uses_its_own_url(async_client, monkeypatch):
    _act_as()
    seen = []

    async def fake_post(url, raw_body, headers):
        seen.append(url)
        return True, 200, None

    monkeypatch.setattr(webhook_service, "_post_webhook", fake_post)
    cid = (await _connect(async_client, "webhook", provider="signed_post", sender_identity="https://hooks.example.com/in",
                          credentials={"secret": "s"})).json()["id"]
    res = await async_client.post(f"{CHANNELS}/{cid}/test", json={})
    assert res.json()["ok"] is True and seen == ["https://hooks.example.com/in"]


async def test_settings_only_accept_known_channels(async_client):
    _act_as()
    res = await async_client.put(
        f"{BASE}/notification-settings/delivery.task.assigned.v1",
        json={"enabled": True, "staff_channels": ["in_app", "carrier_pigeon"]},
    )
    assert res.status_code == 422
    ok = await async_client.put(
        f"{BASE}/notification-settings/delivery.task.assigned.v1",
        json={"enabled": True, "staff_channels": ["in_app", "sms"], "fallback_channel": "email"},
    )
    assert ok.status_code == 200, ok.text


# ── templates ─────────────────────────────────────────────────────────────────────

T = f"{TEMPLATES}/revenue.proposal.sent.v1/email"


async def test_template_save_list_change_and_delete(async_client, audit_log):
    _act_as()
    saved = await async_client.put(T, json={"subject": "Proposal {{document_number}}", "body": "Hi {{customer_name}}: {{document_link}}"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["version_no"] == 1 and "document_link" in saved.json()["variables"]
    again = await async_client.put(T, json={"subject": "S", "body": "New {{title}}"})
    assert again.json()["version_no"] == 2
    listed = (await async_client.get(TEMPLATES, params={"event_type": "revenue.proposal.sent.v1"})).json()
    assert [(t["channel_type"], t["body"]) for t in listed] == [("email", "New {{title}}")]
    assert [e["action"] for _, e in audit_log] == ["create", "update"]
    assert (await async_client.delete(T)).status_code == 204
    assert (await async_client.get(TEMPLATES)).json() == []
    assert (await async_client.delete(T)).status_code == 404


async def test_template_refuses_unknown_variables_events_and_channels(async_client):
    _act_as()
    bad = await async_client.put(T, json={"body": "Hi {{password}} {{document_link}}"})
    assert bad.status_code == 422 and "password" in bad.text
    assert (await async_client.put(f"{TEMPLATES}/no.such.event/email", json={"body": "x"})).status_code == 404
    assert (await async_client.put(f"{TEMPLATES}/revenue.proposal.sent.v1/carrier_pigeon", json={"body": "x"})).status_code == 422
    assert (await async_client.put(T, json={"body": ""})).status_code == 422


async def test_templates_are_per_organization(async_client):
    _act_as()
    await async_client.put(T, json={"body": "mine"})
    _act_as(org=OTHER_ORG)
    assert (await async_client.get(TEMPLATES)).json() == []
    assert (await async_client.delete(T)).status_code == 404


# ── delivery log ──────────────────────────────────────────────────────────────────


async def _seed_log(db, org=TEST_ORG_ID):
    note = Notification(organization_id=org, event_type="revenue.proposal.sent.v1", title="Proposal sent", body="b")
    other = Notification(
        organization_id=org, event_type="delivery.task.assigned.v1", title="Task", action_url="/tasks/123"
    )
    db.add_all([note, other])
    await db.flush()
    db.add_all([
        Delivery(notification_id=note.id, recipient_type="customer", address="asha@example.com", channel_type="email",
                 status="failed", attempts=3, last_error="550 rejected asha@example.com"),
        Delivery(notification_id=note.id, recipient_type="customer", address="+919800000001", channel_type="whatsapp", status="sent"),
        Delivery(notification_id=other.id, recipient_type="user", user_id=TEST_USER_ID, address="staff@example.com",
                 channel_type="email", status="sent"),
    ])
    await db.commit()


async def test_delivery_log_masks_the_customers_contact_details(async_client, db_session):
    _act_as()
    await _seed_log(db_session)
    body = (await async_client.get(DELIVERIES)).json()
    assert len(body["data"]) == 3
    text = (await async_client.get(DELIVERIES)).text
    assert "asha@example.com" not in text and "+919800000001" not in text
    by_channel = {(d["channel_type"], d["recipient_type"]): d for d in body["data"]}
    assert by_channel[("email", "customer")]["address"] == "a***@e***.com"
    assert by_channel[("email", "customer")]["last_error"] == "550 rejected a***@e***.com"
    assert by_channel[("whatsapp", "customer")]["address"] == "+91********01"
    assert by_channel[("email", "user")]["address"] == "staff@example.com"  # staff are not customers


async def test_delivery_log_links_to_what_the_notice_is_about(async_client, db_session):
    _act_as()
    await _seed_log(db_session)
    rows = (await async_client.get(DELIVERIES)).json()["data"]
    links = {row["event_type"]: row["action_url"] for row in rows}
    assert links["delivery.task.assigned.v1"] == "/tasks/123"
    assert links["revenue.proposal.sent.v1"] is None  # a notice with no page has no link


async def test_delivery_log_counts_every_page(async_client, db_session):
    _act_as()
    await _seed_log(db_session)
    first = (await async_client.get(f"{DELIVERIES}?limit=2&offset=0")).json()
    assert first["total"] == 3 and len(first["data"]) == 2 and first["has_more"] is True
    only_email = (await async_client.get(f"{DELIVERIES}?channel_type=email")).json()
    assert only_email["total"] == 2


async def test_delivery_log_filters_and_pages(async_client, db_session):
    _act_as()
    await _seed_log(db_session)
    only_email = (await async_client.get(DELIVERIES, params={"channel_type": "email"})).json()["data"]
    assert len(only_email) == 2
    failed = (await async_client.get(DELIVERIES, params={"status": "failed"})).json()["data"]
    assert [d["channel_type"] for d in failed] == ["email"]
    task = (await async_client.get(DELIVERIES, params={"event_type": "delivery.task.assigned.v1"})).json()["data"]
    assert [d["event_type"] for d in task] == ["delivery.task.assigned.v1"]
    page = (await async_client.get(DELIVERIES, params={"limit": 2})).json()
    assert len(page["data"]) == 2 and page["has_more"] is True
    rest = (await async_client.get(DELIVERIES, params={"limit": 2, "offset": 2})).json()
    assert len(rest["data"]) == 1 and rest["has_more"] is False
    assert (await async_client.get(DELIVERIES, params={"limit": 500})).status_code == 422


async def test_delivery_log_is_per_organization(async_client, db_session):
    await _seed_log(db_session, org=OTHER_ORG)
    _act_as()
    assert (await async_client.get(DELIVERIES)).json()["data"] == []
    _act_as(org=OTHER_ORG)
    assert len((await async_client.get(DELIVERIES)).json()["data"]) == 3
