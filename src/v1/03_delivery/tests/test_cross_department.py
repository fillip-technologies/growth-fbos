"""
B8: work keeps the team it came from when it moves to another team. The origin team can find it
(origin_unit_id, owning_unit_not) and, with team visibility on, read it, but not change it; it
counts once, for the team holding it.
"""
import uuid

import pytest

import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as, error_code, ids  # noqa: F401 — act_as is a fixture
from tests.test_routing import add_rule, request
from tests.test_task_workflows import DEV, TRIAGE, WORKER, followed_task, person, setup_bug_flow, step
from tests.test_team_visibility import turn_on_team_visibility
from tests.test_smoke import BASE, if_match, ok

pytestmark = pytest.mark.asyncio

TRIAGE_LEAD = uuid.uuid4()


def triage_lead() -> Actor:
    """Reads and manages tasks, but only within Triage."""
    return Actor(
        user_id=TRIAGE_LEAD, organization_id=TEST_ORG_ID, user_type="employee", name="Lead",
        permissions=frozenset({permissions.TASK_READ, permissions.TASK_WRITE}),
        unit_scopes={permissions.TASK_READ: frozenset({TRIAGE})}, member_unit_ids=frozenset({TRIAGE}),
    )


async def moved_to_dev(act_as) -> dict:
    admin = act_as(ADMIN)
    await setup_bug_flow(admin)
    task = await followed_task(admin, assignee_user_id=str(WORKER))
    return await step(act_as(person(WORKER)), task, "accept")


async def test_moved_work_keeps_where_it_came_from(act_as):
    task = await moved_to_dev(act_as)
    assert (task["origin_unit"]["id"], task["current_unit"]["id"], task["owning_unit"]["id"]) == (str(TRIAGE), str(DEV), str(DEV))
    assert task["current_performer"] is None and task["requested_by"] is None

    admin = act_as(ADMIN)
    waiting = await ok(await admin.get(f"{BASE}/tasks", params={"origin_unit_id": str(TRIAGE), "owning_unit_not": str(TRIAGE)}))
    assert ids(waiting) == {task["id"]}
    assert ids(await ok(await admin.get(f"{BASE}/tasks", params={"owning_unit_id": str(TRIAGE)}))) == set()
    assert ids(await ok(await admin.get(f"{BASE}/tasks", params={"origin_unit_id": str(DEV)}))) == set()


async def test_the_origin_team_reads_it_but_cannot_change_it(act_as):
    task = await moved_to_dev(act_as)
    await turn_on_team_visibility(act_as(ADMIN))

    lead = act_as(triage_lead())
    assert task["id"] in ids(await ok(await lead.get(f"{BASE}/tasks")))
    assert (await ok(await lead.get(f"{BASE}/tasks/{task['id']}")))["current_unit"]["id"] == str(DEV)
    # Holding the write permission doesn't let them change Development's work now.
    assigned = await lead.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(TRIAGE_LEAD)}, headers=if_match(task))
    assert assigned.status_code == 404
    edited = await lead.patch(f"{BASE}/tasks/{task['id']}", json={"title": "Mine now"}, headers=if_match(task))
    assert edited.status_code == 404
    # And it isn't Triage's workload any more.
    stats = await ok(await lead.get(f"{BASE}/tasks/stats"))
    assert stats["open"] == 0


async def test_a_request_names_the_asking_team(act_as):
    admin = act_as(ADMIN)
    qa = uuid.uuid4()
    await add_rule(admin, task_type_code="task", unit_id=qa, accepts_requests=True)
    asker = act_as(Actor(
        user_id=TRIAGE_LEAD, organization_id=TEST_ORG_ID, user_type="employee", name="Lead",
        permissions=frozenset({permissions.TASK_READ, permissions.TASK_REQUEST}), member_unit_ids=frozenset({TRIAGE}),
    ))
    task = await request(asker, task_type_code="task", from_unit_id=str(TRIAGE))
    assert (task["origin_unit"]["id"], task["current_unit"]["id"], task["requested_by"]["id"]) == (str(TRIAGE), str(qa), str(TRIAGE_LEAD))
    refused = await request(asker, 422, task_type_code="task", from_unit_id=str(uuid.uuid4()))
    assert error_code(refused) == "VALIDATION_ERROR"
    # Without from_unit_id, the work starts where it is done.
    plain = await request(asker, task_type_code="task")
    assert plain["origin_unit"]["id"] == str(qa)
