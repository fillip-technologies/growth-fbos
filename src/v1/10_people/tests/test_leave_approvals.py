"""Leave approved through control (gap plan C4.3; decisions A5-A7, A11, A12; R5: name, paging, total)."""
import uuid

import pytest
from httpx import AsyncClient

from dependencies import get_actor
from main import app
from models.absence import LeaveRequest
from services.identity_client import Actor
from tests.conftest import AS_APPROVER, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

UNIT = uuid.uuid4()
MANAGER_USER = uuid.uuid4()
EMPLOYEE_USER = uuid.uuid4()


async def _setup(client: AsyncClient) -> tuple[str, str]:
    """An employee (with a login, a unit and a manager) with 10 days of leave. (worker id, plan id)"""
    manager = await client.post("/v1/workers", json={
        "first_name": "Maya", "last_name": "Manager", "work_email": f"maya.{uuid.uuid4().hex[:6]}@company.com",
        "designation": "Lead", "date_of_joining": "2020-01-01", "user_id": str(MANAGER_USER),
    })
    assert manager.status_code == 201, manager.text
    worker = await client.post("/v1/workers", json={
        "first_name": "Ravi", "last_name": "Kumar", "work_email": f"ravi.{uuid.uuid4().hex[:6]}@company.com",
        "designation": "Engineer", "date_of_joining": "2021-01-01", "user_id": str(EMPLOYEE_USER),
        "unit_id": str(UNIT), "manager_id": manager.json()["id"],
    })
    assert worker.status_code == 201, worker.text
    plan = await client.post("/api/people/v1/leave-plans", json={"code": f"PL{uuid.uuid4().hex[:4]}", "name": "Paid", "annual_quota": 10})
    assert plan.status_code == 201, plan.text
    credit = await client.post("/api/people/v1/leaves/adjust-balance", json={
        "worker_id": worker.json()["id"], "leave_plan_id": plan.json()["id"], "transaction_type": "opening_balance",
        "units_days": 10, "effective_date": "2026-01-01", "description": "Opening",
    })
    assert credit.status_code == 201, credit.text
    return worker.json()["id"], plan.json()["id"]


async def _ask(client: AsyncClient, worker_id: str, plan_id: str, start: str = "2026-05-04", days: float = 2):
    end = f"{start[:8]}{int(start[8:]) + int(days) - 1:02d}"
    return await client.post("/api/people/v1/leaves/requests", json={
        "worker_id": worker_id, "leave_plan_id": plan_id, "start_date": start, "end_date": end,
        "days_count": days, "reason": "Family",
    })


def _act_as(user_id: uuid.UUID, permissions: set[str]) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Someone",
        permissions=frozenset(permissions),
    )


async def _balance(client: AsyncClient, worker_id: str) -> float:
    return float((await client.get(f"/api/people/v1/leaves/balances/{worker_id}")).json()[0]["current_balance"])


async def test_asking_for_leave_raises_a_control_request(async_client: AsyncClient, control):
    worker_id, plan_id = await _setup(async_client)
    asked = await _ask(async_client, worker_id, plan_id)
    assert asked.status_code == 201, asked.text
    [raised] = control.raised
    assert asked.json()["approval_request_id"] == str(raised["id"])
    assert (raised["subject_type"], raised["request_type"]) == ("people.leave_request", "leave")
    assert raised["title"].startswith("Leave: Ravi Kumar, 2 days")
    context = raised["context"]
    assert (context["manager_user_id"], context["unit_id"]) == (str(MANAGER_USER), str(UNIT))
    assert context["no_approve_user_ids"] == sorted([str(TEST_USER_ID), str(EMPLOYEE_USER)])


async def test_control_down_saves_nothing(async_client: AsyncClient, control):
    worker_id, plan_id = await _setup(async_client)
    control.down = True
    asked = await _ask(async_client, worker_id, plan_id)
    assert asked.status_code == 503
    assert asked.json()["code"] == "APPROVALS_UNAVAILABLE"
    control.down = False
    assert (await async_client.get("/api/people/v1/leaves/requests")).json() == []


