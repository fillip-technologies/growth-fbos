"""A project's repeating rules follow its status (retainer plan A3, Q-R9)."""
from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import update

from models.task import Task
from models.task_template import RecurringTaskRule
from models.work_unit import WorkUnit
import services.recurring as recurring
from tests.test_project_periods import _project, _rule, _tasks, _template, sessions  # noqa: F401  (sessions is a fixture)
from tests.test_smoke import BASE, if_match, ok

pytestmark = pytest.mark.asyncio


def utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


async def _status(client, project_id: str, to_status: str) -> dict:
    project = await ok(await client.get(f"{BASE}/work-units/{project_id}"))
    return await ok(await client.post(
        f"{BASE}/work-units/{project_id}/status", json={"to_status": to_status, "reason": "Client asked"}, headers=if_match(project)
    ))


async def _rule_status(sessions, rule_id: str) -> str:
    async with sessions() as session:
        return (await session.get(RecurringTaskRule, uuid.UUID(rule_id))).status


async def test_on_hold_makes_no_tasks_and_back_to_active_resumes_without_making_up(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session)
    rule = await _rule(async_client, project)
    await _status(async_client, project["id"], "on_hold")

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 0
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 1, 4, 0)) == 0
    assert await _rule_status(sessions, rule["id"]) == "active"

    await _status(async_client, project["id"], "active")
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 1, 5, 0)) == 0  # 1 Nov passed on hold
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 20, 4, 0)) == 1
    assert len(await _tasks(sessions)) == 1


@pytest.mark.parametrize("ending", ["cancelled", "completed"])
async def test_an_ended_project_ends_its_rules(async_client, db_session, sessions, people, ending: str):
    await _template(db_session)
    project = await _project(async_client, db_session)
    rule = await _rule(async_client, project)

    await _status(async_client, project["id"], ending)

    assert await _rule_status(sessions, rule["id"]) == "ended"
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 0


async def test_the_worker_ends_a_rule_whose_project_ended_another_way(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session)
    rule = await _rule(async_client, project)
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(project["id"])).values(status="closed"))
    await db_session.commit()

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 0
    assert await _rule_status(sessions, rule["id"]) == "ended"


async def test_finishing_a_task_on_a_project_on_hold_makes_no_next_one(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session)
    rule = await _rule(async_client, project)
    await db_session.execute(
        update(RecurringTaskRule).where(RecurringTaskRule.id == uuid.UUID(rule["id"])).values(mode="after_done")
    )
    await db_session.commit()
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 1
    (task,) = await _tasks(sessions)
    await _status(async_client, project["id"], "on_hold")

    from services.tasks import _maybe_advance_after_done

    async with sessions() as session:
        finished = await session.get(Task, task.id)
        finished.status = "done"
        assert await _maybe_advance_after_done(session, people, finished, utc(2026, 10, 21, 4, 0)) is None


async def test_planned_retainer_and_workstream_pause_repeating_rules_until_active(async_client, db_session, sessions, people):
    from sqlalchemy import select
    from models.work_unit import WorkUnitPeriod
    from tests.test_smoke import create_project

    await _template(db_session)
    team_id = uuid.uuid4()
    retainer = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(team_id),
        planned_start="2026-10-01",
        planned_end=None,
        workstreams=[
            {"name": "SEO", "owning_unit_id": str(team_id), "manager_user_id": str(uuid.uuid4())},
        ],
    )
    assert retainer["status"] == "planned"
    [stream] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]

    await _rule(async_client, retainer)
    await _rule(async_client, stream)

    # While planned, rules create 0 tasks and open 0 periods.
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 0
    assert await _tasks(sessions) == []
    async with sessions() as session:
        assert (await session.scalars(select(WorkUnitPeriod))).all() == []

    # Activating the retainer unpauses both direct and workstream rules.
    await _status(async_client, retainer["id"], "active")
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 1, 4, 0)) == 2
    assert len(await _tasks(sessions)) == 2
