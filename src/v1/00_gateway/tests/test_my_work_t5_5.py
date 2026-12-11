"""Tests for T5-5: Unified /my-work Gateway endpoint (tasks + live approvals + live reviews)."""

import uuid

import httpx
import pytest

from dependencies import get_http_client
from main import app
from services.my_work import classify_task_source
from tests.test_ceo_route import BASE, HOME_ORG, TOKEN, actor_body

pytestmark = pytest.mark.asyncio

REQUESTER = str(uuid.uuid4())


class MyWorkDownstream:
    def __init__(
        self, *, approval_decided: bool = False, approvals_403: bool = False, accept_task: bool = False,
        reviewer_task: bool = False,
    ) -> None:
        self.approval_decided = approval_decided
        self.approvals_403 = approvals_403
        self.accept_task = accept_task
        self.reviewer_task = reviewer_task
        self.reviewer_task_id = str(uuid.uuid4())
        self.calls: list[httpx.Request] = []
        self.approval_id = str(uuid.uuid4())
        self.quote_id = str(uuid.uuid4())
        self.opening_id = str(uuid.uuid4())
        self.project_id = str(uuid.uuid4())
        self.review_task_id = str(uuid.uuid4())
        self.accept_task_id = str(uuid.uuid4())
        self.worker_id = str(uuid.uuid4())

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/internal/authz/actor"):
            return httpx.Response(200, json=actor_body(codes=()))
        if path.endswith("/approvals/inbox"):
            if self.approvals_403:
                return httpx.Response(403, json={"code": "PERMISSION_DENIED"})
            data = [] if self.approval_decided else [
                {
                    "id": self.approval_id,
                    "kind": "finance.expense",
                    "subject_id": str(uuid.uuid4()),
                    "title": "Approve client dinner expense",
                    "requested_by": {"id": REQUESTER, "name": "Asha"},
                    "requested_at": "2026-12-09T10:00:00Z",
                    "amount": 5200.0,
                    "currency": "INR",
                    "version": "1",
                    "step": "Finance",
                    "link": "/approvals",
                }
            ]
            return httpx.Response(200, json={"total": len(data), "limit": 100, "offset": 0, "data": data})
        if path.endswith("/api/delivery/v1/tasks"):
            if request.url.params.get("reviewer") == "me":
                return httpx.Response(200, json={"data": [
                    {
                        "id": self.review_task_id,
                        "code": "TSK-REV",
                        "title": "Check landing copy",
                        "assignee": {"id": REQUESTER, "name": "Asha"},
                        "created_at": "2026-12-08T08:00:00Z",
                        "updated_at": "2026-12-09T12:00:00Z",
                        "version": 2,
                    }
                ], "page": {"has_more": False}})
            if self.reviewer_task:
                # The reviewer's own review task (Delivery's delivery.task.review), about the task waiting for them.
                return httpx.Response(200, json={"data": [
                    {
                        "id": self.reviewer_task_id,
                        "code": "TSK-RT",
                        "title": "Review: Check landing copy",
                        "status": "assigned",
                        "priority": "p3",
                        "subject": {"type": "delivery.task", "id": self.review_task_id},
                        "link_key": f"delivery.task.review:{self.review_task_id}:1",
                        "attributes": {"automatic_event": "delivery.task.review", "review_of": self.review_task_id},
                        "due_at": "2026-12-12T08:00:00Z",
                        "created_at": "2026-12-11T08:00:00Z",
                        "version": 1,
                    }
                ], "page": {"has_more": False}})
            if self.accept_task:
                return httpx.Response(200, json={"data": [
                    {
                        "id": self.accept_task_id,
                        "code": "TSK-JD",
                        "title": "Read and accept your job description: Sales Executive",
                        "status": "assigned",
                        "priority": "p3",
                        "subject": {"type": "people.worker", "id": self.worker_id},
                        "link_key": f"people.job_description:{self.worker_id}:{uuid.uuid4()}",
                        "attributes": {"automatic_event": "people.job_description.accept"},
                        "due_at": None,
                        "created_at": "2026-12-10T08:00:00Z",
                        "version": 1,
                    }
                ], "page": {"has_more": False}})
            return httpx.Response(200, json={"data": [
                {
                    "id": str(uuid.uuid4()),
                    "code": "TSK-1",
                    "title": "Follow up quotation Q-20",
                    "status": "assigned",
                    "priority": "p2",
                    "subject": {"type": "revenue.quotation", "id": self.quote_id},
                    "link_key": f"revenue.quotation:{self.quote_id}:follow_up",
                    "due_at": "2026-12-11T17:00:00Z",
                    "created_at": "2026-12-08T08:00:00Z",
                    "version": 1,
                },
                {
                    "id": str(uuid.uuid4()),
                    "code": "TSK-2",
                    "title": "Fill Backend Opening",
                    "status": "open",
                    "priority": "p3",
                    "subject": {"type": "people.requisition", "id": self.opening_id},
                    "due_at": "2026-12-10T12:00:00Z",
                    "created_at": "2026-12-07T08:00:00Z",
                    "version": 1,
                },
                {
                    "id": str(uuid.uuid4()),
                    "code": "TSK-3",
                    "title": "Deploy staging build",
                    "status": "in_progress",
                    "priority": "p3",
                    "subject": {"type": "work.work_unit", "id": self.project_id},
                    "due_at": None,
                    "created_at": "2026-12-06T08:00:00Z",
                    "version": 3,
                },
            ], "page": {"has_more": False}})
        if path.endswith("/api/people/v1/role-changes"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)


