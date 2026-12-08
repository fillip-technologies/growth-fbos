"""GET /approvals/inbox: what waits for the caller, with the exact total (gap plan C4.1, R4)."""
import uuid

import pytest

from tests.conftest import FakeIdentity
from tests.test_internal_approvals import INTERNAL, decide_internal, raise_internal
from tests.test_permissions import BASE, client_as  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

INBOX = f"{BASE}/approvals/inbox"


async def test_the_manager_sees_the_leave_and_the_requester_does_not(async_client, client_as):
    requester, manager = uuid.uuid4(), uuid.uuid4()
    request = await raise_internal(
        async_client, "people.leave_request", "leave", requester, {"manager_user_id": str(manager)}, version="1"
    )
    body = (await client_as(manager).get(INBOX)).json()
    assert body["total"] == 1
    [item] = body["data"]
    assert (item["id"], item["kind"], item["link"], item["decided_in"]) == (
        request["id"], "people.leave_request", "/people/leaves", "service"
    )
    assert (item["requested_by"]["id"], item["version"], item["step"]) == (str(requester), "1", "Manager")
    assert (await client_as(requester).get(INBOX)).json()["total"] == 0
    assert (await client_as(uuid.uuid4()).get(INBOX)).json()["total"] == 0


async def test_a_pool_step_waits_on_its_permission_holders_but_not_the_requester(async_client, client_as, fake_identity: FakeIdentity):
    requester, approver = uuid.uuid4(), uuid.uuid4()
    request = await raise_internal(async_client, "finance.expense", "expense", requester, {"amount": 90000, "currency": "INR"})
    holder = (await client_as(approver, "finance.expense.approve").get(INBOX)).json()
    assert [(i["id"], i["amount"], i["link"]) for i in holder["data"]] == [
        (request["id"], 90000.0, f"/expenses/{request['subject']['id']}")
    ]
    # The expense policy allows self-approval, but only a superuser takes it: not this requester.
    assert (await client_as(requester, "finance.expense.approve").get(INBOX)).json()["total"] == 0


async def test_a_decided_request_leaves_the_inbox(async_client, client_as):
    requester, manager = uuid.uuid4(), uuid.uuid4()
    request = await raise_internal(async_client, "people.leave_request", "leave", requester, {"manager_user_id": str(manager)})
    assert (await decide_internal(async_client, request, manager)).status_code == 200
    assert (await client_as(manager).get(INBOX)).json()["total"] == 0


async def test_kind_filter_paging_and_total(async_client, client_as):
    manager = uuid.uuid4()
    for _ in range(3):
        await raise_internal(async_client, "people.leave_request", "leave", uuid.uuid4(), {"manager_user_id": str(manager)})
    await raise_internal(async_client, "finance.expense", "expense", uuid.uuid4(), {"amount": 90000})
    me = client_as(manager, "finance.expense.approve")
    everything = (await me.get(INBOX)).json()
    assert everything["total"] == 4
    page = (await me.get(INBOX, params={"kind": "people.leave_request", "limit": 2, "offset": 2})).json()
    assert (page["total"], len(page["data"])) == (3, 1)


async def test_the_inbox_needs_no_permission_code(async_client, client_as):
    assert (await client_as(uuid.uuid4()).get(INBOX)).status_code == 200
