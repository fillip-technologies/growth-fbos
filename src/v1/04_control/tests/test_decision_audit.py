"""Every approval decision is recorded in the audit trail (gap plan F3), and recording never fails the decision."""
import json
import uuid

import httpx
import pytest

import permissions
from services.audit_client import audit_client
from tests.conftest import TEST_ORG_ID
from tests.test_internal_approvals import INTERNAL, decide_internal, raise_internal
from tests.test_permissions import BASE, client_as  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def recorded():
    """Starts the client against a fake insight; yields the events it was sent."""
    events: list[dict] = []
    answer = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/internal/audit-events"
        assert request.headers.get("X-FBOS-Internal-Token") == "tok"
        events.extend(json.loads(request.content)["events"])
        return httpx.Response(answer["status"], json={"stored": 1, "already_stored": 0})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://insight")
    audit_client.start(http, "tok", "control")
    yield events, answer
    audit_client.stop()


async def test_a_decision_through_the_service_is_recorded(async_client, recorded):
    events, _ = recorded
    requester, manager = uuid.uuid4(), uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", requester, {"manager_user_id": str(manager)})
    res = await decide_internal(async_client, request, manager, "reject", comment="Team is short that week", headers={"Idempotency-Key": "k1"})
    assert res.status_code == 200, res.text
    await audit_client.drain()

    [event] = events
    assert event["organization_id"] == str(TEST_ORG_ID)
    assert (event["category"], event["event_type"], event["action"], event["source_service"]) == (
        "approvals", "approval.decided", "reject", "control"
    )
    assert event["actor_id"] == str(manager)
    assert event["subject_type"] == "people.leave_request"
    assert event["subject_id"] == request["subject"]["id"]
    assert event["subject_label"] == "Leave: Priya S., 3 days"
    changes = {c["field"]: c["new"] for c in event["changes"]}
    assert changes == {"decision": "reject", "request_status": "rejected", "comment": "Team is short that week"}


async def test_a_decision_on_the_approvals_screen_is_recorded_with_the_name(async_client, client_as, recorded):
    events, _ = recorded
    body = {
        "organization_id": str(TEST_ORG_ID), "requester_user_id": str(uuid.uuid4()), "decided_in": "control",
        "subject": {"type": "management.kpi_target", "id": str(uuid.uuid4())}, "request_type": "kpi_target",
        "title": "Target", "context": {},
    }
    request = (await async_client.post(f"{INTERNAL}/requests", json=body)).json()
    approver = uuid.uuid4()
    res = await client_as(approver, permissions.APPROVAL_READ, "management.kpi_target.approve").post(
        f"{BASE}/approvals/requests/{request['id']}/decisions", json={"decision": "approve"}
    )
    assert res.status_code == 200, res.text
    await audit_client.drain()
    [event] = events
    assert (event["actor_id"], event["action"], event["subject_type"]) == (str(approver), "approve", "management.kpi_target")
    assert event["actor_name"]


async def test_a_retried_decision_keeps_its_event_id(async_client, recorded):
    events, _ = recorded
    manager = uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", uuid.uuid4(), {"manager_user_id": str(manager)})
    for _ in range(2):
        await decide_internal(async_client, request, manager, headers={"Idempotency-Key": "same"})
    await audit_client.drain()
    assert len(events) == 2 and events[0]["id"] == events[1]["id"]


async def test_insight_refusing_does_not_fail_the_decision(async_client, recorded):
    events, answer = recorded
    answer["status"] = 500
    manager = uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", uuid.uuid4(), {"manager_user_id": str(manager)})
    res = await decide_internal(async_client, request, manager)
    await audit_client.drain()
    assert res.status_code == 200 and res.json()["request_completed"] is True
    assert len(events) == 1


async def test_nothing_is_sent_until_started(async_client):
    manager = uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", uuid.uuid4(), {"manager_user_id": str(manager)})
    assert (await decide_internal(async_client, request, manager)).status_code == 200
    assert not audit_client._tasks
