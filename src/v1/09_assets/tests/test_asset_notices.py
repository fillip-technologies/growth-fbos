"""What assets tells people about custody and maintenance: event, roles and the values a template can use."""
import json
import uuid

import httpx
import pytest
import pytest_asyncio

from services.notification_client import notification_client
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_custody import BASE, if_match, ok

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def sent():
    got: list[dict] = []

    def capture(request: httpx.Request) -> httpx.Response:
        got.append(json.loads(request.content))
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    notification_client.start(httpx.AsyncClient(transport=httpx.MockTransport(capture), base_url="http://comm.test"), "")
    yield got
    await notification_client.drain()
    notification_client.stop()


async def _asset(client) -> dict:
    return await ok(
        await client.post(f"{BASE}/assets", json={"name": "ThinkPad", "type_code": "laptop", "owner_unit_id": str(uuid.uuid4())}), 201
    )


async def test_the_new_custodian_hears_when_an_asset_is_assigned_and_transferred(async_client, sent):
    asset = await _asset(async_client)
    first, second = uuid.uuid4(), uuid.uuid4()
    assigned = await ok(
        await async_client.post(
            f"{BASE}/assets/{asset['id']}/assignments", headers=if_match(asset),
            json={"assignee_type": "identity.user", "assignee_id": str(first)},
        ), 201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/assets/{asset['id']}/transfer", headers=if_match(assigned),
            json={"to_assignee_type": "identity.user", "to_assignee_id": str(second)},
        )
    )
    await notification_client.drain()
    assert [n["event_type"] for n in sent] == ["assets.asset.assigned.v1"] * 2
    assert [n["recipients_by_role"] for n in sent] == [{"affected_user": [str(first)]}, {"affected_user": [str(second)]}]
    assert sent[0]["recipient_user_ids"] == [] and sent[0]["actor_user_id"] == str(TEST_USER_ID)
    assert sent[0]["data"]["asset_name"] == "ThinkPad" and sent[0]["data"]["asset_code"] == asset["asset_tag"]


async def test_an_asset_given_to_a_department_tells_nobody(async_client, sent):
    asset = await _asset(async_client)
    await ok(
        await async_client.post(
            f"{BASE}/assets/{asset['id']}/assignments", headers=if_match(asset),
            json={"assignee_type": "identity.org_unit", "assignee_id": str(uuid.uuid4())},
        ), 201,
    )
    await notification_client.drain()
    assert sent == []


async def test_a_returned_asset_goes_to_the_admins_which_communication_names(async_client, sent):
    asset = await _asset(async_client)
    assigned = await ok(
        await async_client.post(
            f"{BASE}/assets/{asset['id']}/assignments", headers=if_match(asset),
            json={"assignee_type": "identity.user", "assignee_id": str(uuid.uuid4())},
        ), 201,
    )
    await notification_client.drain()
    sent.clear()
    await ok(await async_client.post(f"{BASE}/assets/{asset['id']}/return", headers=if_match(assigned), json={"condition_in": "Good"}))
    await notification_client.drain()
    [note] = sent
    assert note["event_type"] == "assets.asset.returned.v1"
    assert note["recipients_by_role"] == {"admins": []} and note["recipient_user_ids"] == []


async def test_finished_maintenance_tells_nobody(async_client, sent):
    asset = await _asset(async_client)
    done = await async_client.post(
        f"{BASE}/assets/{asset['id']}/maintenance",
        json={"maintenance_type": "repair", "scheduled_on": "2026-12-01", "completed_on": "2026-12-01"},
    )
    assert done.status_code == 201, done.text
    await notification_client.drain()
    assert sent == []


async def test_maintenance_on_an_asset_in_custody_is_refused_and_tells_nobody(async_client, sent):
    asset = await _asset(async_client)
    holder = uuid.uuid4()
    await ok(
        await async_client.post(
            f"{BASE}/assets/{asset['id']}/assignments", headers=if_match(asset),
            json={"assignee_type": "identity.user", "assignee_id": str(holder)},
        ), 201,
    )
    await notification_client.drain()
    sent.clear()
    # in custody the asset cannot go to maintenance (it must be returned first), so this is refused and tells nobody
    res = await async_client.post(f"{BASE}/assets/{asset['id']}/maintenance", json={"maintenance_type": "repair", "scheduled_on": "2026-12-30"})
    assert res.status_code == 409
    await notification_client.drain()
    assert sent == []


async def test_scheduled_maintenance_goes_to_the_admins_which_communication_names(async_client, sent):
    asset = await _asset(async_client)
    res = await async_client.post(
        f"{BASE}/assets/{asset['id']}/maintenance", json={"maintenance_type": "repair", "scheduled_on": "2026-12-30"}
    )
    assert res.status_code == 201, res.text
    await notification_client.drain()
    [note] = sent
    assert note["event_type"] == "assets.maintenance.scheduled.v1"
    assert note["recipients_by_role"] == {"affected_user": [], "admins": []} and note["data"]["due_date"] == "2026-12-30"
