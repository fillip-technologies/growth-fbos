"""
Approvals raised and decided by the owning service (gap plan C4.0, E2, E3, E5): the internal routes,
the default policies made on first use, and the public decision route refusing service requests.
"""
import uuid

import pytest

from config import settings
import permissions
from tests.conftest import FakeIdentity, TEST_ORG_ID
from tests.test_permissions import BASE, ClientAs, client_as  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

INTERNAL = f"{BASE}/internal/approvals"


async def raise_internal(client, subject_type: str, request_type: str, requester: uuid.UUID, context: dict, version: str = "1") -> dict:
    body = {
        "organization_id": str(TEST_ORG_ID), "requester_user_id": str(requester),
        "subject": {"type": subject_type, "id": str(uuid.uuid4())}, "subject_version": version,
        "request_type": request_type, "title": "Leave: Priya S., 3 days", "context": context,
    }
    res = await client.post(f"{INTERNAL}/requests", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def decide_internal(client, request: dict, actor: uuid.UUID, decision: str = "approve", *held: str, **extra):
    headers = extra.pop("headers", None)
    body = {
        "organization_id": str(TEST_ORG_ID), "actor_user_id": str(actor), "actor_permissions": list(held),
        "decision": decision, **extra,
    }
    return await client.post(f"{INTERNAL}/requests/{request['id']}/decisions", json=body, headers=headers)


def approvers(request: dict, seq: int = 1) -> list[str]:
    step = next(s for s in request["steps"] if s["seq"] == seq)
    return [a["user"]["id"] for a in step["assignees"]]


def active_pool_step(request: dict) -> str:
    return next(s["name"] for s in request["steps"] if s["status"] == "active")


async def test_leave_goes_to_the_manager_and_is_decided_through_the_service(async_client, client_as):
    requester, manager = uuid.uuid4(), uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", requester, {"manager_user_id": str(manager)})
    assert request["policy"]["code"] == "default.people.leave_request.leave"
    assert approvers(request) == [str(manager)]

    public = await client_as(manager, permissions.APPROVAL_READ).post(
        f"{BASE}/approvals/requests/{request['id']}/decisions", json={"decision": "approve"}
    )
    assert (public.status_code, public.json()["detail"]["code"]) == (409, "DECIDE_FROM_ITS_OWN_SCREEN")

    done = await decide_internal(async_client, request, manager, headers={"Idempotency-Key": "leave-1"})
    assert done.status_code == 200, done.text
    assert done.json()["request_completed"] is True
    again = await decide_internal(async_client, request, manager, headers={"Idempotency-Key": "leave-1"})
    assert again.status_code == 200 and again.json()["request"]["status"] == "approved"


async def test_leave_with_no_manager_or_head_goes_to_the_leave_approvers(async_client):
    request = await raise_internal(async_client, "people.leave_request", "leave", uuid.uuid4(), {})
    assert approvers(request) == []
    nobody = await decide_internal(async_client, request, uuid.uuid4())
    assert nobody.json()["detail"]["code"] == "NOT_AN_APPROVER"
    assert (await decide_internal(async_client, request, uuid.uuid4(), "approve", "people.leave.approve")).status_code == 200


async def test_the_default_policy_is_made_once(async_client):
    for _ in range(2):
        await raise_internal(async_client, "people.leave_request", "leave", uuid.uuid4(), {"manager_user_id": str(uuid.uuid4())})
    policies = (await async_client.get(f"{BASE}/approvals/policies")).json()["data"]
    assert [p["code"] for p in policies] == ["default.people.leave_request.leave"]


async def test_an_unknown_kind_with_no_policy_is_still_refused(async_client):
    body = {
        "organization_id": str(TEST_ORG_ID), "requester_user_id": str(uuid.uuid4()),
        "subject": {"type": "x.thing", "id": str(uuid.uuid4())}, "request_type": "thing", "title": "T", "context": {},
    }
    res = await async_client.post(f"{INTERNAL}/requests", json=body)
    assert (res.status_code, res.json()["detail"]["code"]) == (422, "NO_APPROVAL_POLICY")


async def test_expenses_go_to_the_unit_head_up_to_the_limit_then_finance(async_client, fake_identity: FakeIdentity):
    unit, head = uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    small = await raise_internal(async_client, "finance.expense", "expense", uuid.uuid4(), {"amount": 25000, "unit_id": str(unit)})
    assert approvers(small) == [str(head)]
    large = await raise_internal(async_client, "finance.expense", "expense", uuid.uuid4(), {"amount": 25001, "unit_id": str(unit)})
    assert active_pool_step(large) == "Finance"
    assert (await decide_internal(async_client, large, head)).json()["detail"]["code"] == "NOT_AN_APPROVER"
    assert (await decide_internal(async_client, large, uuid.uuid4(), "approve", "finance.expense.approve")).status_code == 200


async def test_a_superuser_may_approve_their_own_expense_but_nobody_else_may(async_client, fake_identity: FakeIdentity):
    unit, head = uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    owner = uuid.uuid4()
    request = await raise_internal(async_client, "finance.expense", "expense", owner, {"amount": 500, "unit_id": str(unit)})
    plain = await decide_internal(async_client, request, owner)
    assert plain.json()["detail"]["code"] == "NOT_AN_APPROVER"
    body = {"organization_id": str(TEST_ORG_ID), "actor_user_id": str(owner), "actor_is_superuser": True, "decision": "approve"}
    res = await async_client.post(f"{INTERNAL}/requests/{request['id']}/decisions", json=body)
    assert res.status_code == 200, res.text


async def test_a_unit_heads_own_expense_goes_to_the_head_above(async_client, fake_identity: FakeIdentity):
    unit, head, above = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head, above]
    request = await raise_internal(async_client, "finance.expense", "expense", head, {"amount": 500, "unit_id": str(unit)})
    assert approvers(request) == [str(above)]


