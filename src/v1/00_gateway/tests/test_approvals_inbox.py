"""GET /approvals/inbox: approvals, task reviews and role changes waiting on me, merged (C4.1, R4)."""
import uuid

import httpx
import pytest

from dependencies import get_http_client
from main import app
from tests.test_ceo_route import BASE, HOME_ORG, TOKEN, actor_body

pytestmark = pytest.mark.asyncio

REQUESTER = str(uuid.uuid4())


class Services:
    def __init__(self, role_changes_status: int = 200, delivery_down: bool = False) -> None:
        self.role_changes_status = role_changes_status
        self.delivery_down = delivery_down
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/internal/authz/actor"):
            return httpx.Response(200, json=actor_body(codes=()))
        if path.endswith("/approvals/inbox"):
            return httpx.Response(200, json={"total": 2, "limit": 100, "offset": 0, "data": [
                {"id": str(uuid.uuid4()), "kind": "finance.expense", "subject_id": str(uuid.uuid4()), "title": "Expense: Hotel",
                 "requested_by": {"id": REQUESTER, "name": "Asha"}, "requested_at": "2026-12-01T10:00:00+00:00",
                 "amount": 30000.0, "currency": "INR", "version": "1", "step": "Finance", "decided_in": "service",
                 "link": "/expenses/x"},
                {"id": str(uuid.uuid4()), "kind": "people.leave_request", "subject_id": str(uuid.uuid4()),
                 "title": "Leave: Ravi, 2 days", "requested_by": {"id": REQUESTER, "name": "Asha"},
                 "requested_at": "2026-12-05T10:00:00", "version": "1", "step": "Manager", "decided_in": "service",
                 "link": "/people/leaves"},
            ]})
        if path.endswith("/api/delivery/v1/tasks"):
            if self.delivery_down:
                raise httpx.ConnectError("down")
            return httpx.Response(200, json={"data": [
                {"id": str(uuid.uuid4()), "code": "T-1", "title": "Landing page", "assignee": {"id": REQUESTER, "name": "Asha"},
                 "created_at": "2026-11-01T09:00:00Z", "updated_at": "2026-12-03T09:00:00Z", "version": 4},
            ], "page": {"has_more": False, "next_cursor": None, "limit": 100}})
        if path.endswith("/api/people/v1/role-changes"):
            if self.role_changes_status != 200:
                return httpx.Response(self.role_changes_status, json={"code": "PERMISSION_DENIED"})
            return httpx.Response(200, json={"data": [
                {"id": str(uuid.uuid4()), "worker_id": str(uuid.uuid4()), "worker_name": "Meera", "change_type": "promotion",
                 "requested_by": REQUESTER, "created_at": "2026-11-20T08:00:00Z", "awaiting_step": "Approval"},
            ]})
        return httpx.Response(404)


@pytest.fixture
def services():
    def use(**kwargs) -> Services:
        fake = Services(**kwargs)
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        app.dependency_overrides[get_http_client] = lambda: client
        return fake

    yield use
    app.dependency_overrides.clear()


async def _inbox(params=None) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"{BASE}/approvals/inbox", headers=TOKEN, params=params)


async def test_everything_waiting_on_me_oldest_first(services):
    fake = services()
    res = await _inbox()
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 4
    assert [row["source"] for row in body["data"]] == ["role_change", "approval", "task_review", "approval"]
    assert body["sources"] == {"approvals": "ok", "task_reviews": "ok", "role_changes": "ok"}
    review = body["data"][2]
    assert (review["link"], review["version"], review["requested_by"]["name"]) == (f"/tasks/{review['id']}", "4", "Asha")
    # Each service is asked with the caller's own token and company.
    tasks_call = next(c for c in fake.calls if c.url.path.endswith("/tasks"))
    assert tasks_call.headers["Authorization"] == "Bearer t"
    assert tasks_call.headers["X-Organization-Id"] == str(HOME_ORG)
    assert tasks_call.url.params.get_list("status") == ["submitted", "in_review"]
    assert tasks_call.url.params["reviewer"] == "me"


async def test_a_source_that_refuses_or_is_down_is_left_out(services):
    services(role_changes_status=403, delivery_down=True)
    body = (await _inbox()).json()
    assert body["total"] == 2
    assert body["sources"] == {"approvals": "ok", "task_reviews": "unavailable", "role_changes": "no_access"}


async def test_kind_and_paging(services):
    services()
    body = (await _inbox({"kind": "finance.expense"})).json()
    assert (body["total"], [r["kind"] for r in body["data"]]) == (1, ["finance.expense"])
    page = (await _inbox({"limit": 2, "offset": 2})).json()
    assert (page["total"], len(page["data"])) == (4, 2)
