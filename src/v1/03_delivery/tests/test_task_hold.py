"""On hold: anyone who can see a task puts it on hold, at any open status, with a reason."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from tests.conftest import TEST_USER_ID
from tests.test_smoke import BASE, create_task, if_match, ok

pytestmark = pytest.mark.asyncio


async def hold(client, task, reason="Waiting for budget sign-off"):
    return await client.post(f"{BASE}/tasks/{task['id']}/hold", json={"reason": reason}, headers=if_match(task))


async def test_hold_needs_a_reason(async_client):
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    for reason in ("", "   "):
        response = await async_client.post(f"{BASE}/tasks/{task['id']}/hold", json={"reason": reason}, headers=if_match(task))
        assert response.status_code == 422


async def test_hold_from_assigned_and_in_progress_returns_to_where_it_was(async_client):
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    assert task["status"] == "assigned"
    held = await ok(await hold(async_client, task))
    assert held["status"] == "on_hold"
    assert held["attributes"]["hold_reason"] == "Waiting for budget sign-off"
    resumed = await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/resume", headers=if_match(held)))
    assert resumed["status"] == "assigned"
    assert "hold_reason" not in resumed["attributes"]

    started = await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/start", headers=if_match(resumed)))
    held = await ok(await hold(async_client, started))
    # Held work can't be started, submitted or held again.
    assert (await async_client.post(f"{BASE}/tasks/{task['id']}/start", headers=if_match(held))).status_code == 409
    assert (await hold(async_client, held)).status_code == 409
    resumed = await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/resume", headers=if_match(held)))
    assert resumed["status"] == "in_progress"

    history = await ok(await async_client.get(f"{BASE}/tasks/{task['id']}/history"))
    assert any(h["to_status"] == "on_hold" and h["reason"] == "Waiting for budget sign-off" for h in history["data"])


async def test_hold_from_review_keeps_the_review(async_client):
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID), reviewer_user_id=str(uuid.uuid4()), task_type_code="feature")
    task = await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/start", headers=if_match(task)))
    submitted = await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(task)))
    assert submitted["status"] in ("submitted", "in_review")
    held = await ok(await hold(async_client, submitted))
    resumed = await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/resume", headers=if_match(held)))
    assert resumed["status"] == submitted["status"]


async def test_board_counts_held_tasks_in_their_own_column(async_client):
    task = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    await ok(await hold(async_client, task))
    board = await ok(await async_client.get(f"{BASE}/tasks/board"))
    columns = {c["key"]: c for c in board["columns"]}
    assert columns["on_hold"]["count"] >= 1
    assert task["id"] in {t["id"] for t in columns["on_hold"]["tasks"]}


async def test_hold_pauses_the_sla_clock(async_client, db_session: AsyncSession):
    ticket = await create_task(async_client, task_type_code="ticket", priority="p3", assignee_user_id=str(TEST_USER_ID))
    held = await ok(await hold(async_client, ticket))
    assert held["sla"]["state"] == "paused"
    stored = await db_session.get(Task, uuid.UUID(ticket["id"]))
    stored.attributes = {**stored.attributes, "sla_paused_since": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
    await db_session.commit()
    resumed = await ok(await async_client.post(f"{BASE}/tasks/{ticket['id']}/resume", headers=if_match(held)))
    assert resumed["sla"]["state"] == "running"
    assert resumed["sla"]["paused_minutes"] == 60
