"""
Repeating tasks in project templates (retainer plan section 6a): a template task may repeat; it
can't wait for other tasks nor be waited for; a rule placed on a board puts its tasks last in its
stage column.
"""
import copy
from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import select, update

from models.board import Board, BoardColumn
from models.delivery import Milestone
from models.task import Task
from models.task_template import RecurringTaskRule
import services.recurring as recurring
from tests.conftest import TEST_ORG_ID
from tests.test_project_periods import _rule, _template, sessions  # noqa: F401  (sessions is a fixture)
from tests.test_smoke import BASE, create_project, ok
from tests.test_template_structure import PLAN, new_template, save

pytestmark = pytest.mark.asyncio

MONTHLY = {"rrule": "FREQ=MONTHLY;BYMONTHDAY=1", "due_in_days": 3, "until": "project_end"}


def with_repeat(plan: dict, task_key: str, repeat: dict) -> dict:
    plan = copy.deepcopy(plan)
    for milestone in plan["milestones"]:
        for stage in milestone["stages"]:
            for task in stage.get("tasks", []):
                if task["key"] == task_key:
                    task["repeat"] = repeat
    return plan


def without_dependencies(plan: dict) -> dict:
    plan = copy.deepcopy(plan)
    for milestone in plan["milestones"]:
        for stage in milestone["stages"]:
            for task in stage.get("tasks", []):
                task.pop("depends_on", None)
    return plan


async def test_a_task_repeats_and_others_stay_one_time(async_client):
    await new_template(async_client, "SMM")

    version = await ok(await save(async_client, "SMM", with_repeat(without_dependencies(PLAN), "brief", MONTHLY)), 201)

    brief, research = version["structure"]["milestones"][0]["stages"][0]["tasks"]
    assert brief["repeat"] == {**MONTHLY, "rdates": [], "timezone": None, "mode": "schedule"}
    assert research["repeat"] is None


@pytest.mark.parametrize(
    ("task_key", "repeat", "message"),
    [
        ("research", MONTHLY, "can't wait for other tasks"),  # research depends on brief
        ("brief", MONTHLY, "can't wait for a repeating task"),  # research waits for brief
        ("pages", {"rrule": "FREQ=SOMETIMES"}, ""),
        ("pages", {"rrule": "FREQ=MINUTELY"}, ""),
        ("pages", {"due_in_days": 3}, "needs an RRULE or dates"),
        ("pages", {"rrule": "FREQ=WEEKLY", "timezone": "Mars/Olympus"}, ""),
    ],
)
async def test_a_repeat_is_checked_as_the_template_is_saved(async_client, task_key: str, repeat: dict, message: str):
    await new_template(async_client, "SMM")
    plan = copy.deepcopy(PLAN)
    plan["milestones"][1]["stages"][0]["tasks"][0]["depends_on"] = []  # pages waits for nothing

    refused = await save(async_client, "SMM", with_repeat(plan, task_key, repeat))

    assert refused.status_code == 422
    assert message in refused.text


async def test_a_rule_on_a_board_puts_each_task_last_in_its_column(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await create_project(async_client, planned_start="2026-10-01")
    milestone = Milestone(work_unit_id=uuid.UUID(project["id"]), code="M1", name="Run", seq=1, planned_date=datetime(2027, 1, 1).date(), status="pending")
    db_session.add(milestone)
    await db_session.flush()
    board = Board(organization_id=TEST_ORG_ID, work_unit_id=uuid.UUID(project["id"]), milestone_id=milestone.id, name="Run", version=1)
    db_session.add(board)
    await db_session.flush()
    column = BoardColumn(board_id=board.id, seq=1, name="To do")
    db_session.add(column)
    await db_session.commit()
    rule = await _rule(async_client, project)
    await db_session.execute(
        update(RecurringTaskRule)
        .where(RecurringTaskRule.id == uuid.UUID(rule["id"]))
        .values(milestone_id=milestone.id, board_column_id=column.id)
    )
    await db_session.commit()

    for day in (1, 20):
        assert await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, day, 4, 0, tzinfo=timezone.utc)) == 1

    async with sessions() as session:
        made = list((await session.execute(select(Task).where(Task.recurring_rule_id == uuid.UUID(rule["id"])).order_by(Task.board_rank))).scalars())
    assert [(t.milestone_id, t.board_column_id) for t in made] == [(milestone.id, column.id)] * 2
    assert [t.start_at.day for t in made] == [1, 20]  # the newer one last


async def test_a_column_is_numbered_afresh_when_its_keys_grow_long(async_client, db_session, sessions, people):
    from services.tasks import _put_at_end_of_column

    await _template(db_session)
    project = await create_project(async_client, planned_start="2026-10-01")
    milestone = Milestone(work_unit_id=uuid.UUID(project["id"]), code="M1", name="Run", seq=1, planned_date=datetime(2027, 1, 1).date(), status="pending")
    db_session.add(milestone)
    await db_session.flush()
    board = Board(organization_id=TEST_ORG_ID, work_unit_id=uuid.UUID(project["id"]), milestone_id=milestone.id, name="Run", version=1)
    db_session.add(board)
    await db_session.flush()
    column = BoardColumn(board_id=board.id, seq=1, name="To do")
    db_session.add(column)
    await db_session.commit()
    rule = await _rule(async_client, project)
    await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, 1, 4, 0, tzinfo=timezone.utc))
    await recurring.run_due_rules(sessions, people, now=datetime(2026, 10, 20, 4, 0, tzinfo=timezone.utc))

    async with sessions() as session:
        first, second = (await session.execute(select(Task).where(Task.recurring_rule_id == uuid.UUID(rule["id"])).order_by(Task.start_at))).scalars()
        first.board_column_id, first.milestone_id, first.board_rank = column.id, milestone.id, "z" * 64
        await session.flush()
        await _put_at_end_of_column(session, second, milestone.id, column.id)
        assert len(second.board_rank) <= 64
        assert first.board_rank < second.board_rank
