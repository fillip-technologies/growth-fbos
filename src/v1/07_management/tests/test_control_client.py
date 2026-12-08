"""Raising approvals in control: through its internal route, for the signed-in user (gap plan C4.0, E2)."""
import json
import uuid

import httpx
import pytest

from services.control_client import ControlClient
from services.identity_client import Actor

pytestmark = pytest.mark.asyncio


async def test_a_request_is_raised_through_the_internal_route_for_the_user():
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "status": "in_progress"})

    actor = Actor(user_id=uuid.uuid4(), organization_id=uuid.uuid4(), user_type="employee", name="Asha", authorization="Bearer t")
    unit = str(uuid.uuid4())
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://control") as http:
        state = await ControlClient(http, "secret").raise_request(
            actor, subject_type="management.budget", subject_id=uuid.uuid4(), subject_version="1",
            request_type="budget", title="Budget B-1", context={"unit_id": unit},
        )

    assert state.status == "in_progress"
    request = seen[0]
    assert request.url.path == "/api/control/v1/internal/approvals/requests"
    assert request.headers["X-FBOS-Internal-Token"] == "secret"
    assert "Authorization" not in request.headers
    body = json.loads(request.content)
    assert body["requester_user_id"] == str(actor.user_id)
    assert body["organization_id"] == str(actor.organization_id)
    assert body["decided_in"] == "control"
    assert body["context"] == {"unit_id": unit, "no_approve_user_ids": [str(actor.user_id)]}