async def test_quotation_discounts_go_to_the_unit_head_then_sales(async_client, fake_identity: FakeIdentity):
    unit, head, owner = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    context = {"unit_id": str(unit), "no_approve_user_ids": [str(owner)]}
    modest = await raise_internal(async_client, "revenue.quotation", "discount", uuid.uuid4(), {"discount_pct": 15, **context})
    assert approvers(modest) == [str(head)]
    deep = await raise_internal(async_client, "revenue.quotation", "discount", uuid.uuid4(), {"discount_pct": 30, **context})
    assert active_pool_step(deep) == "Sales"
    refused = await decide_internal(async_client, deep, owner, "approve", "revenue.quotation.approve")
    assert refused.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"


async def test_a_quotation_is_sent_back_for_revision(async_client, fake_identity: FakeIdentity):
    unit, head = uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    request = await raise_internal(async_client, "revenue.quotation", "discount", uuid.uuid4(), {"discount_pct": 15, "unit_id": str(unit)})
    res = await decide_internal(async_client, request, head, "request_revision", comment="Too deep for this client")
    assert res.json()["request"]["status"] == "revision_required"


async def test_budgets_go_to_the_unit_head_then_budget_approvers(async_client, fake_identity: FakeIdentity):
    unit, head = uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    scoped = await raise_internal(async_client, "management.budget", "budget", uuid.uuid4(), {"unit_id": str(unit)})
    assert approvers(scoped) == [str(head)]
    after_head = (await decide_internal(async_client, scoped, head)).json()["request"]
    assert active_pool_step(after_head) == "Budget approvers"
    again = await decide_internal(async_client, scoped, head, "approve", "management.budget.approve")
    assert again.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"

    org_wide = await raise_internal(async_client, "management.budget", "budget", uuid.uuid4(), {})
    assert active_pool_step(org_wide) == "Budget approvers"


