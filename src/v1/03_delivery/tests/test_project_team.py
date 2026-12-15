"""
GET /work-units/{id}/team: a project's team is worked out from its tasks, with no manual step.
Everyone assigned a task linked to the project (or who logged time on one) is on it, beside its
manager and the people added by hand; each comes with what they did in this project only.
"""
from datetime import date, datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from models.task import Task
from models.task_tracking import TaskReview, TimeEntry
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import BASE, create_project, create_task, if_match, ok

pytestmark = pytest.mark.asyncio


def on(project: dict) -> dict:
    return {"type": "work.work_unit", "id": project["id"]}


async def team(client, project: dict) -> dict[str, dict]:
    rows = await ok(await client.get(f"{BASE}/work-units/{project['id']}/team"))
    return {row["user"]["id"]: row for row in rows}


async def test_people_with_project_tasks_join_the_team_by_themselves(async_client, db_session: AsyncSession):
    project = await create_project(async_client)
    other_project = await create_project(async_client, name="Another")
    maker, helper, by_hand, reviewer = (uuid.uuid4() for _ in range(4))
    await ok(await async_client.put(
        f"{BASE}/work-units/{project['id']}/members",
        json={"members": [{"user_id": str(by_hand), "member_role": "lead", "allocation_pct": 50}]},
        headers=if_match(project),
    ))

    first = await create_task(async_client, subject=on(project), assignee_user_id=str(maker))
    second = await create_task(async_client, subject=on(project), assignee_user_id=str(maker))
    await create_task(
        async_client, subject=on(project), assignee_user_id=str(maker),
        due_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
    )
    cancelled = await create_task(async_client, subject=on(project), assignee_user_id=str(uuid.uuid4()))
    # Not this project's work: another project's task, and a task for no project.
    await create_task(async_client, subject=on(other_project), assignee_user_id=str(maker))
    await create_task(async_client, assignee_user_id=str(maker))

    await db_session.execute(update(Task).where(Task.id == uuid.UUID(first["id"])).values(status="done"))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(cancelled["id"])).values(status="cancelled"))
    db_session.add_all([
        TimeEntry(organization_id=TEST_ORG_ID, task_id=uuid.UUID(second["id"]), user_id=maker, work_date=date.today(), minutes=90),
        # Someone who only logged time on a project task still worked on it.
        TimeEntry(organization_id=TEST_ORG_ID, task_id=uuid.UUID(second["id"]), user_id=helper, work_date=date.today(), minutes=30),
        TaskReview(task_id=uuid.UUID(first["id"]), reviewer_id=by_hand, result="approved"),
        # Checking work alone doesn't put someone on the team.
        TaskReview(task_id=uuid.UUID(first["id"]), reviewer_id=reviewer, result="approved"),
    ])
    await db_session.commit()

    rows = await team(async_client, project)
    assert set(rows) == {str(TEST_USER_ID), str(by_hand), str(maker), str(helper)}
    assert rows[str(TEST_USER_ID)]["sources"] == ["manager"]

    hand = rows[str(by_hand)]
    assert (hand["sources"], hand["member_role"], hand["allocation_pct"], hand["reviews_done"]) == (["manual"], "lead", 50.0, 1)
    assert hand["tasks_total"] == 0

    worker = rows[str(maker)]
    assert worker["sources"] == ["tasks"] and worker["member_role"] is None
    assert (worker["tasks_total"], worker["tasks_done"], worker["tasks_open"], worker["tasks_late"]) == (3, 1, 2, 1)
    assert worker["logged_minutes"] == 90 and worker["last_active_at"] is not None

    assert (rows[str(helper)]["sources"], rows[str(helper)]["tasks_total"], rows[str(helper)]["logged_minutes"]) == (["tasks"], 0, 30)

    # Order: manager, then people added by hand, then the rest by how much they did.
    order = [row["user"]["id"] for row in await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/team"))]
    assert order == [str(TEST_USER_ID), str(by_hand), str(maker), str(helper)]


async def test_moving_a_task_moves_the_person_on_the_team(async_client):
    project = await create_project(async_client)
    before, after = uuid.uuid4(), uuid.uuid4()
    task = await create_task(async_client, subject=on(project), assignee_user_id=str(before))
    assert str(before) in await team(async_client, project)

    await ok(await async_client.post(f"{BASE}/tasks/{task['id']}/assign", json={"assignee_user_id": str(after)}, headers=if_match(task)))
    rows = await team(async_client, project)
    assert str(after) in rows and str(before) not in rows


async def test_someone_added_by_hand_who_has_tasks_is_listed_once(async_client):
    project = await create_project(async_client)
    person = uuid.uuid4()
    await ok(await async_client.put(
        f"{BASE}/work-units/{project['id']}/members",
        json={"members": [{"user_id": str(person), "member_role": "member"}]},
        headers=if_match(project),
    ))
    await create_task(async_client, subject=on(project), assignee_user_id=str(person))

    rows = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/team"))
    assert [row["user"]["id"] for row in rows].count(str(person)) == 1
    mine = next(row for row in rows if row["user"]["id"] == str(person))
    assert mine["sources"] == ["manual", "tasks"] and mine["tasks_total"] == 1


async def test_a_project_of_another_company_is_not_found(async_client):
    project = await create_project(async_client)
    response = await async_client.get(f"{BASE}/work-units/{project['id']}/team", headers={"X-Organization-Id": str(uuid.uuid4())})
    assert response.status_code == 404


async def test_a_project_counts_its_workstreams_tasks_like_its_tasks_tab(async_client):
    project = await create_project(async_client)
    stream = await create_project(async_client, name="Support", parent_work_unit_id=project["id"])
    in_stream = uuid.uuid4()
    await create_task(async_client, subject=on(stream), assignee_user_id=str(in_stream))

    assert str(in_stream) in await team(async_client, project)
    # A workstream's own team has only its own tasks' people (it has no workstreams of its own).
    assert str(in_stream) in await team(async_client, stream)
    other_stream = await create_project(async_client, name="Design", parent_work_unit_id=project["id"])
    assert str(in_stream) not in await team(async_client, other_stream)
