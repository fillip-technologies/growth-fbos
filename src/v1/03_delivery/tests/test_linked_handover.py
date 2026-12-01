"""
B12: a linked handover. Accepting it makes the receiving team their own task under the sender's;
the sender's task waits for it; when it is done the sender (only they) verifies the result or
sends it back, which reopens it. A handover that moves the work works as before.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import update

import permissions
from models.task import Task
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import ADMIN, act_as, error_code  # noqa: F401 — act_as is a fixture
from tests.test_smoke import BASE, create_project, create_task, ok

pytestmark = pytest.mark.asyncio

SEO, DEV = uuid.uuid4(), uuid.uuid4()
DEVELOPER = uuid.uuid4()
DUE = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0)


async def linked(client) -> tuple[dict, dict]:
    task = await create_task(client, title="Fix the sitemap", owning_unit_id=str(SEO), assignee_user_id=str(TEST_USER_ID))
    body = {"subject": {"type": "task.task", "id": task["id"]}, "from_unit_id": str(SEO), "to_unit_id": str(DEV),
            "reason": "Needs a developer", "mode": "link", "due_at": DUE.isoformat()}
    handover = await ok(await client.post(f"{BASE}/handovers", json=body), 201)
    return task, handover


async def accept(client, handover: dict, **body) -> dict:
    return await ok(await client.post(f"{BASE}/handovers/{handover['id']}/accept", json=body, headers={"If-Match": '"1"'}))


async def decide(client, handover: dict, action: str, expect: int = 200, **body):
    response = await client.post(f"{BASE}/handovers/{handover['id']}/{action}", json=body, headers={"If-Match": '"1"'})
    return await ok(response, expect) if expect < 400 else response


async def finish(db_session, task_id: str) -> None:
    await db_session.execute(
        update(Task).where(Task.id == uuid.UUID(task_id)).values(status="done", completed_at=datetime.now(timezone.utc))
    )
    await db_session.commit()


async def test_accepting_makes_the_receiving_team_their_own_task(async_client):
    task, handover = await linked(async_client)
    assert (handover["mode"], handover["status"], handover["child_task_id"], handover["result_status"]) == ("link", "requested", None, None)
    accepted = await accept(async_client, handover, assignee_user_id=str(DEVELOPER))
    assert (accepted["status"], accepted["result_status"]) == ("accepted", "in_progress")

    child = await ok(await async_client.get(f"{BASE}/tasks/{accepted['child_task_id']}"))
    assert (child["parent_task_id"], child["owning_unit"]["id"], child["origin_unit"]["id"]) == (task["id"], str(DEV), str(SEO))
    assert (child["source"], child["assignee"]["id"], child["created_by"]["id"]) == ("handover", str(DEVELOPER), str(TEST_USER_ID))
    assert datetime.fromisoformat(child["due_at"]).replace(tzinfo=timezone.utc) == DUE
    # The sender keeps their task; it waits for the other team's.
    original = await ok(await async_client.get(f"{BASE}/tasks/{task['id']}"))
    assert (original["owning_unit"]["id"], original["status"]) == (str(SEO), "blocked")
    assert original["attributes"]["blocked_by_task_id"] == child["id"]


async def test_the_sender_verifies_the_finished_result(async_client, act_as, db_session):
    task, handover = await linked(async_client)
    accepted = await accept(async_client, handover)
    assert error_code(await decide(async_client, accepted, "verify", 409)) == "INVALID_STATE_TRANSITION"  # not done yet
    await finish(db_session, accepted["child_task_id"])
    assert (await ok(await async_client.get(f"{BASE}/handovers/{handover['id']}")))["result_status"] == "awaiting_verification"

    someone_else = act_as(Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="Other",
        permissions=frozenset({permissions.HANDOVER_READ, permissions.HANDOVER_WRITE}),
    ))
    assert error_code(await decide(someone_else, accepted, "verify", 403)) == "NOT_HANDOVER_SENDER"

    sender = act_as(ADMIN)
    verified = await decide(sender, accepted, "verify", note="Looks right")
    assert (verified["status"], verified["result_status"], verified["verified_by"]["id"]) == ("completed", "verified", str(TEST_USER_ID))
    original = await ok(await sender.get(f"{BASE}/tasks/{task['id']}"))
    assert original["status"] == "in_progress" and "blocked_by_task_id" not in original["attributes"]
    # Verified: the work can be handed over again.
    again = {"subject": {"type": "task.task", "id": task["id"]}, "from_unit_id": str(SEO), "to_unit_id": str(DEV), "reason": "More", "mode": "link"}
    await ok(await sender.post(f"{BASE}/handovers", json=again), 201)


async def test_a_rejected_result_reopens_their_task(async_client, db_session):
    _, handover = await linked(async_client)
    accepted = await accept(async_client, handover)
    await finish(db_session, accepted["child_task_id"])
    sent_back = await decide(async_client, accepted, "reject-result", note="The robots.txt still blocks it")
    assert (sent_back["status"], sent_back["result_status"], sent_back["result_note"]) == ("accepted", "in_progress", "The robots.txt still blocks it")
    child = await ok(await async_client.get(f"{BASE}/tasks/{accepted['child_task_id']}"))
    assert (child["status"], child["completed_at"]) == ("rework", None)
    assert (await decide(async_client, accepted, "reject-result", 422)).status_code == 422  # a note is needed


async def test_one_linked_handover_at_a_time_and_tasks_only(async_client):
    task, handover = await linked(async_client)
    await accept(async_client, handover)
    retry = {"subject": {"type": "task.task", "id": task["id"]}, "from_unit_id": str(SEO), "to_unit_id": str(DEV),
             "reason": "Again", "mode": "link"}
    refused = await async_client.post(f"{BASE}/handovers", json=retry)
    assert (refused.status_code, error_code(refused)) == (409, "HANDOVER_ALREADY_OPEN")

    project = await create_project(async_client, owning_unit_id=str(SEO))
    body = {"subject": {"type": "work.work_unit", "id": project["id"]}, "from_unit_id": str(SEO), "to_unit_id": str(DEV),
            "reason": "Theirs", "mode": "link"}
    refused = await async_client.post(f"{BASE}/handovers", json=body)
    assert (refused.status_code, error_code(refused)) == (422, "VALIDATION_ERROR")


async def test_a_moving_handover_has_no_result_to_verify(async_client):
    task = await create_task(async_client, owning_unit_id=str(SEO))
    body = {"subject": {"type": "task.task", "id": task["id"]}, "from_unit_id": str(SEO), "to_unit_id": str(DEV), "reason": "Theirs"}
    handover = await ok(await async_client.post(f"{BASE}/handovers", json=body), 201)
    assert handover["mode"] == "move"
    accepted = await accept(async_client, handover)
    assert (accepted["child_task_id"], accepted["result_status"]) == (None, None)
    assert (await ok(await async_client.get(f"{BASE}/tasks/{task['id']}")))["owning_unit"]["id"] == str(DEV)
    assert error_code(await decide(async_client, accepted, "verify", 409)) == "INVALID_STATE_TRANSITION"


async def test_a_request_can_be_part_of_one_of_your_tasks(async_client):
    from tests.test_routing import add_rule, request

    await add_rule(async_client, task_type_code="task", unit_id=DEV, accepts_requests=True)
    mine = await create_task(async_client, owning_unit_id=str(SEO))
    asked = await request(async_client, task_type_code="task", parent_task_id=mine["id"])
    assert asked["parent_task_id"] == mine["id"]
    missing = await request(async_client, 404, task_type_code="task", parent_task_id=str(uuid.uuid4()))
    assert missing.status_code == 404
