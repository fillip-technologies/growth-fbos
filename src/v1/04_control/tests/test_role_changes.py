"""
Role changes through Control (gap plan C4.5): People names each slot's approvers, Control decides;
delegations count on the day of the decision; a stalled step escalates to its pool; People's
delegation screen keeps working through the internal delegation routes.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest

from tests.conftest import TEST_ORG_ID
from tests.test_internal_approvals import INTERNAL, decide_internal, raise_internal
from tests.test_permissions import BASE, client_as  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

POOL = "people.role_change.approve"
INBOX = f"{BASE}/approvals/inbox"


def slots(**named: list[uuid.UUID]) -> dict:
    """A role change context: the slots People fills (`home_head`, `post_head`, `hr_head`, `access`, `finance`)."""
    return {f"{key}_user_ids": [str(u) for u in users] for key, users in named.items()}


async def raise_role_change(client, requester: uuid.UUID, context: dict) -> dict:
    return await raise_internal(client, "people.role_change", "role_change", requester, context)


def step(request: dict, seq: int) -> dict:
    return next(s for s in request["steps"] if s["seq"] == seq)


def statuses(request: dict) -> list[str]:
    return [s["status"] for s in sorted(request["steps"], key=lambda s: s["seq"])]


async def delegate(client, from_user: uuid.UUID, to_user: uuid.UUID, types=("role_change",), days=(-1, 5)):
    now = datetime.now(timezone.utc)
    body = {
        "organization_id": str(TEST_ORG_ID), "from_user_id": str(from_user), "to_user_id": str(to_user),
        "request_types": list(types), "valid_from": (now + timedelta(days=days[0])).isoformat(),
        "valid_to": (now + timedelta(days=days[1])).isoformat(),
    }
    return await client.post(f"{INTERNAL}/delegations", json=body)


# --- The default policy ---------------------------------------------------------------------------


async def test_the_open_step_first_then_only_the_slots_people_named(async_client):
    requester, employee, head, hr, pool_member = (uuid.uuid4() for _ in range(5))
    context = {**slots(home_head=[head], hr_head=[hr]), "no_approve_user_ids": [str(requester), str(employee)]}
    request = await raise_role_change(async_client, requester, context)
    assert request["policy"]["code"] == "default.people.role_change.role_change"
    assert [s["name"] for s in request["steps"]] == [
        "Approval", "Home department head approval", "Post department head approval", "HR head approval",
        "Access approval", "Finance approval",
    ]
    assert step(request, 1)["pool_permission"] == POOL

    after_pool = (await decide_internal(async_client, request, pool_member, "approve", POOL)).json()
    assert after_pool["request_completed"] is False
    assert [a["user"]["id"] for a in step(after_pool["request"], 2)["assignees"]] == [str(head)]

    after_head = (await decide_internal(async_client, request, head)).json()["request"]
    assert statuses(after_head) == ["approved", "approved", "skipped", "active", "pending", "pending"]

    done = (await decide_internal(async_client, request, hr)).json()
    assert done["request_completed"] is True
    assert statuses(done["request"]) == ["approved", "approved", "skipped", "approved", "skipped", "skipped"]


async def test_a_slot_naming_only_people_who_may_not_decide_opens_to_the_pool(async_client):
    requester, employee, pool_member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # People sends the HR head before dropping conflicts: here the HR head is the employee.
    context = {**slots(hr_head=[employee]), "no_approve_user_ids": [str(requester), str(employee)]}
    request = await raise_role_change(async_client, requester, context)
    await decide_internal(async_client, request, pool_member, "approve", POOL)

    refused = await decide_internal(async_client, request, employee, "approve", POOL)
    assert refused.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"
    other = uuid.uuid4()
    done = await decide_internal(async_client, request, other, "approve", POOL)
    assert done.json()["request_completed"] is True


async def test_whoever_approved_the_open_step_does_not_approve_a_later_one(async_client):
    hr, pool_member = uuid.uuid4(), uuid.uuid4()
    request = await raise_role_change(async_client, uuid.uuid4(), slots(hr_head=[hr, pool_member]))
    await decide_internal(async_client, request, pool_member, "approve", POOL)
    again = await decide_internal(async_client, request, pool_member, "approve", POOL)
    assert again.json()["detail"]["code"] == "NOT_ALLOWED_TO_DECIDE"
    assert (await decide_internal(async_client, request, hr)).json()["request_completed"] is True


async def test_unreadable_names_in_a_slot_are_ignored(async_client):
    request = await raise_role_change(async_client, uuid.uuid4(), {"finance_user_ids": ["not-a-uuid", 7]})
    await decide_internal(async_client, request, uuid.uuid4(), "approve", POOL)
    # The finance slot named nobody readable: it is not skipped (the key is set), so it goes to the pool.
    waiting = (await async_client.get(f"{BASE}/approvals/requests/{request['id']}")).json()
    assert step(waiting, 6)["status"] == "active" and step(waiting, 6)["pool_permission"] == POOL


# --- Delegation on the day of the decision ----------------------------------------------------------


async def test_a_delegation_made_after_the_step_started_lets_the_delegate_decide(async_client, client_as):
    hr, stand_in = uuid.uuid4(), uuid.uuid4()
    request = await raise_role_change(async_client, uuid.uuid4(), slots(hr_head=[hr]))
    await decide_internal(async_client, request, uuid.uuid4(), "approve", POOL)
    assert (await client_as(stand_in).get(INBOX)).json()["total"] == 0

    assert (await delegate(async_client, hr, stand_in)).status_code == 201
    inbox = (await client_as(stand_in).get(INBOX)).json()
    assert [(i["id"], i["link"], i["step"]) for i in inbox["data"]] == [
        (request["id"], "/people/role-changes", "HR head approval")
    ]

    done = (await decide_internal(async_client, request, stand_in)).json()
    assert done["request_completed"] is True
    assert done["acted_for"] == str(hr)


async def test_a_delegation_for_other_kinds_does_not_stand_in(async_client, client_as):
    hr, stand_in = uuid.uuid4(), uuid.uuid4()
    request = await raise_role_change(async_client, uuid.uuid4(), slots(hr_head=[hr]))
    await decide_internal(async_client, request, uuid.uuid4(), "approve", POOL)
    await delegate(async_client, hr, stand_in, types=("leave",))
    assert (await client_as(stand_in).get(INBOX)).json()["total"] == 0
    refused = await decide_internal(async_client, request, stand_in)
    assert refused.json()["detail"]["code"] == "NOT_AN_APPROVER"


async def test_a_delegation_not_yet_started_does_not_stand_in(async_client):
    hr, stand_in = uuid.uuid4(), uuid.uuid4()
    request = await raise_role_change(async_client, uuid.uuid4(), slots(hr_head=[hr]))
    await decide_internal(async_client, request, uuid.uuid4(), "approve", POOL)
    await delegate(async_client, hr, stand_in, days=(1, 5))
    assert (await decide_internal(async_client, request, stand_in)).json()["detail"]["code"] == "NOT_AN_APPROVER"


# --- Escalation -------------------------------------------------------------------------------------


async def test_a_stalled_step_escalates_to_its_pool_and_the_named_approver_keeps_their_place(async_client, client_as):
    hr, pool_member = uuid.uuid4(), uuid.uuid4()
    request = await raise_role_change(async_client, uuid.uuid4(), slots(hr_head=[hr]))
    await decide_internal(async_client, request, uuid.uuid4(), "approve", POOL)
    second = uuid.uuid4()
    assert (await decide_internal(async_client, request, second, "approve", POOL)).json()["detail"]["code"] == "NOT_AN_APPROVER"

    body = {"organization_id": str(TEST_ORG_ID)}
    escalated = await async_client.post(f"{INTERNAL}/requests/{request['id']}/escalations", json=body)
    assert escalated.status_code == 200, escalated.text
    assert step(escalated.json(), 4)["pool_permission"] == POOL
    again = await async_client.post(f"{INTERNAL}/requests/{request['id']}/escalations", json=body)
    assert step(again.json(), 4)["pool_permission"] == POOL

    assert (await client_as(pool_member, POOL).get(INBOX)).json()["total"] == 1
    assert (await client_as(hr).get(INBOX)).json()["total"] == 1
    done = await decide_internal(async_client, request, pool_member, "approve", POOL)
    assert done.json()["request_completed"] is True


async def test_escalating_a_closed_request_changes_nothing(async_client):
    request = await raise_role_change(async_client, uuid.uuid4(), {})
    await decide_internal(async_client, request, uuid.uuid4(), "approve", POOL)
    res = await async_client.post(f"{INTERNAL}/requests/{request['id']}/escalations", json={"organization_id": str(TEST_ORG_ID)})
    assert (res.status_code, res.json()["status"]) == (200, "approved")


async def test_a_named_step_escalates_to_the_first_pool_along_its_rule(async_client, fake_identity):
    unit, head = uuid.uuid4(), uuid.uuid4()
    fake_identity.heads[unit] = [head]
    request = await raise_internal(async_client, "management.kpi_target", "kpi_target", uuid.uuid4(), {"unit_id": str(unit)})
    res = await async_client.post(f"{INTERNAL}/requests/{request['id']}/escalations", json={"organization_id": str(TEST_ORG_ID)})
    assert step(res.json(), 1)["pool_permission"] == "management.kpi_target.approve"


async def test_escalating_someone_elses_request_is_not_found(async_client):
    request = await raise_role_change(async_client, uuid.uuid4(), {})
    res = await async_client.post(f"{INTERNAL}/requests/{request['id']}/escalations", json={"organization_id": str(uuid.uuid4())})
    assert res.status_code == 404


# --- Internal delegations -------------------------------------------------------------------------


async def test_delegations_are_made_listed_and_ended_for_a_user(async_client):
    me, stand_in = uuid.uuid4(), uuid.uuid4()
    made = await delegate(async_client, me, stand_in)
    assert made.status_code == 201, made.text
    delegation = made.json()
    assert (delegation["from_user"]["id"], delegation["to_user"]["id"], delegation["request_types"]) == (
        str(me), str(stand_in), ["role_change"]
    )
    assert delegation["reason"] is None

    params = {"organization_id": str(TEST_ORG_ID), "from_user_id": str(me)}
    listed = (await async_client.get(f"{INTERNAL}/delegations", params=params)).json()["data"]
    assert [d["id"] for d in listed] == [delegation["id"]]
    other_kind = (await async_client.get(f"{INTERNAL}/delegations", params={**params, "request_type": "leave"})).json()
    assert other_kind["data"] == []

    overlap = await delegate(async_client, me, uuid.uuid4())
    assert (overlap.status_code, overlap.json()["detail"]["code"]) == (409, "DELEGATION_OVERLAP")

    not_mine = {"organization_id": str(TEST_ORG_ID), "from_user_id": str(uuid.uuid4())}
    assert (await async_client.delete(f"{INTERNAL}/delegations/{delegation['id']}", params=not_mine)).status_code == 404
    assert (await async_client.delete(f"{INTERNAL}/delegations/{delegation['id']}", params=params)).status_code == 204
    assert (await async_client.get(f"{INTERNAL}/delegations", params=params)).json()["data"] == []


async def test_a_delegation_to_yourself_or_ending_before_it_starts_is_refused(async_client):
    me = uuid.uuid4()
    to_self = await delegate(async_client, me, me)
    assert (to_self.status_code, to_self.json()["detail"]["code"]) == (422, "VALIDATION_FAILED")
    backwards = await delegate(async_client, me, uuid.uuid4(), days=(3, 1))
    assert (backwards.status_code, backwards.json()["detail"]["code"]) == (422, "VALIDATION_FAILED")


async def test_internal_delegation_and_escalation_routes_need_the_internal_token(async_client, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "internal_service_token", "secret")
    params = {"organization_id": str(TEST_ORG_ID), "from_user_id": str(uuid.uuid4())}
    assert (await async_client.get(f"{INTERNAL}/delegations", params=params)).status_code == 403
    assert (await delegate(async_client, uuid.uuid4(), uuid.uuid4())).status_code == 403
    assert (await async_client.delete(f"{INTERNAL}/delegations/{uuid.uuid4()}", params=params)).status_code == 403
    res = await async_client.post(f"{INTERNAL}/requests/{uuid.uuid4()}/escalations", json={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 403
