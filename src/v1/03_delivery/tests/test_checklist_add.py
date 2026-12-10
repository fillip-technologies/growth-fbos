"""Adding a checklist item to a task that exists (gap plan R7, decisions A20-A22)."""
import uuid

import pytest
from sqlalchemy import select

from models.task import ChecklistItem, Task
from models.task_tracking import TaskStatusHistory
import permissions
from tests.conftest import TEST_ORG_ID
from tests.test_permissions import BASE, add_task, assert_denied, client_as  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

MANAGER = (permissions.TASK_READ, permissions.TASK_WRITE)


async def test_a_task_manager_adds_an_item_last_and_the_version_moves(client_as, db_session):
    task = await add_task(db_session, "in_progress", assignee=uuid.uuid4())
    db_session.add(ChecklistItem(task_id=task.id, seq=1, text="Draft", mandatory=True))
    await db_session.commit()

    manager = uuid.uuid4()
    res = await client_as(manager, *MANAGER).post(
        f"{BASE}/tasks/{task.id}/checklist", json={"text": "  Proof-read  ", "mandatory": False}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["version"] == 2
    assert res.headers["ETag"] == '"2"'
    assert [(i["seq"], i["text"], i["mandatory"]) for i in body["checklist"]] == [(1, "Draft", True), (2, "Proof-read", False)]

    history = (await db_session.execute(select(TaskStatusHistory).where(TaskStatusHistory.task_id == task.id))).scalars().all()
    assert [(h.from_status, h.to_status, h.changed_by, h.reason) for h in history] == [
        ("in_progress", "in_progress", manager, "Checklist item added: Proof-read"),
    ]


async def test_mandatory_by_default_and_if_match_is_checked_when_sent(client_as, db_session):
    task = await add_task(db_session, "open")
    client = client_as(uuid.uuid4(), *MANAGER)
    stale = await client.post(f"{BASE}/tasks/{task.id}/checklist", json={"text": "Sign-off"}, headers={"If-Match": '"7"'})
    assert stale.status_code == 412
    res = await client.post(f"{BASE}/tasks/{task.id}/checklist", json={"text": "Sign-off"}, headers={"If-Match": '"1"'})
    assert res.status_code == 200, res.text
    assert res.json()["checklist"][0]["mandatory"] is True


@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_a_finished_task_takes_no_new_items(client_as, db_session, status):
    task = await add_task(db_session, status)
    res = await client_as(uuid.uuid4(), *MANAGER).post(f"{BASE}/tasks/{task.id}/checklist", json={"text": "Late"})
    assert res.status_code == 409, res.text


async def test_the_assignee_without_task_write_cannot_add_items(client_as, db_session):
    assignee = uuid.uuid4()
    task = await add_task(db_session, "in_progress", assignee=assignee)
    res = await client_as(assignee, permissions.TASK_READ).post(f"{BASE}/tasks/{task.id}/checklist", json={"text": "Mine"})
    assert_denied(res, "PERMISSION_DENIED", permissions.TASK_WRITE)


async def test_someone_adds_items_to_their_own_personal_task(client_as, db_session):
    me = uuid.uuid4()
    task = await add_task(db_session, "in_progress", assignee=me)
    personal = await db_session.get(Task, task.id)
    personal.owning_unit_id, personal.created_by, personal.personal = None, me, True
    await db_session.commit()
    res = await client_as(me, permissions.TASK_READ, permissions.TASK_PERSONAL).post(
        f"{BASE}/tasks/{task.id}/checklist", json={"text": "Book the room"}
    )
    assert res.status_code == 200, res.text


async def test_empty_text_is_refused(client_as, db_session):
    task = await add_task(db_session, "open")
    res = await client_as(uuid.uuid4(), *MANAGER).post(f"{BASE}/tasks/{task.id}/checklist", json={"text": ""})
    assert res.status_code == 422


async def test_an_added_item_is_not_in_the_activity_feed(client_as, db_session):
    task = await add_task(db_session, "in_progress", assignee=uuid.uuid4())
    client = client_as(uuid.uuid4(), *MANAGER)
    assert (await client.post(f"{BASE}/tasks/{task.id}/checklist", json={"text": "Extra"})).status_code == 200
    feed = await client.get(f"{BASE}/tasks/activity")
    assert feed.status_code == 200, feed.text
    assert [i for i in feed.json()["data"] if i.get("from_status") and i.get("from_status") == i.get("to_status")] == []
