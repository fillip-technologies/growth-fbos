"""
The approval engine (gap plan C4.0): approvers per step from the policy's rule, fallbacks, pools,
delegation, who may not decide, quorum, skip conditions, version checks and retried decisions.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest

import permissions
from tests.conftest import FakeIdentity
from tests.test_permissions import BASE, ClientAs, client_as  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

POOL = "finance.expense.approve"


async def make_policy(client_as: ClientAs, steps: list[dict], condition: dict | None = None, priority: int = 0, kind: str = "expense") -> None:
    manager = client_as(uuid.uuid4(), permissions.APPROVAL_MANAGE)
    body = {
        "code": f"P-{uuid.uuid4().hex[:8]}", "name": "Test policy", "subject_type": "finance.expense",
        "request_type": kind, "condition": condition or {}, "priority": priority, "version_no": 1, "status": "active",
        "steps": [{"seq": i + 1, "name": f"Step {i + 1}", **step} for i, step in enumerate(steps)],
    }
    res = await manager.post(f"{BASE}/approvals/policies", json=body)
    assert res.status_code == 201, res.text


async def raise_request(client_as: ClientAs, requester: uuid.UUID, context: dict, kind: str = "expense", version: str | None = "1") -> dict:
    body = {
        "subject": {"type": "finance.expense", "id": str(uuid.uuid4())}, "subject_version": version,
        "request_type": kind, "title": "Expense: Taxi, 1,200", "context": context,
    }
    res = await client_as(requester, permissions.APPROVAL_WRITE).post(f"{BASE}/approvals/requests", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def decide(client_as: ClientAs, user: uuid.UUID, request: dict, decision: str = "approve", *codes: str, **extra):
    headers = extra.pop("headers", None)
    body = {"decision": decision, "comment": extra.pop("comment", "ok"), **extra}
    client = client_as(user, permissions.APPROVAL_READ, *codes)
    return await client.post(f"{BASE}/approvals/requests/{request['id']}/decisions", json=body, headers=headers)


def approvers(request: dict, seq: int = 1) -> list[str]:
    step = next(s for s in request["steps"] if s["seq"] == seq)
    return [a["user"]["id"] for a in step["assignees"]]


def step_status(request: dict, seq: int) -> str:
    return next(s for s in request["steps"] if s["seq"] == seq)["status"]


async def test_the_manager_approves_and_the_requester_cannot(client_as):
    await make_policy(client_as, [{"approver_selector": {"kind": "manager"}}])
    requester, manager = uuid.uuid4(), uuid.uuid4()
    request = await raise_request(client_as, requester, {"manager_user_id": str(manager)})
    assert request["status"] == "in_progress"
    assert approvers(request) == [str(manager)]

    own = await decide(client_as, requester, request)
    assert (own.status_code, own.json()["detail"]["code"]) == (403, "SELF_APPROVAL_NOT_ALLOWED")
    stranger = await decide(client_as, uuid.uuid4(), request)
    assert (stranger.status_code, stranger.json()["detail"]["code"]) == (403, "NOT_AN_APPROVER")

    done = await decide(client_as, manager, request)
    assert done.status_code == 200, done.text
    assert done.json()["request_completed"] is True
    assert done.json()["request"]["status"] == "approved"


async def test_a_unit_head_who_is_the_requester_passes_it_up(client_as, fake_identity: FakeIdentity):
    await make_policy(client_as, [{"approver_selector": {"kind": "unit_head"}}])
    unit, head, head_above = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head, head_above]

    theirs = await raise_request(client_as, head, {"unit_id": str(unit)})
    assert approvers(theirs) == [str(head_above)]
    someone_elses = await raise_request(client_as, uuid.uuid4(), {"unit_id": str(unit)})
    assert approvers(someone_elses) == [str(head)]


async def test_nobody_found_falls_back_to_the_pool(client_as):
    await make_policy(client_as, [{"approver_selector": {
        "kind": "manager", "fallback": {"kind": "unit_head", "fallback": {"kind": "permission_pool", "permission": POOL}},
    }}])
    request = await raise_request(client_as, uuid.uuid4(), {})
    assert approvers(request) == []

    without = await decide(client_as, uuid.uuid4(), request)
    assert without.json()["detail"]["code"] == "NOT_AN_APPROVER"
    holder = uuid.uuid4()
    done = await decide(client_as, holder, request, "approve", POOL)
    assert done.status_code == 200, done.text
    assert done.json()["request"]["status"] == "approved"
    assert approvers(done.json()["request"]) == [str(holder)]


async def test_a_rule_that_finds_nobody_goes_to_the_approvals_managers(client_as):
    await make_policy(client_as, [{"approver_selector": {"role": "sales_head"}}])  # a rule the engine doesn't know
    request = await raise_request(client_as, uuid.uuid4(), {})
    done = await decide(client_as, uuid.uuid4(), request, "approve", permissions.APPROVAL_MANAGE)
    assert done.status_code == 200, done.text


async def test_the_policy_and_its_steps_follow_the_amount(client_as, fake_identity: FakeIdentity):
    unit, head = uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    limit = {"<=": [{"var": "amount"}, 25000]}
    await make_policy(client_as, [
        {"approver_selector": {"kind": "unit_head"}, "skip_condition": {"!": limit}},
        {"approver_selector": {"kind": "permission_pool", "permission": POOL}, "skip_condition": limit},
    ])

    small = await raise_request(client_as, uuid.uuid4(), {"amount": 1200, "unit_id": str(unit)})
    assert (step_status(small, 1), step_status(small, 2)) == ("active", "pending")
    assert approvers(small) == [str(head)]
    done = await decide(client_as, head, small)
    assert done.json()["request"]["status"] == "approved"
    assert step_status(done.json()["request"], 2) == "skipped"

    large = await raise_request(client_as, uuid.uuid4(), {"amount": 90000, "unit_id": str(unit)})
    assert (step_status(large, 1), step_status(large, 2)) == ("skipped", "active")
    assert (await decide(client_as, head, large)).json()["detail"]["code"] == "NOT_AN_APPROVER"


async def test_a_policy_whose_condition_does_not_hold_is_passed_over(client_as):
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(uuid.uuid4())]}}],
                      condition={">": [{"var": "amount"}, 100000]}, priority=10)
    fallback_approver = uuid.uuid4()
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(fallback_approver)]}}])
    request = await raise_request(client_as, uuid.uuid4(), {"amount": 500})
    assert approvers(request) == [str(fallback_approver)]


async def test_a_policy_with_an_unknown_operator_is_refused(client_as):
    manager = client_as(uuid.uuid4(), permissions.APPROVAL_MANAGE)
    body = {
        "code": "BAD", "name": "Bad", "subject_type": "finance.expense", "request_type": "expense",
        "condition": {"regex": ["a", "b"]}, "priority": 0, "version_no": 1, "status": "active", "steps": [],
    }
    res = await manager.post(f"{BASE}/approvals/policies", json=body)
    assert (res.status_code, res.json()["detail"]["code"]) == (422, "INVALID_CONDITION")


async def test_whoever_approved_an_earlier_step_or_is_named_by_the_service_cannot_decide(client_as):
    first = uuid.uuid4()
    await make_policy(client_as, [
        {"approver_selector": {"kind": "users", "user_ids": [str(first)]}},
        {"approver_selector": {"kind": "permission_pool", "permission": POOL}},
    ])
    owner = uuid.uuid4()
    request = await raise_request(client_as, uuid.uuid4(), {"no_approve_user_ids": [str(owner)]})
    assert (await decide(client_as, first, request)).status_code == 200

    again = await decide(client_as, first, request, "approve", POOL)
    assert (again.status_code, again.json()["detail"]["code"]) == (403, "NOT_ALLOWED_TO_DECIDE")
    named = await decide(client_as, owner, request, "approve", POOL)
    assert named.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"
    assert (await decide(client_as, uuid.uuid4(), request, "approve", POOL)).json()["request"]["status"] == "approved"


async def test_self_approval_when_the_rule_allows_it(client_as):
    requester = uuid.uuid4()
    await make_policy(client_as, [{"approver_selector": {"kind": "permission_pool", "permission": POOL, "allow_self_approval": True}}])
    request = await raise_request(client_as, requester, {})
    assert (await decide(client_as, requester, request, "approve", POOL)).status_code == 200


async def test_an_approver_away_has_their_delegate_decide(client_as):
    approver, delegate = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    res = await client_as(approver, permissions.APPROVAL_READ).post(
        f"{BASE}/approvals/delegations",
        json={"to_user_id": str(delegate), "valid_from": (now - timedelta(days=1)).isoformat(),
              "valid_to": (now + timedelta(days=5)).isoformat(), "reason": "On leave"},
    )
    assert res.status_code == 201, res.text
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(approver)]}}])
    request = await raise_request(client_as, uuid.uuid4(), {})
    step = request["steps"][0]
    assert [(a["user"]["id"], (a["delegated_from"] or {}).get("id")) for a in step["assignees"]] == [
        (str(approver), None), (str(delegate), str(approver)),
    ]
    assert (await decide(client_as, delegate, request)).json()["request"]["status"] == "approved"


async def test_a_delegation_for_other_kinds_is_not_used(client_as):
    approver, delegate = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)
    await client_as(approver, permissions.APPROVAL_READ).post(
        f"{BASE}/approvals/delegations",
        json={"to_user_id": str(delegate), "request_types": ["leave"], "valid_from": (now - timedelta(days=1)).isoformat(),
              "valid_to": (now + timedelta(days=5)).isoformat(), "reason": "On leave"},
    )
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(approver)]}}])
    request = await raise_request(client_as, uuid.uuid4(), {})
    assert approvers(request) == [str(approver)]


async def test_quorum_all_waits_for_every_named_approver(client_as):
    a, b = uuid.uuid4(), uuid.uuid4()
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(a), str(b)]}, "quorum": "all"}])
    request = await raise_request(client_as, uuid.uuid4(), {})
    first = await decide(client_as, a, request)
    assert (first.json()["step_completed"], first.json()["request"]["status"]) == (False, "in_progress")
    assert (await decide(client_as, b, request)).json()["request"]["status"] == "approved"


async def test_any_one_named_approver_is_enough_by_default(client_as):
    a, b = uuid.uuid4(), uuid.uuid4()
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(a), str(b)]}}])
    request = await raise_request(client_as, uuid.uuid4(), {})
    done = (await decide(client_as, b, request)).json()["request"]
    assert done["status"] == "approved"
    assert {x["status"] for x in done["steps"][0]["assignees"]} == {"approve", "not_needed"}


async def test_a_decision_on_another_version_is_refused(client_as):
    approver = uuid.uuid4()
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(approver)]}}])
    request = await raise_request(client_as, uuid.uuid4(), {}, version="3")
    stale = await decide(client_as, approver, request, subject_version="2")
    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "SUBJECT_CHANGED")
    assert (await decide(client_as, approver, request, subject_version="3")).status_code == 200


async def test_a_retried_decision_gets_the_same_answer(client_as):
    approver = uuid.uuid4()
    await make_policy(client_as, [{"approver_selector": {"kind": "users", "user_ids": [str(approver)]}}])
    request = await raise_request(client_as, uuid.uuid4(), {})
    key = {"Idempotency-Key": "decide-1"}
    first = await decide(client_as, approver, request, headers=key)
    again = await decide(client_as, approver, request, headers=key)
    assert first.status_code == again.status_code == 200
    assert again.json()["request_completed"] is True
    other = await decide(client_as, approver, request)
    assert other.status_code == 409


async def test_rejecting_ends_the_request_and_needs_a_comment(client_as):
    approver = uuid.uuid4()
    await make_policy(client_as, [
        {"approver_selector": {"kind": "users", "user_ids": [str(approver)]}},
        {"approver_selector": {"kind": "permission_pool", "permission": POOL}},
    ])
    request = await raise_request(client_as, uuid.uuid4(), {})
    assert (await decide(client_as, approver, request, "reject", comment=None)).json()["detail"]["code"] == "COMMENT_REQUIRED"
    done = (await decide(client_as, approver, request, "reject", comment="Not in budget")).json()
    assert done["request"]["status"] == "rejected"
    assert step_status(done["request"], 2) == "pending"
