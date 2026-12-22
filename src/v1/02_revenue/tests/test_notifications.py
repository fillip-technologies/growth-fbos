import json
import uuid
from typing import AsyncGenerator

import httpx
import pytest
import pytest_asyncio

from services.identity_client import Actor
from services.notification_client import NOTIFICATIONS_PATH, notification_client
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"
CONSENT = {"given": True, "text": "I agree to be contacted about my enquiry.", "channel": "web"}
ADDRESS = {
    "line1": "Nariman Point",
    "city": "Mumbai",
    "state": "Maharashtra",
    "state_code": "27",
    "postal_code": "400021",
    "country": "IN",
}


@pytest_asyncio.fixture
async def sent() -> AsyncGenerator[list[dict], None]:
    """Notifications revenue sends, captured by a stand-in communication service."""
    captured: list[dict] = []

    def communication(request: httpx.Request) -> httpx.Response:
        assert request.url.path == NOTIFICATIONS_PATH
        assert request.headers["x-fbos-internal-token"] == "internal-secret"
        captured.append(json.loads(request.content))
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "recipients": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(communication), base_url="http://communication") as http:
        notification_client.start(http, "internal-secret")
        yield captured
        await notification_client.drain()
        notification_client.stop()


async def _create_lead(client: httpx.AsyncClient, owner: uuid.UUID) -> dict:
    res = await client.post(
        f"{BASE}/leads",
        json={"vertical_id": str(uuid.uuid4()), "contact_name": "Deepak Sharma", "consent": CONSENT, "owner_user_id": str(owner)},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def test_assigning_a_lead_tells_the_new_owner(async_client, sent):
    owner = uuid.uuid4()
    lead = await _create_lead(async_client, owner)
    await notification_client.drain()

    [notification] = sent
    assert notification["organization_id"] == str(TEST_ORG_ID)
    assert notification["recipient_user_ids"] == []
    assert notification["recipients_by_role"] == {"owner": [str(owner)]}
    assert notification["event_type"] == "revenue.lead.assigned.v1"
    assert notification["data"]["lead_code"] == lead["code"] and notification["data"]["lead_link"] == f"/leads/{lead['id']}"
    assert notification["data"]["actor_name"]
    assert notification["action_url"] == f"/leads/{lead['id']}"
    assert notification["subject"] == {"type": "lead", "id": lead["id"]}


async def test_nobody_is_told_about_their_own_action(async_client, sent):
    # Adding a lead you handle yourself, and passing one to yourself, tell nobody.
    lead = await _create_lead(async_client, TEST_USER_ID)
    released = await async_client.post(
        f"{BASE}/leads/{lead['id']}/transfer", json={"reason": "Back to the pool"}, headers={"If-Match": f'"{lead["version"]}"'}
    )
    assert released.status_code == 200, released.text
    res = await async_client.post(
        f"{BASE}/leads/{lead['id']}/transfer",
        json={"to_user_id": str(TEST_USER_ID), "reason": "Taking it back"},
        headers={"If-Match": released.headers["ETag"]},
    )
    assert res.status_code == 200, res.text
    await notification_client.drain()
    assert sent == []


async def test_passing_a_lead_on_tells_the_new_owner(async_client, sent):
    lead = await _create_lead(async_client, TEST_USER_ID)
    colleague = uuid.uuid4()
    res = await async_client.post(
        f"{BASE}/leads/{lead['id']}/transfer",
        json={"to_user_id": str(colleague), "reason": "On leave next week"},
        headers={"If-Match": f'"{lead["version"]}"'},
    )
    assert res.status_code == 200, res.text
    await notification_client.drain()

    [notification] = sent
    assert notification["recipients_by_role"] == {"owner": [str(colleague)]}
    assert notification["event_type"] == "revenue.lead.assigned.v1"


async def test_reassigning_a_customer_tells_the_new_owner(async_client, sent):
    res = await async_client.post(
        f"{BASE}/clients",
        json={"name": "Asha Traders", "legal_name": "Asha Traders", "billing_address": ADDRESS, "owner_user_id": str(TEST_USER_ID)},
    )
    assert res.status_code == 201, res.text
    customer = res.json()

    new_owner = uuid.uuid4()
    res = await async_client.patch(
        f"{BASE}/clients/{customer['id']}",
        json={"owner_user_id": str(new_owner)},
        headers={"If-Match": f'"{customer["version"]}"'},
    )
    assert res.status_code == 200, res.text
    await notification_client.drain()

    [notification] = sent
    assert notification["recipients_by_role"] == {"owner": [str(new_owner)]}
    assert notification["event_type"] == "revenue.client.assigned.v1"
    assert notification["data"]["customer_name"] == "Asha Traders"
    assert notification["action_url"] == f"/customers/{customer['id']}"


async def test_communication_down_does_not_fail_the_request(async_client):
    def communication(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(communication), base_url="http://communication") as http:
        notification_client.start(http, "")
        try:
            await _create_lead(async_client, uuid.uuid4())
            await notification_client.drain()
        finally:
            notification_client.stop()


async def test_an_old_style_caller_still_names_its_people_and_roles_are_optional(sent):
    # `recipients_by_role` and `data` are optional: a caller that names people only keeps working.
    owner = uuid.uuid4()
    notification_client.send(
        TEST_ORG_ID, [owner], event_type="revenue.lead.assigned.v1", title="t", body="", action_url="/leads",
        subject_type="lead", subject_id=uuid.uuid4(),
    )
    await notification_client.drain()
    [notification] = sent
    assert (notification["recipient_user_ids"], notification["recipients_by_role"], notification["data"]) == ([str(owner)], {}, {})


async def test_roles_are_sent_without_the_person_who_acted_and_empty_roles_are_dropped(sent):
    actor = Actor(user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Asha")
    colleague = uuid.uuid4()
    notification_client.notify(
        actor, [], roles={"owner": [actor.user_id, colleague], "watchers": [actor.user_id]},
        event_type="revenue.quotation.approved.v1", title="t", body="", action_url="/quotations/1",
        subject_type="quotation", subject_id=uuid.uuid4(), data={"document_number": "Q-1", "skipped": {"nested": 1}},
    )
    notification_client.notify(  # nobody left to tell: nothing is sent
        actor, [], roles={"owner": [actor.user_id]}, event_type="revenue.quotation.approved.v1", title="t", body="",
        action_url="/quotations/1", subject_type="quotation", subject_id=uuid.uuid4(),
    )
    await notification_client.drain()
    [notification] = sent
    assert notification["recipients_by_role"] == {"owner": [str(colleague)]}
    assert notification["data"] == {"actor_name": "Asha", "document_number": "Q-1"}  # scalars only
