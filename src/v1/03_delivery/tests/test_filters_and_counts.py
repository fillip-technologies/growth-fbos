"""
B10: the task list filters Home needs (tasks I gave, tasks I check, where tasks came from, the
template a task was made from) and the summary counts that go with them, so the console no
longer reads 100 tasks and filters them itself.
"""
import uuid

import pytest
from sqlalchemy import update

from models.task import Task
from models.task_template import TaskTemplate
from tests.conftest import TEST_USER_ID
from tests.test_smoke import BASE, create_task, ok

pytestmark = pytest.mark.asyncio


async def listed(client, **params) -> list[str]:
    return [t["id"] for t in (await ok(await client.get(f"{BASE}/tasks", params=params)))["data"]]


async def summary(client, **params) -> dict:
    return await ok(await client.get(f"{BASE}/tasks/summary", params=params))


async def test_tasks_i_gave_and_tasks_i_check(async_client, db_session):
    someone = uuid.uuid4()
    mine_to_check = await create_task(async_client, assignee_user_id=str(someone), reviewer_user_id=str(TEST_USER_ID))
    given_by_other = await create_task(async_client, assignee_user_id=str(TEST_USER_ID))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(given_by_other["id"])).values(created_by=someone))
    await db_session.commit()

    assert await listed(async_client, reviewer="me") == [mine_to_check["id"]]
    assert await listed(async_client, created_by="me") == [mine_to_check["id"]]
    assert await listed(async_client, created_by=str(someone)) == [given_by_other["id"]]
    assert (await async_client.get(f"{BASE}/tasks", params={"reviewer": "nobody"})).status_code == 422


async def test_tasks_by_where_they_came_from(async_client):
    task = await create_task(async_client)
    assert await listed(async_client, source="manual") == [task["id"]]
    assert await listed(async_client, source=["recurring", "request"]) == []
    assert (await async_client.get(f"{BASE}/tasks", params={"source": "made-up"})).status_code == 422


async def test_a_task_shows_and_filters_by_its_template(async_client, db_session):
    template = await ok(
        await async_client.post(
            f"{BASE}/task-templates", json={"code": "SMM", "task_type_code": "task", "title_template": "SMM checklist"}
        ),
        201,
    )
    from_template = await create_task(async_client)
    plain = await create_task(async_client)
    await db_session.execute(
        update(Task).where(Task.id == uuid.UUID(from_template["id"])).values(template_id=uuid.UUID(template["id"]))
    )
    await db_session.commit()

    shown = await ok(await async_client.get(f"{BASE}/tasks/{from_template['id']}"))
    assert shown["template"] == {"id": template["id"], "code": "SMM", "title": "SMM checklist"}
    assert (await ok(await async_client.get(f"{BASE}/tasks/{plain['id']}")))["template"] is None
    assert await listed(async_client, template_code="SMM") == [from_template["id"]]
    assert await listed(async_client, template_code="OTHER") == []


async def test_a_template_code_of_another_organization_matches_nothing(async_client, db_session):
    task = await create_task(async_client)
    task_type_id = (await db_session.get(Task, uuid.UUID(task["id"]))).task_type_id
    other = TaskTemplate(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), code="SMM", title_template="Theirs", task_type_id=task_type_id
    )
    db_session.add(other)
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(task["id"])).values(template_id=other.id))
    await db_session.commit()
    assert await listed(async_client, template_code="SMM") == []


async def test_summary_counts_review_and_given_work(async_client, db_session):
    someone = uuid.uuid4()
    team = uuid.uuid4()
    await create_task(async_client, assignee_user_id=str(someone), owning_unit_id=str(team))  # given, assigned
    await create_task(async_client, owning_unit_id=str(team))  # given, in the team's queue
    await create_task(async_client, assignee_user_id=str(TEST_USER_ID))  # my own: not "given"
    waiting = await create_task(async_client, assignee_user_id=str(someone), reviewer_user_id=str(TEST_USER_ID))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(waiting["id"])).values(status="in_review"))
    await db_session.commit()

    counts = await summary(async_client)
    assert counts["waiting_for_my_review"] == 1
    assert counts["given_by_me_in_progress"] == 3  # the two team tasks and the one waiting for review
    assert counts["assigned_open"] == 1

    in_team = await summary(async_client, owning_unit_id=str(team))
    assert (in_team["given_by_me_in_progress"], in_team["assigned_open"], in_team["waiting_for_my_review"]) == (2, 0, 0)


async def test_counts_go_beyond_a_page(async_client):
    for _ in range(105):
        await create_task(async_client, assignee_user_id=str(uuid.uuid4()))
    assert (await summary(async_client))["given_by_me_in_progress"] == 105
