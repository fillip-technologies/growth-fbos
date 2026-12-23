"""The organization's notification defaults: phone country code on the Channels page, and the server's sending state."""
import uuid

import pytest

from channels.base import ChannelConfig
from channels.messaging import WhatsAppSender
from config import settings
from dependencies import get_actor
from main import app
from services.audit_client import audit_client
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

URL = "/api/communication/v1/notification-defaults"
OTHER_ORG = uuid.UUID("0191f3a2-0011-7011-8077-0000001b9999")


def _act_as(user_type="client_admin", org=TEST_ORG_ID, perms=frozenset()):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=TEST_USER_ID, organization_id=org, user_type=user_type, name="Admin", permissions=perms
    )


@pytest.fixture
def audit_log(monkeypatch):
    calls = []
    monkeypatch.setattr(audit_client, "record", lambda org, **event: calls.append((org, event)))
    return calls


async def test_defaults_start_at_91_and_say_whether_this_server_sends(async_client, monkeypatch):
    _act_as()
    monkeypatch.setattr(settings, "channel_worker_interval_seconds", 0)
    body = (await async_client.get(URL)).json()
    assert body["phone_country_code"] == "91" and body["sending_enabled"] is False
    monkeypatch.setattr(settings, "channel_worker_interval_seconds", 15)
    assert (await async_client.get(URL)).json()["sending_enabled"] is True


async def test_saving_the_country_code_is_kept_per_organization_and_audited(async_client, audit_log):
    _act_as()
    res = await async_client.put(URL, json={"phone_country_code": "+971"})
    assert res.status_code == 200, res.text
    assert res.json()["phone_country_code"] == "971"
    assert (await async_client.get(URL)).json()["phone_country_code"] == "971"
    assert [e["changes"] for _, e in audit_log] == [[("phone_country_code", "91", "971")]]
    await async_client.put(URL, json={"phone_country_code": "971"})
    assert len(audit_log) == 1  # no change, no entry
    _act_as(org=OTHER_ORG)
    assert (await async_client.get(URL)).json()["phone_country_code"] == "91"


@pytest.mark.parametrize("code", ["abc", "0", "1234", "", "+"])
async def test_a_bad_country_code_is_refused(async_client, code):
    _act_as()
    assert (await async_client.put(URL, json={"phone_country_code": code})).status_code == 422


async def test_only_notification_managers_may_read_or_change_them(async_client):
    _act_as(user_type="employee")
    assert (await async_client.get(URL)).status_code == 403
    assert (await async_client.put(URL, json={"phone_country_code": "1"})).status_code == 403
    _act_as(user_type="employee", perms=frozenset({"communication.notification.manage"}))
    assert (await async_client.get(URL)).status_code == 200


async def test_a_phone_channel_reads_local_numbers_in_the_organizations_country():
    assert WhatsAppSender(ChannelConfig(phone_country_code="971")).normalize_address("0501234567") == "+971501234567"
    assert WhatsAppSender(ChannelConfig()).normalize_address("9876543210") == "+919876543210"