async def test_kpi_targets_without_a_unit_go_to_the_kpi_approvers(async_client):
    request = await raise_internal(async_client, "management.kpi_target", "kpi_target", uuid.uuid4(), {})
    done = await decide_internal(async_client, request, uuid.uuid4(), "approve", "management.kpi_target.approve")
    assert done.status_code == 200, done.text


async def test_internal_routes_need_the_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "secret")
    body = {"organization_id": str(TEST_ORG_ID), "requester_user_id": str(uuid.uuid4()),
            "subject": {"type": "people.leave_request", "id": str(uuid.uuid4())}, "request_type": "leave", "title": "T", "context": {}}
    assert (await async_client.post(f"{INTERNAL}/requests", json=body)).status_code == 403
    ok = await async_client.post(f"{INTERNAL}/requests", json=body, headers={"X-FBOS-Internal-Token": "secret"})
    assert ok.status_code == 201, ok.text


@pytest.fixture
def told(monkeypatch) -> list[tuple[str, list[str]]]:
    """Notifications sent: (title, the approvers named by role)."""
    from services.notification_client import notification_client

    sent: list[tuple[str, list[str]]] = []

    def notify(organization_id, recipient_ids, **kwargs):
        assert list(recipient_ids) == []  # who is told is the organization's choice: approvers go by role
        assert kwargs["event_type"] == "approval.waiting" and kwargs["data"]["request_title"]
        sent.append((kwargs["title"], sorted(str(u) for u in kwargs["roles"]["approvers"])))

    monkeypatch.setattr(notification_client, "notify", notify)
    return sent


async def test_approvers_are_told_when_a_step_reaches_them(async_client, fake_identity: FakeIdentity, told):
    unit, head, holder, requester = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    fake_identity.holders["management.budget.approve"] = [holder, head, requester]

    request = await raise_internal(async_client, "management.budget", "budget", requester, {"unit_id": str(unit)})
    assert told == [("Waiting for your approval: Leave: Priya S., 3 days", [str(head)])]

    await decide_internal(async_client, request, head)
    # The pool: everyone holding the permission, but not the requester nor the head who approved step 1.
    assert told[-1][1] == [str(holder)]

    await decide_internal(async_client, request, holder, "approve", "management.budget.approve")
    assert len(told) == 2  # finished: nobody else to tell


async def test_a_request_decided_in_control_takes_public_decisions(async_client, client_as):
    body = {
        "organization_id": str(TEST_ORG_ID), "requester_user_id": str(uuid.uuid4()), "decided_in": "control",
        "subject": {"type": "management.kpi_target", "id": str(uuid.uuid4())}, "request_type": "kpi_target",
        "title": "Target", "context": {},
    }
    request = (await async_client.post(f"{INTERNAL}/requests", json=body)).json()
    res = await client_as(uuid.uuid4(), permissions.APPROVAL_READ, "management.kpi_target.approve").post(
        f"{BASE}/approvals/requests/{request['id']}/decisions", json={"decision": "approve"}
    )
    assert res.status_code == 200, res.text


async def test_the_owning_service_withdraws_its_request(async_client):
    """C4.2: an expense edited or deleted while it waits takes its request back; a retry is harmless."""
    requester, manager = uuid.uuid4(), uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", requester, {"manager_user_id": str(manager)})
    body = {"organization_id": str(TEST_ORG_ID), "reason": "Expense changed"}
    first = await async_client.post(f"{INTERNAL}/requests/{request['id']}/cancel", json=body)
    assert (first.status_code, first.json()["status"]) == (200, "cancelled")
    again = await async_client.post(f"{INTERNAL}/requests/{request['id']}/cancel", json=body)
    assert (again.status_code, again.json()["status"]) == (200, "cancelled")
    refused = await decide_internal(async_client, request, manager)
    assert refused.status_code == 409


async def test_withdrawing_needs_the_internal_token(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    res = await async_client.post(
        f"{INTERNAL}/requests/{uuid.uuid4()}/cancel", json={"organization_id": str(TEST_ORG_ID), "reason": "x"}
    )
    assert res.status_code in (401, 403)
