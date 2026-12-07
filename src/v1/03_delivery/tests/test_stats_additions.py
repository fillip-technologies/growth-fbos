"""
GET /tasks/stats additions: open tasks per workflow stage, each person's task in progress, and
compare=previous_period (the window before, rebuilt from the status history, or null).
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import update

from models.task import Task
from models.task_tracking import TaskStatusHistory
from services import stats
from services.tasks import TaskFilters
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_task, ok
from tests.test_stage_board import WRITER, setup

pytestmark = pytest.mark.asyncio


async def test_open_tasks_by_stage_and_each_persons_task_in_progress(act_as):
    made = await setup(act_as)
    found = await ok(await act_as(ADMIN).get(f"{BASE}/tasks/stats"))

    assert found["by_stage"] == [
        {"stage_name": "Brief", "count": 3},
        {"stage_name": "Content writing", "count": 3},
        {"stage_name": "Graphic design", "count": 1},
    ]
    writer = next(p for p in found["people"] if p["user_id"] == str(WRITER))
    # The design post was the last one picked up.
    assert writer["current_task"]["id"] == made["design"][0]["id"]
    assert found["previous"] is None


async def _set(db_session, task: dict, **values) -> None:
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(task["id"])).values(**values))
    await db_session.commit()


async def _then(db_session, task: dict, from_status: str, to_status: str, when: datetime) -> None:
    db_session.add(TaskStatusHistory(task_id=uuid.UUID(task["id"]), from_status=from_status, to_status=to_status, changed_at=when))
    await db_session.commit()


async def test_previous_window_from_the_history(act_as, db_session):
    admin = act_as(ADMIN)
    made_at = datetime.now(timezone.utc)
    late = await create_task(admin, due_at=(made_at + timedelta(hours=6)).isoformat())
    await create_task(admin)  # open, no due date
    finished = await create_task(admin)
    await _set(db_session, finished, status="done", completed_at=made_at + timedelta(hours=1))
    await _then(db_session, finished, "open", "done", made_at + timedelta(hours=1))
    # The window before ends a day after the tasks were made.
    now = made_at + timedelta(days=31)

    result = await stats.task_stats(db_session, TEST_ORG_ID, TEST_USER_ID, TaskFilters(), done_within_days=30, weeks=8, now=now, compare=True)
    assert result.previous.model_dump() == {"open": 2, "completed": 1, "overdue": 1}

    # Once the late task's due date has moved, its due date back then isn't known.
    await _set(db_session, late, due_at=made_at + timedelta(days=60))
    result = await stats.task_stats(db_session, TEST_ORG_ID, TEST_USER_ID, TaskFilters(), done_within_days=30, weeks=8, now=now, compare=True)
    assert result.previous.model_dump() == {"open": 2, "completed": 1, "overdue": None}


async def test_previous_window_is_null_for_tasks_older_than_their_history(act_as, db_session):
    task = await create_task(act_as(ADMIN))
    await _set(db_session, task, created_at=datetime.now(timezone.utc) - timedelta(days=90))
    result = await stats.task_stats(
        db_session, TEST_ORG_ID, TEST_USER_ID, TaskFilters(), done_within_days=30, weeks=8, compare=True,
    )
    assert (result.previous.open, result.previous.overdue, result.previous.completed) == (None, None, 0)


async def test_compare_is_a_query_parameter(act_as):
    await create_task(act_as(ADMIN))
    found = await ok(await act_as(ADMIN).get(f"{BASE}/tasks/stats", params={"compare": "previous_period"}))
    assert set(found["previous"]) == {"open", "completed", "overdue"}
