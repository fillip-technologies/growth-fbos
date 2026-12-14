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
from tests.test_template_installs import cards, project_of, template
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


# --- Installing (A7) -----------------------------------------------------------------------

WEEKLY_UPDATE = {"rrule": "FREQ=WEEKLY;BYDAY=FR", "due_in_days": 1}
# The discovery milestone starts on Monday 2 March 2026 and is due on the 12th: a repeat that
# stops with it has one Friday, the 6th.


def repeating_plan() -> dict:
    return with_repeat(without_dependencies(PLAN), "brief", WEEKLY_UPDATE)


async def test_the_preview_shows_a_repeating_task_and_its_next_dates(async_client, people):
    team = uuid.uuid4()
    await template(async_client, "SITE", team, plan=repeating_plan())
    project = await project_of(async_client, team)

    preview = await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs/preview", json={"template_code": "SITE"}))

    brief = preview["milestones"][0]["tasks"][0]
    assert brief["repeat"]["rrule"] == "FREQ=WEEKLY;BYDAY=FR"
    assert [d[:10] for d in brief["next_dates"]] == ["2026-03-06"]  # the milestone is due on the 12th
    assert brief["repeat_ends_at"].startswith("2026-03-12T23:59:59")
    assert brief["start_at"].startswith("2026-03-06")
    assert brief["repeat_summary"]
    assert preview["milestones"][0]["tasks"][1]["repeat"] is None


async def test_installing_makes_a_rule_on_the_board_instead_of_a_task(async_client, db_session, sessions, people):
    team = uuid.uuid4()
    await template(async_client, "SITE", team, plan=repeating_plan())
    project = await project_of(async_client, team)

    plan = await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs", json={"template_code": "SITE"}), 201)

    assert "Write the brief" not in cards(plan)
    rules = (await ok(await async_client.get(f"{BASE}/recurring-task-rules", params={"subject_id": project["id"]})))["data"]
    [rule] = rules
    assert (rule["source"]["type"], rule["source"]["label"]) == ("delivery.template_task", "Site")
    assert rule["next_run_at"].startswith("2026-03-06")
    discovery = plan["milestones"][0]
    async with sessions() as session:
        stored = await session.get(RecurringTaskRule, uuid.UUID(rule["id"]))
    assert (str(stored.milestone_id), str(stored.board_column_id)) == (discovery["id"], discovery["columns"][0]["id"])
    assert stored.source_key.endswith(f":brief:{project['id']}")

    assert await recurring.run_due_rules(sessions, people, now=datetime(2026, 3, 6, 1, 0, tzinfo=timezone.utc)) == 1
    plan = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/plan"))
    # A rule's task carries its date in its title.
    assert [t["title"] for t in plan["milestones"][0]["columns"][0]["tasks"]][-1] == "Write the brief · 2026-03-06"


async def test_an_ongoing_project_s_repeat_runs_until_the_project_ends(async_client, people):
    team = uuid.uuid4()
    await template(async_client, "SMM", team, plan=repeating_plan(), kind="retainer")
    project = await project_of(async_client, team, work_unit_type_code="retainer", client_id=str(uuid.uuid4()))

    preview = await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs/preview", json={"template_code": "SMM"}))

    brief = preview["milestones"][0]["tasks"][0]
    assert ([d[:10] for d in brief["next_dates"]], brief["repeat_ends_at"]) == (["2026-03-06", "2026-03-13", "2026-03-20"], None)


async def test_the_head_may_change_a_repeat_make_it_one_time_or_skip_it(async_client, people):
    team = uuid.uuid4()
    plan = with_repeat(repeating_plan(), "pages", {"rrule": "FREQ=WEEKLY;BYDAY=MO"})
    await template(async_client, "SITE", team, plan=plan)
    project = await project_of(async_client, team)
    body = {
        "template_code": "SITE",
        "tasks": [
            {"key": "brief", "repeat": None},  # once instead
            {"key": "research", "repeat": {"rrule": "FREQ=WEEKLY;BYDAY=WE"}},  # repeats now
            {"key": "pages", "skip": True},
        ],
    }

    installed = await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs", json=body), 201)

    assert set(cards(installed)) == {"Write the brief"}
    rules = (await ok(await async_client.get(f"{BASE}/recurring-task-rules", params={"subject_id": project["id"]})))["data"]
    assert [r["blueprint"]["title"] for r in rules] == ["User research"]