async def test_the_manager_approves_without_the_leave_approver_permission(async_client: AsyncClient, control):
    worker_id, plan_id = await _setup(async_client)
    leave_id = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    control.approvers.add(MANAGER_USER)  # control resolved the manager as this request's approver
    _act_as(MANAGER_USER, {"people.leave.apply"})
    approved = await async_client.patch(f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=true")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert control.decisions[-1]["decision"] == "approve"


async def test_someone_who_is_not_an_approver_is_refused(async_client: AsyncClient, control):
    worker_id, plan_id = await _setup(async_client)
    leave_id = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    _act_as(uuid.uuid4(), {"people.leave.apply"})
    refused = await async_client.patch(f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=true")
    assert refused.status_code == 403
    assert refused.json()["code"] == "NOT_ALLOWED_TO_DECIDE"


async def test_the_balance_moves_only_when_control_finishes(async_client: AsyncClient, control):
    worker_id, plan_id = await _setup(async_client)
    leave_id = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    control.steps_left = 1
    first = await async_client.patch(f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=true", headers=AS_APPROVER)
    assert first.json()["status"] == "pending"
    assert await _balance(async_client, worker_id) == 10
    second = await async_client.patch(
        f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=true", headers={"X-Test-User-Id": str(uuid.uuid4())}
    )
    assert second.json()["status"] == "approved"
    assert await _balance(async_client, worker_id) == 8


async def test_rejecting_debits_nothing(async_client: AsyncClient, control):
    worker_id, plan_id = await _setup(async_client)
    leave_id = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    rejected = await async_client.patch(f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=false", headers=AS_APPROVER)
    assert rejected.json()["status"] == "rejected"
    assert control.decisions[-1]["decision"] == "reject"
    assert await _balance(async_client, worker_id) == 10


async def test_a_request_from_before_control_gets_its_request_on_first_decision(async_client: AsyncClient, control, db_session):
    worker_id, plan_id = await _setup(async_client)
    leave_id = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    leave = await db_session.get(LeaveRequest, uuid.UUID(leave_id))
    leave.approval_request_id = None
    await db_session.commit()
    approved = await async_client.patch(f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=true", headers=AS_APPROVER)
    assert approved.status_code == 200, approved.text
    assert approved.json()["approval_request_id"] == str(control.raised[-1]["id"])
    assert len(control.raised) == 2


async def test_the_list_names_the_employee_and_counts_every_page(async_client: AsyncClient):
    worker_id, plan_id = await _setup(async_client)
    for start in ("2026-05-04", "2026-05-11", "2026-05-18"):
        assert (await _ask(async_client, worker_id, plan_id, start=start, days=1)).status_code == 201
    page = await async_client.get("/api/people/v1/leaves/requests", params={"status": "pending", "limit": 2})
    assert page.headers["X-Total-Count"] == "3"
    assert [row["worker_name"] for row in page.json()] == ["Ravi Kumar", "Ravi Kumar"]
    rest = await async_client.get("/api/people/v1/leaves/requests", params={"status": "pending", "limit": 2, "offset": 2})
    assert len(rest.json()) == 1
    assert {r["id"] for r in page.json()}.isdisjoint({r["id"] for r in rest.json()})


# ── the notices (communication decides who actually hears) ──────────────────────

@pytest.fixture
def notices(monkeypatch):
    from services import notification_client

    sent: list[dict] = []

    def capture(organization_id, recipient_ids, **kw):
        sent.append({"organization_id": organization_id, "recipient_ids": list(recipient_ids), **kw})

    monkeypatch.setattr(notification_client.notification_client, "notify", capture)
    return sent


async def test_the_person_asking_hears_the_outcome_and_the_approver_is_not_told_by_people(async_client: AsyncClient, control, notices):
    worker_id, plan_id = await _setup(async_client)
    leave_id = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    assert notices == []  # control's approval.waiting tells the approver; people sends no "leave requested"

    control.approvers.add(MANAGER_USER)
    _act_as(MANAGER_USER, {"people.leave.apply"})
    res = await async_client.patch(f"/api/people/v1/leaves/requests/{leave_id}/approve?approved=true")
    assert res.status_code == 200, res.text
    [note] = notices
    assert note["event_type"] == "people.leave.approved.v1"
    assert note["roles"] == {"requester": [EMPLOYEE_USER]} and note["recipient_ids"] == []
    assert note["skip_user_id"] == MANAGER_USER
    assert note["data"]["worker_name"] == "Ravi Kumar" and note["data"]["leave_type"] == "Paid"
    assert (note["data"]["from_date"], note["data"]["to_date"]) == ("2026-05-04", "2026-05-05")


async def test_a_rejection_is_told_as_rejected_and_a_step_still_waiting_tells_nobody(async_client: AsyncClient, control, notices):
    worker_id, plan_id = await _setup(async_client)
    first = (await _ask(async_client, worker_id, plan_id)).json()["id"]
    control.steps_left = 1
    await async_client.patch(f"/api/people/v1/leaves/requests/{first}/approve?approved=true", headers=AS_APPROVER)
    assert notices == []  # still pending: another step waits
    control.steps_left = 0
    second = (await _ask(async_client, worker_id, plan_id, start="2026-06-08")).json()["id"]
    await async_client.patch(f"/api/people/v1/leaves/requests/{second}/approve?approved=false", headers=AS_APPROVER)
    [note] = notices
    assert note["event_type"] == "people.leave.rejected.v1" and note["roles"] == {"requester": [EMPLOYEE_USER]}
