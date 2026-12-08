"""
Fair credit (migration b7c9e1f3a5d6): a done task stays credited to whoever was assigned it when
it was finished, and keeps the first due date it was given when the due date moves.
"""
import importlib.util
from pathlib import Path
import uuid

import pytest
from sqlalchemy import select, text, update

from models.task import Task
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio

ASHA, RAVI = uuid.uuid4(), uuid.uuid4()
MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261207_1000_b7c9e1f3a5d6_task_performance_columns.py"


def worker(user_id: uuid.UUID) -> Actor:
    return Actor(user_id=user_id, organization_id=TEST_ORG_ID, user_type="employee", name="Worker",
                 permissions=frozenset({permissions.TASK_READ}))


async def finish(act_as, task: dict) -> dict:
    """The assignee starts and hands the task in; an admin passes it if it waits for review."""
    client = act_as(worker(uuid.UUID(task["assignee"]["id"])))
    task = await ok(await client.post(f"{BASE}/tasks/{task['id']}/start", json={}, headers=if_match(task)))
    task = await ok(await client.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(task)))
    client = act_as(ADMIN)
    if task["status"] != "done":
        await ok(await client.post(f"{BASE}/tasks/{task['id']}/reviews", json={"result": "pass"}), 201)
        task = await ok(await client.get(f"{BASE}/tasks/{task['id']}"))
    assert task["status"] == "done"
    return task


async def row(db_session, task_id: str) -> Task:
    db_session.expire_all()
    return (await db_session.execute(select(Task).where(Task.id == uuid.UUID(task_id)))).scalar_one()


async def test_done_task_is_credited_to_its_assignee_then(act_as, db_session):
    task = await create_task(act_as(ADMIN), assignee_user_id=str(ASHA))
    await finish(act_as, task)
    # Whoever holds it later, Asha finished it.
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(task["id"])).values(assignee_user_id=RAVI))
    await db_session.commit()
    assert (await row(db_session, task["id"])).completed_by_assignee_id == ASHA


async def test_first_due_date_is_kept_when_it_moves(async_client, db_session):
    task = await create_task(async_client, due_at="2026-12-05T10:00:00+00:00")
    assert task["original_due_at"].startswith("2026-12-05T10:00")
    moved = await ok(await async_client.patch(
        f"{BASE}/tasks/{task['id']}", json={"due_at": "2026-12-20T10:00:00+00:00"}, headers=if_match(task)
    ))
    assert moved["due_at"].startswith("2026-12-20") and moved["original_due_at"].startswith("2026-12-05")


async def test_a_task_without_a_due_date_gets_its_first_one_later(async_client):
    task = await create_task(async_client)
    assert task["original_due_at"] is None
    dated = await ok(await async_client.patch(
        f"{BASE}/tasks/{task['id']}", json={"due_at": "2026-12-09T10:00:00+00:00"}, headers=if_match(task)
    ))
    assert dated["original_due_at"].startswith("2026-12-09")


def load_migration():
    spec = importlib.util.spec_from_file_location("task_performance_columns", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_backfill_credits_the_assignee_at_completion_and_guesses_nothing(act_as, db_session):
    handed_on = await create_task(act_as(ADMIN), assignee_user_id=str(ASHA))
    await finish(act_as, handed_on)
    no_history = await create_task(act_as(ADMIN), assignee_user_id=str(RAVI))
    await finish(act_as, no_history)
    # As before the migration: nobody recorded, and Asha's task given to Ravi after she finished it.
    await db_session.execute(update(Task).values(completed_by_assignee_id=None))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(handed_on["id"])).values(assignee_user_id=RAVI))
    await db_session.execute(text("DELETE FROM task_assignments WHERE task_id = :id"), {"id": no_history["id"]})
    await db_session.commit()

    await db_session.run_sync(lambda session: load_migration().backfill(session.connection()))
    await db_session.commit()

    assert (await row(db_session, handed_on["id"])).completed_by_assignee_id == ASHA
    assert (await row(db_session, no_history["id"])).completed_by_assignee_id is None