@pytest.fixture
def work_downstream():
    def use(**kwargs) -> MyWorkDownstream:
        fake = MyWorkDownstream(**kwargs)
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        app.dependency_overrides[get_http_client] = lambda: client
        return fake

    yield use
    app.dependency_overrides.clear()


async def test_my_work_merges_tasks_approvals_reviews_and_reads_decisions_live(work_downstream):
    fake = work_downstream()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get(f"{BASE}/my-work", headers=TOKEN)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["total"] == 5
        assert body["counts"] == {"all": 5, "sales": 1, "hiring": 1, "projects": 1, "decisions": 2}
        assert body["sources"] == {"tasks": "ok", "approvals": "ok", "task_reviews": "ok", "role_changes": "ok"}

        # Earliest due items come first (decision Dec 9, review Dec 9 12:00, hiring Dec 10, sales Dec 11, undated project last)
        sources_order = [r["source"] for r in body["data"]]
        assert sources_order == ["decisions", "decisions", "hiring", "sales", "projects"]

        sales_row = next(r for r in body["data"] if r["source"] == "sales")
        assert sales_row["record_link"] == f"/quotations/{fake.quote_id}"
        assert sales_row["record_label"] == "Quotation"
        assert sales_row["can_decide"] is False

        decision_approval = next(r for r in body["data"] if r["kind"] == "finance.expense")
        assert decision_approval["can_decide"] is True

        # Source filtering works
        sales_only = await client.get(f"{BASE}/my-work", headers=TOKEN, params={"source": "sales"})
        assert sales_only.status_code == 200
        assert sales_only.json()["total"] == 1
        assert sales_only.json()["data"][0]["title"] == "Follow up quotation Q-20"
        assert sales_only.json()["counts"]["all"] == 5

        # Decisions are read live (not copied): once decided in Control, immediately vanishes
        fake.approval_decided = True
        live_after = await client.get(f"{BASE}/my-work", headers=TOKEN, params={"source": "decisions"})
        assert live_after.status_code == 200
        assert live_after.json()["total"] == 1
        assert live_after.json()["data"][0]["kind"] == "delivery.task"

        # Forwarded caller headers intact
        tasks_call = next(c for c in fake.calls if "/api/delivery/v1/tasks" in str(c.url))
        assert tasks_call.headers["Authorization"] == "Bearer t"
        assert tasks_call.headers["X-Organization-Id"] == str(HOME_ORG)


async def test_my_work_degrades_gracefully_when_control_forbids(work_downstream):
    work_downstream(approvals_403=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get(f"{BASE}/my-work", headers=TOKEN)
        assert res.status_code == 200
        body = res.json()
        assert body["sources"]["approvals"] == "no_access"
        assert body["counts"]["sales"] == 1
        assert body["counts"]["decisions"] == 1  # task review still present


async def test_classify_task_source_links_job_description_accept_task_to_my_job(work_downstream):
    task_id = str(uuid.uuid4())
    worker_id = str(uuid.uuid4())
    base_task = {
        "id": task_id,
        "subject": {"type": "people.worker", "id": worker_id},
        "link_key": f"people.job_description:{worker_id}:{uuid.uuid4()}",
    }
    assert classify_task_source({**base_task, "attributes": {"automatic_event": "people.job_description.accept"}}) == (
        "hiring",
        f"/tasks/{task_id}",
        "/people/my-job",
        "My job",
    )
    assert classify_task_source({**base_task, "attributes": {"automatic_event": "people.onboarding.joining"}}) == (
        "hiring",
        f"/tasks/{task_id}",
        f"/employees/{worker_id}",
        "Employee",
    )

    fake = work_downstream(accept_task=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get(f"{BASE}/my-work", headers=TOKEN, params={"source": "hiring"})
        assert res.status_code == 200, res.text
        [row] = res.json()["data"]
        assert row["id"] == fake.accept_task_id
        assert row["link"] == f"/tasks/{fake.accept_task_id}"
        assert row["record_link"] == "/people/my-job"
        assert row["record_label"] == "My job"


async def test_a_review_task_links_to_the_task_it_checks_and_is_listed_once(work_downstream):
    fake = work_downstream(reviewer_task=True, approval_decided=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get(f"{BASE}/my-work", headers=TOKEN)
    assert res.status_code == 200, res.text
    body = res.json()
    [row] = body["data"]
    assert row["id"] == fake.reviewer_task_id and row["source"] == "projects"
    assert row["link"] == f"/tasks/{fake.reviewer_task_id}"
    assert (row["record_link"], row["record_label"]) == (f"/tasks/{fake.review_task_id}", "Task to review")
    # The same review from the reviewer=me list is not listed again as a decision.
    assert body["counts"]["decisions"] == 0 and body["counts"]["all"] == 1
