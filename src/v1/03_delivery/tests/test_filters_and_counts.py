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
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_smoke import BASE, create_project, create_task, ok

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


async def test_project_tasks_include_all_stages_stage_tasks_children_and_workstreams(async_client, db_session):
    from services.builtins import BUILTIN_TASK_TYPE_IDS
    from tests.test_routing import add_rule, request
    from tests.test_workflow_engine import publish, start

    project = await create_project(async_client, name="Launch")
    stream = await create_project(async_client, name="Support", parent_work_unit_id=project["id"])
    on_project = {"type": "work.work_unit", "id": project["id"]}

    statuses = ["draft", "open", "assigned", "in_progress", "blocked", "submitted", "in_review", "rework", "done", "cancelled"]
    expected_ids = set()
    for status in statuses:
        created = await create_task(async_client, title=f"Task {status}", subject=on_project)
        await db_session.execute(update(Task).where(Task.id == uuid.UUID(created["id"])).values(status=status))
        expected_ids.add(created["id"])

    # Older row matched via subject even if work_unit_id wasn't backfilled
    legacy = await create_task(async_client, title="Legacy project task", subject=on_project)
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(legacy["id"])).values(work_unit_id=None))
    expected_ids.add(legacy["id"])
    await db_session.commit()

    # Child request created from a project task without repeating subject
    qa = uuid.uuid4()
    await add_rule(async_client, task_type_code="task", unit_id=qa, accepts_requests=True)
    parent = await create_task(async_client, title="Parent", subject=on_project)
    child_request = await request(async_client, task_type_code="task", parent_task_id=parent["id"])
    assert child_request["work_unit_id"] == project["id"]
    expected_ids.update({parent["id"], child_request["id"]})

    # Workflow stage tasks spawned under a project task inherit its work_unit_id
    db_session.add(
        TaskTemplate(
            organization_id=TEST_ORG_ID,
            task_type_id=BUILTIN_TASK_TYPE_IDS["task"],
            code="STAGE-CHECK",
            title_template="Stage check",
        )
    )
    await db_session.commit()
    await publish(
        async_client,
        "proj-task-flow",
        {
            "stages": [
                {"code": "intake", "name": "Intake", "seq": 1, "stage_type": "start", "task_templates": [{"task_template_code": "STAGE-CHECK"}]},
                {"code": "done", "name": "Done", "seq": 2, "stage_type": "end"},
            ],
            "transitions": [{"code": "finish", "name": "Finish", "from": "intake", "to": "done", "trigger_type": "manual"}],
        },
    )
    await start(async_client, "proj-task-flow", parent)
    [stage_task] = (await ok(await async_client.get(f"{BASE}/tasks", params={"source": "workflow"})))["data"]
    assert stage_task["work_unit_id"] == project["id"]
    expected_ids.add(stage_task["id"])

    # Workstream tasks stay separate by default, and roll up when include_workstreams=true
    stream_task = await create_task(
        async_client, title="Stream work", subject={"type": "work.work_unit", "id": stream["id"]}
    )
    direct = set(await listed(async_client, work_unit_id=project["id"], limit=100))
    assert direct == expected_ids
    with_streams = set(
        await listed(async_client, work_unit_id=project["id"], include_workstreams="true", limit=100)
    )
    assert with_streams == expected_ids | {stream_task["id"]}
