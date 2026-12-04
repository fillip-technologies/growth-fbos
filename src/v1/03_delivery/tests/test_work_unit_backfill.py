"""
Migration a6b8d0f2c4e5: tasks saved before stage and child tasks inherited their project get
their `work_unit_id` filled in, so they show on the project's Tasks tab.
"""
import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, update

from models.task import Task
from tests.test_smoke import create_project, create_task

pytestmark = pytest.mark.asyncio

MIGRATION = Path(__file__).parents[1] / "migrations/versions/20261204_1000_a6b8d0f2c4e5_task_work_unit_backfill.py"


def load_migration():
    spec = importlib.util.spec_from_file_location("task_work_unit_backfill", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def set_task(db_session, task_id: str, **values) -> None:
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(task_id)).values(**values))


async def work_unit_of(db_session, task_id: str):
    return (await db_session.execute(select(Task.work_unit_id).where(Task.id == uuid.UUID(task_id)))).scalar_one()


async def test_backfill_fills_project_stage_and_child_tasks(async_client, db_session):
    project = await create_project(async_client, name="Launch")
    other = await create_project(async_client, name="Other")
    on_project = {"type": "work.work_unit", "id": project["id"]}

    about = await create_task(async_client, title="About the project", subject=on_project)
    child = await create_task(async_client, title="Child request", subject=None, parent_task_id=about["id"])
    stage = await create_task(async_client, title="Stage check")
    unrelated = await create_task(async_client, title="About a contract")
    kept = await create_task(async_client, title="Already on a project", subject=on_project)
    foreign_child = await create_task(async_client, title="Child in another org", subject=None, parent_task_id=about["id"])

    # As saved before the fix: no work unit, except where one was already set.
    for task in (about, child, stage, unrelated, foreign_child):
        await set_task(db_session, task["id"], work_unit_id=None)
    # A stage task on the child: filled only after the child is, on the next pass.
    await set_task(
        db_session, stage["id"], subject_type="task.task", subject_id=uuid.UUID(child["id"]), workflow_instance_id=uuid.uuid4()
    )
    await set_task(db_session, kept["id"], work_unit_id=uuid.UUID(other["id"]))
    await set_task(db_session, foreign_child["id"], organization_id=uuid.uuid4())
    await db_session.commit()

    backfill = load_migration().backfill
    filled = await (await db_session.connection()).run_sync(backfill)
    await db_session.commit()

    assert filled == 3
    for task in (about, child, stage):
        assert str(await work_unit_of(db_session, task["id"])) == project["id"]
    assert await work_unit_of(db_session, unrelated["id"]) is None
    assert await work_unit_of(db_session, foreign_child["id"]) is None
    assert str(await work_unit_of(db_session, kept["id"])) == other["id"]

    # Running it again changes nothing.
    assert await (await db_session.connection()).run_sync(backfill) == 0