async def test_a_repeat_with_no_dates_before_its_milestone_is_due_is_refused(async_client, people):
    team = uuid.uuid4()
    await template(async_client, "SITE", team, plan=repeating_plan())
    project = await project_of(async_client, team)
    body = {"template_code": "SITE", "tasks": [{"key": "brief", "repeat": {"rrule": "FREQ=YEARLY;BYMONTH=12"}}]}

    refused = await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs", json=body)

    assert refused.status_code == 422
    assert "no dates before it stops" in refused.text


async def test_a_month_names_the_template_task_each_rule_repeats(async_client, db_session, sessions, people):
    """A contract's inclusion ("12 posts") is counted by the rule of its template task (O4, Q-R18)."""
    from datetime import date
    from services.periods import sync_periods

    team = uuid.uuid4()
    await template(async_client, "SMM", team, plan=repeating_plan(), kind="retainer")
    project = await project_of(async_client, team, work_unit_type_code="retainer", client_id=str(uuid.uuid4()))
    await ok(await async_client.post(f"{BASE}/work-units/{project['id']}/template-installs", json={"template_code": "SMM"}), 201)
    from models.work_unit import WorkUnit
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(project["id"])).values(status="active"))
    await db_session.commit()
    await sync_periods(sessions, today=date.fromisoformat(project["planned_start"]))

    periods = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/periods"))
    [rule] = periods[0]["rules"]
    assert rule["task_key"] == "brief"


async def test_attach_project_period_workstream_and_retainer_statuses(async_client, db_session):
    from datetime import date
    from models.work_unit import WorkUnit, WorkUnitPeriod
    from services.periods import attach_project_period

    team = uuid.uuid4()
    retainer = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(team),
        planned_start="2026-10-01",
        planned_end=None,
        workstreams=[
            {"name": "Paid Social", "owning_unit_id": str(team), "manager_user_id": str(uuid.uuid4())},
        ],
    )
    retainer_id = uuid.UUID(retainer["id"])
    [stream_dto] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]
    stream_unit = await db_session.get(WorkUnit, uuid.UUID(stream_dto["id"]))
    assert stream_unit is not None

    oct_day = date(2026, 10, 5)
    nov_day = date(2026, 11, 5)
    # Planned retainer: opens nothing.
    assert await attach_project_period(db_session, stream_unit, oct_day, oct_day) is None

    # Active retainer: opens/reuses the parent retainer's period, never a workstream period.
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == retainer_id).values(status="active"))
    await db_session.commit()
    db_session.expire_all()
    stream_unit = await db_session.get(WorkUnit, uuid.UUID(stream_dto["id"]))
    oct_period = await attach_project_period(db_session, stream_unit, oct_day, oct_day)
    await db_session.commit()
    assert oct_period is not None and oct_period.work_unit_id == retainer_id
    stream_periods = (await db_session.scalars(select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == stream_unit.id))).all()
    assert stream_periods == []

    # On hold: joins already-open October, refuses to open November.
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == retainer_id).values(status="on_hold"))
    await db_session.commit()
    db_session.expire_all()
    stream_unit = await db_session.get(WorkUnit, uuid.UUID(stream_dto["id"]))
    assert (await attach_project_period(db_session, stream_unit, oct_day, oct_day)).id == oct_period.id
    assert await attach_project_period(db_session, stream_unit, nov_day, nov_day) is None


async def test_repeating_rule_on_retainer_workstream_uses_parent_retainer_period(async_client, db_session, sessions, people):
    from models.work_unit import WorkUnit, WorkUnitPeriod
    from tests.test_project_periods import TEAM

    await _template(db_session)
    retainer = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(TEAM),
        planned_start="2026-10-01",
        planned_end=None,
        workstreams=[
            {"name": "SEO Stream", "owning_unit_id": str(TEAM), "manager_user_id": str(uuid.uuid4())},
        ],
    )
    retainer_id = uuid.UUID(retainer["id"])
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == retainer_id).values(status="active"))
    await db_session.commit()

    [stream_dto] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]
    rule = await _rule(async_client, stream_dto)

    due_now = datetime.fromisoformat(rule["next_run_at"])
    made = await recurring.run_due_rules(sessions, people, now=due_now)
    assert made == 1

    db_session.expire_all()
    [task] = (await db_session.scalars(select(Task).where(Task.work_unit_id == uuid.UUID(stream_dto["id"])))).all()
    [retainer_period] = (await db_session.scalars(select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == retainer_id))).all()
    assert task.period_id == retainer_period.id
    assert (await db_session.scalars(select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == uuid.UUID(stream_dto["id"])))).all() == []
