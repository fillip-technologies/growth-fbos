"""
Months of ongoing projects (services/periods.py): a rule's task on an ongoing project belongs to the
month of its occurrence; the worker's scan opens this month and closes months that are over; a
closed month's open tasks are missed and carried over; completing needs no missed task.
"""
from datetime import date, datetime, timezone
import uuid

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.task import Task
from models.task_template import TaskTemplate
from models.work_unit import WorkUnit, WorkUnitPeriod
import services.recurring as recurring
from services.builtins import BUILTIN_TASK_TYPE_IDS
from services.periods import sync_periods
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import error_code
from tests.test_smoke import BASE, create_project, if_match, ok

pytestmark = pytest.mark.asyncio

TEAM = uuid.uuid4()
# 09:00 in India on the 1st and the 20th of each month.
TWICE_A_MONTH = "FREQ=MONTHLY;BYMONTHDAY=1,20;BYHOUR=9;BYMINUTE=0;BYSECOND=0"


def utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


@pytest.fixture
def sessions(test_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)


async def _template(db_session: AsyncSession) -> None:
    db_session.add(TaskTemplate(
        organization_id=TEST_ORG_ID, task_type_id=BUILTIN_TASK_TYPE_IDS["task"], code="POST",
        title_template="Instagram post",
    ))
    await db_session.commit()


async def _project(client, db_session: AsyncSession, *, ongoing: bool = True, start: str = "2026-10-15") -> dict:
    extra = {"work_unit_type_code": "retainer", "client_id": str(uuid.uuid4()), "planned_end": None} if ongoing else {}
    project = await create_project(client, planned_start=start, **extra)
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(project["id"])).values(status="active"))
    await db_session.commit()
    return project


async def _rule(client, project: dict) -> dict:
    body = {
        "template_code": "POST", "subject": {"type": "work.work_unit", "id": project["id"]},
        "owning_unit_id": str(TEAM), "rrule": TWICE_A_MONTH, "timezone": "Asia/Kolkata",
        "starts_at": "2026-10-01T00:00:00Z",
    }
    return await ok(await client.post(f"{BASE}/recurring-task-rules", json=body), 201)


async def _tasks(sessions) -> list[Task]:
    async with sessions() as session:
        return list((await session.execute(select(Task).where(Task.source == "recurring").order_by(Task.start_at))).scalars())


async def _periods(sessions, project: dict) -> list[WorkUnitPeriod]:
    async with sessions() as session:
        return list((await session.execute(
            select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == uuid.UUID(project["id"])).order_by(WorkUnitPeriod.month)
        )).scalars())


async def test_a_rule_task_on_an_ongoing_project_belongs_to_its_month(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session)
    await _rule(async_client, project)

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 1
    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 1, 4, 0)) == 1

    october, november = await _periods(sessions, project)
    first, second = await _tasks(sessions)
    assert (first.period_id, second.period_id) == (october.id, november.id)
    # The first month starts with the project; a month opened after it is over is closed at once.
    assert (october.month, october.starts_on, october.ends_on) == (date(2026, 10, 1), date(2026, 10, 15), date(2026, 10, 31))
    assert (november.starts_on, november.ends_on, november.status) == (date(2026, 11, 1), date(2026, 11, 30), "open")


async def test_tasks_of_a_normal_project_get_no_month(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session, ongoing=False)
    await _rule(async_client, project)

    assert await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0)) == 1

    assert (await _tasks(sessions))[0].period_id is None
    assert await _periods(sessions, project) == []


async def test_the_scan_opens_this_month_and_closes_months_that_are_over(async_client, db_session, sessions):
    running = await _project(async_client, db_session)
    not_started = await _project(async_client, db_session, start="2027-01-10")
    normal = await _project(async_client, db_session, ongoing=False)

    assert await sync_periods(sessions, today=date(2026, 11, 5)) == 1
    assert await sync_periods(sessions, today=date(2026, 11, 6)) == 0  # already open
    assert await sync_periods(sessions, today=date(2026, 12, 1)) == 1

    november, december = await _periods(sessions, running)
    assert (november.status, december.status) == ("closed", "open")
    assert november.closed_at is not None
    assert await _periods(sessions, not_started) == await _periods(sessions, normal) == []

    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(running["id"])).values(status="closed"))
    await db_session.commit()
    await sync_periods(sessions, today=date(2026, 12, 2))
    assert [p.status for p in await _periods(sessions, running)] == ["closed", "closed"]


async def test_open_tasks_of_a_closed_month_are_missed_and_carried_over(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session)
    await _rule(async_client, project)
    await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 1, 4, 0))
    await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 20, 4, 0))
    await recurring.run_due_rules(sessions, people, now=utc(2026, 12, 1, 4, 0))
    first_nov, second_nov, first_dec = await _tasks(sessions)
    await db_session.execute(update(Task).where(Task.id == first_nov.id).values(status="done"))
    await db_session.commit()
    await sync_periods(sessions, today=date(2026, 12, 2))

    december, november = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/periods"))

    assert (november["label"], november["status"]) == ("November 2026", "closed")
    assert november["tasks"] == {
        "total": 2, "done": 1, "cancelled": 0, "open": 0, "missed": 1, "carried_over": 0, "expected_total": 2,
    }
    assert {k: v for k, v in december["tasks"].items() if k != "expected_total"} == {
        "total": 1, "done": 0, "cancelled": 0, "open": 1, "missed": 0, "carried_over": 1,
    }
    # The missed task stays open, in its own month.
    async with sessions() as session:
        still = await session.get(Task, second_nov.id)
    assert (still.status != "done", still.period_id) == (True, uuid.UUID(november["id"]))


async def test_completing_an_ongoing_project_needs_no_missed_task_only(async_client, db_session, sessions, people):
    await _template(db_session)
    project = await _project(async_client, db_session)
    await ok(await async_client.post(
        f"{BASE}/work-units/{project['id']}/milestones", json={"code": "M1", "name": "Never done", "planned_date": "2027-01-31"}
    ), 201)
    await _rule(async_client, project)
    await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 20, 4, 0))
    await recurring.run_due_rules(sessions, people, now=utc(2026, 12, 1, 4, 0))
    await sync_periods(sessions, today=date(2026, 12, 2))
    project = await ok(await async_client.get(f"{BASE}/work-units/{project['id']}"))

    refused = await async_client.post(
        f"{BASE}/work-units/{project['id']}/status", json={"to_status": "completed", "reason": "Ended"}, headers=if_match(project)
    )
    assert refused.status_code == 409
    assert error_code(refused) == "WORK_UNIT_HAS_OPEN_ITEMS"

    november_task = (await _tasks(sessions))[0]
    await db_session.execute(update(Task).where(Task.id == november_task.id).values(status="cancelled"))
    await db_session.commit()
    # December's task is still open: that month isn't over, so it doesn't stop completing.
    completed = await ok(await async_client.post(
        f"{BASE}/work-units/{project['id']}/status", json={"to_status": "completed", "reason": "Ended"}, headers=if_match(project)
    ))
    assert completed["status"] == "completed"

    # Closing still needs every task finished, but not the unfinished milestone.
    still_open = await async_client.post(
        f"{BASE}/work-units/{project['id']}/status", json={"to_status": "closed", "reason": "Done"}, headers=if_match(completed)
    )
    assert still_open.status_code == 409
    await db_session.execute(update(Task).where(Task.work_unit_id == uuid.UUID(project["id"])).values(status="done"))
    await db_session.commit()
    closed = await ok(await async_client.post(
        f"{BASE}/work-units/{project['id']}/status", json={"to_status": "closed", "reason": "Done"}, headers=if_match(completed)
    ))
    assert closed["status"] == "closed"


async def test_a_normal_project_has_no_months(async_client, db_session):
    project = await _project(async_client, db_session, ongoing=False)
    assert await ok(await async_client.get(f"{BASE}/work-units/{project['id']}/periods")) == []


async def test_each_rule_shows_done_of_expected_for_the_month(async_client, db_session, sessions, people):
    from services.period_summary import list_periods

    await _template(db_session)
    project = await _project(async_client, db_session)
    rule = await _rule(async_client, project)
    await recurring.run_due_rules(sessions, people, now=utc(2026, 10, 20, 4, 0))  # October's only date (starts the 15th)
    await recurring.run_due_rules(sessions, people, now=utc(2026, 11, 1, 4, 0))
    october_task, november_task = await _tasks(sessions)
    await db_session.execute(update(Task).where(Task.id == november_task.id).values(status="done"))
    await db_session.commit()
    await sync_periods(sessions, today=date(2026, 11, 2))

    async with sessions() as session:
        work_unit = await session.get(WorkUnit, uuid.UUID(project["id"]))
        november, october = await list_periods(session, work_unit, 12, now=utc(2026, 11, 2, 0, 0))
        work_unit.status = "on_hold"
        on_hold, _ = await list_periods(session, work_unit, 12, now=utc(2026, 11, 2, 0, 0))

    # November: the 1st is done, the 20th is still to come.
    assert [(r.rule_id, r.title, r.done, r.made, r.expected) for r in november.rules] == [
        (uuid.UUID(rule["id"]), "Instagram post", 1, 1, 2)
    ]
    # October is over: expected is what was made.
    assert [(r.done, r.made, r.expected) for r in october.rules] == [(0, 1, 1)]
    assert [(r.made, r.expected) for r in on_hold.rules] == [(1, 1)]


async def test_one_month_of_the_ongoing_projects_of_some_contracts(async_client, db_session, sessions):
    """GET /work-units/months: the Retainers screen's delivery column (B6)."""
    contract, other_contract = uuid.uuid4(), uuid.uuid4()
    running = await _project(async_client, db_session)
    later = await _project(async_client, db_session, start="2027-01-10")
    normal = await _project(async_client, db_session, ongoing=False)
    elsewhere = await _project(async_client, db_session)
    for project, contract_id in ((running, contract), (later, contract), (normal, contract), (elsewhere, other_contract)):
        await db_session.execute(
            update(WorkUnit).where(WorkUnit.id == uuid.UUID(project["id"])).values(contract_id=contract_id)
        )
    await db_session.commit()
    await sync_periods(sessions, today=date(2026, 11, 5))

    res = await async_client.get(f"{BASE}/work-units/months", params={"month": "2026-11", "contract_id": str(contract)})
    rows = await ok(res)
    by_id = {row["work_unit_id"]: row for row in rows}
    assert set(by_id) == {running["id"], later["id"]}  # ongoing projects of that contract only
    assert by_id[running["id"]]["period"]["label"] == "November 2026"
    assert by_id[running["id"]]["contract_id"] == str(contract)
    assert by_id[later["id"]]["period"] is None  # not started that month

    bad = await async_client.get(f"{BASE}/work-units/months", params={"month": "2026-13", "contract_id": str(contract)})
    assert bad.status_code == 422


async def test_a_retainer_ending_stops_its_projects_and_repeating_work(async_client, db_session, sessions, monkeypatch):
    """PUT /internal/contracts/{id}/work-end (Revenue's "End retainer", B7)."""
    from config import settings
    from models.task_template import RecurringTaskRule

    monkeypatch.setattr(settings, "internal_service_token", "top-secret")
    await _template(db_session)
    contract = uuid.uuid4()
    project = await _project(async_client, db_session)
    other = await _project(async_client, db_session)
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(project["id"])).values(contract_id=contract))
    await db_session.commit()
    rule = await _rule(async_client, project)
    untouched = await _rule(async_client, other)

    path = f"{BASE}/internal/contracts/{contract}/work-end"
    body = {"organization_id": str(TEST_ORG_ID), "end_date": "2026-10-31"}
    assert (await async_client.put(path, json=body)).status_code == 403
    res = await async_client.put(path, json=body, headers={"X-FBOS-Internal-Token": "top-secret"})
    assert res.status_code == 200, res.text
    assert res.json()["project_ids"] == [project["id"]]

    async with sessions() as session:
        unit = await session.get(WorkUnit, uuid.UUID(project["id"]))
        assert unit.planned_end == date(2026, 10, 31)
        ended = await session.get(RecurringTaskRule, uuid.UUID(rule["id"]))
        assert ended.ends_at.replace(tzinfo=timezone.utc) == utc(2026, 10, 31, 23, 59, 59)
        kept = await session.get(RecurringTaskRule, uuid.UUID(untouched["id"]))
        assert kept.ends_at is None and kept.status == "active"


async def test_activating_retainer_opens_this_month_and_attaches_existing_tasks(async_client, db_session):
    from datetime import timedelta
    from tests.test_smoke import create_task

    today = date.today()
    future_day = today + timedelta(days=62)
    retainer = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(TEAM),
        planned_start=today.isoformat(),
        planned_end=None,
        workstreams=[
            {"name": "Content", "owning_unit_id": str(TEAM), "manager_user_id": str(uuid.uuid4())},
        ],
    )
    [stream] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]

    t_retainer = await create_task(
        async_client,
        subject={"type": "work.work_unit", "id": retainer["id"]},
        owning_unit_id=str(TEAM),
        title="Setup brief",
    )
    t_stream = await create_task(
        async_client,
        subject={"type": "work.work_unit", "id": stream["id"]},
        owning_unit_id=str(TEAM),
        title="Draft calendar",
    )
    t_future = await create_task(
        async_client,
        subject={"type": "work.work_unit", "id": retainer["id"]},
        owning_unit_id=str(TEAM),
        title="Future audit",
        start_at=datetime(future_day.year, future_day.month, future_day.day, 9, 0, tzinfo=timezone.utc).isoformat(),
    )

    # Planned retainer has no period yet and tasks start unperioded.
    assert await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/periods")) == []

    await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "active", "reason": "Start delivery"},
            headers=if_match(retainer),
        )
    )

    # Month opens immediately on activation without sync_periods, picking up current open tasks.
    [period] = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/periods"))
    assert period["status"] == "open"
    assert period["month"] == today.replace(day=1).isoformat()
    assert period["tasks"]["total"] == 2

    db_session.expire_all()
    pid = uuid.UUID(period["id"])
    assert (await db_session.get(Task, uuid.UUID(t_retainer["id"]))).period_id == pid
    assert (await db_session.get(Task, uuid.UUID(t_stream["id"]))).period_id == pid
    assert (await db_session.get(Task, uuid.UUID(t_future["id"]))).period_id is None


async def test_manual_and_workstream_tasks_and_on_hold_month_behaviour(async_client, db_session, sessions):
    from tests.test_smoke import create_task

    today = date.today()
    retainer = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(TEAM),
        planned_start="2026-10-01",
        planned_end=None,
        workstreams=[
            {"name": "Social", "owning_unit_id": str(TEAM), "manager_user_id": str(uuid.uuid4())},
        ],
    )
    retainer = await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "active", "reason": "Start"},
            headers=if_match(retainer),
        )
    )
    [period] = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/periods"))
    pid = uuid.UUID(period["id"])
    [stream] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]

    # Manual tasks on an active retainer or its workstream attach immediately to this open month.
    t_direct = await create_task(async_client, subject={"type": "work.work_unit", "id": retainer["id"]}, owning_unit_id=str(TEAM))
    t_stream = await create_task(async_client, subject={"type": "work.work_unit", "id": stream["id"]}, owning_unit_id=str(TEAM))
    assert (await db_session.get(Task, uuid.UUID(t_direct["id"]))).period_id == pid
    assert (await db_session.get(Task, uuid.UUID(t_stream["id"]))).period_id == pid

    # Put on_hold while current month is open: another task this month still joins that open month.
    retainer = await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "on_hold", "reason": "Client pause"},
            headers=if_match(retainer),
        )
    )
    t_paused_open = await create_task(async_client, subject={"type": "work.work_unit", "id": retainer["id"]}, owning_unit_id=str(TEAM))
    assert (await db_session.get(Task, uuid.UUID(t_paused_open["id"]))).period_id == pid

    # Cross into next month while paused: previous month closes, 0 new months open.
    next_month = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 5)
    assert await sync_periods(sessions, today=next_month) == 0
    periods = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/periods"))
    assert [p["status"] for p in periods] == ["closed"]

    # Manual task created when no month is open gets period_id=None, then attaches when reactivated.
    t_unperioded = await create_task(
        async_client,
        subject={"type": "work.work_unit", "id": retainer["id"]},
        owning_unit_id=str(TEAM),
        start_at=datetime(today.year, today.month, min(today.day, 28), 9, 0, tzinfo=timezone.utc).isoformat(),
    )
    # Remove period association that matched today's closed month? No: today's month is now closed, so on_hold didn't join it!
    assert (await db_session.get(Task, uuid.UUID(t_unperioded["id"]))).period_id is None

    # Re-open today's month on reactivation if missing, or test reactivation on a fresh paused-across-month project.
    paused_cross = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(TEAM),
        planned_start="2026-10-01",
        planned_end=None,
    )
    paused_cross = await ok(
        await async_client.post(
            f"{BASE}/work-units/{paused_cross['id']}/status",
            json={"to_status": "on_hold", "reason": "Paused before start"},
            headers=if_match(paused_cross),
        )
    )
    t_wait = await create_task(async_client, subject={"type": "work.work_unit", "id": paused_cross["id"]}, owning_unit_id=str(TEAM))
    assert (await db_session.get(Task, uuid.UUID(t_wait["id"]))).period_id is None
    assert await ok(await async_client.get(f"{BASE}/work-units/{paused_cross['id']}/periods")) == []

    await ok(
        await async_client.post(
            f"{BASE}/work-units/{paused_cross['id']}/status",
            json={"to_status": "active", "reason": "Resume"},
            headers=if_match(paused_cross),
        )
    )
    [resumed_period] = await ok(await async_client.get(f"{BASE}/work-units/{paused_cross['id']}/periods"))
    db_session.expire_all()
    assert (await db_session.get(Task, uuid.UUID(t_wait["id"]))).period_id == uuid.UUID(resumed_period["id"])


async def test_period_delivery_status_and_expected_total(async_client, db_session, sessions, monkeypatch):
    from calendar import monthrange
    import services.periods as periods_module
    from tests.test_smoke import create_task

    class _FifthOfOctober(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 10, 5)

    # The manual task below must land in October, so October has to be "this month" when it is made.
    monkeypatch.setattr(periods_module, "date", _FifthOfOctober)
    await _template(db_session)
    # Schedule rule with remaining future dates inside the current month when possible, or explicit October dates via _rule + now check.
    retainer = await _project(async_client, db_session, ongoing=True, start="2026-10-01")
    await _rule(async_client, retainer)
    await sync_periods(sessions, today=date(2026, 10, 5))

    # Add a manual task in October so expected_total combines manual + scheduled remaining dates.
    await create_task(
        async_client,
        subject={"type": "work.work_unit", "id": retainer["id"]},
        owning_unit_id=str(TEAM),
        start_at="2026-10-06T09:00:00Z",
    )

    from services.period_summary import list_periods

    oct_now = utc(2026, 10, 5, 12, 0)
    wu = await db_session.get(WorkUnit, uuid.UUID(retainer["id"]))
    [p_active] = await list_periods(db_session, wu, limit=5, now=oct_now)
    assert p_active.delivery_status == "in_progress"
    assert p_active.tasks.total == 1
    assert p_active.tasks.expected_total == 3  # 1 manual + 2 scheduled rule dates in October (Oct 1, Oct 20)

    # Put on_hold: open period reports paused delivery_status (and remaining rule runs stop adding expected tasks).
    wu.status = "on_hold"
    await db_session.commit()
    [p_paused] = await list_periods(db_session, wu, limit=5, now=oct_now)
    assert p_paused.delivery_status == "paused"
    assert p_paused.tasks.expected_total == 1

    # Close October with open task remaining -> incomplete; finish task -> completed.
    assert await sync_periods(sessions, today=date(2026, 11, 2)) == 0
    db_session.expire_all()
    wu = await db_session.get(WorkUnit, uuid.UUID(retainer["id"]))
    [p_closed_open] = await list_periods(db_session, wu, limit=5, now=utc(2026, 11, 2, 12, 0))
    assert (p_closed_open.status, p_closed_open.tasks.missed, p_closed_open.delivery_status) == ("closed", 1, "incomplete")

    await db_session.execute(
        update(Task).where(Task.period_id == p_closed_open.id).values(status="done")
    )
    await db_session.commit()
    [p_closed_done] = await list_periods(db_session, wu, limit=5, now=utc(2026, 11, 2, 12, 0))
    assert (p_closed_done.status, p_closed_done.tasks.missed, p_closed_done.delivery_status) == ("closed", 0, "completed")
    assert monthrange(2026, 10)[1] == 31


def _shift_month(day: date, months: int) -> date:
    """The 10th of the month `months` away from `day`'s month."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 10)


async def _active_retainer(async_client, **overrides) -> dict:
    retainer = await create_project(
        async_client,
        work_unit_type_code="retainer",
        client_id=str(uuid.uuid4()),
        owning_unit_id=str(TEAM),
        planned_start="2026-01-01",
        planned_end=None,
        **overrides,
    )
    return await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "active", "reason": "Start"},
            headers=if_match(retainer),
        )
    )


def _at(day: date) -> str:
    return datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc).isoformat()


async def test_a_manual_task_never_opens_a_month_that_is_over_or_ahead(async_client, db_session, sessions):
    from tests.test_smoke import create_task

    today = date.today()
    retainer = await _active_retainer(async_client)
    subject = {"type": "work.work_unit", "id": retainer["id"]}
    [this_month] = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/periods"))

    # Due last month: still to do now, so it joins this month; no closed month with a missed task appears.
    late = await create_task(async_client, subject=subject, owning_unit_id=str(TEAM), due_at=_at(_shift_month(today, -1)))
    assert (await db_session.get(Task, uuid.UUID(late["id"]))).period_id == uuid.UUID(this_month["id"])
    # Due in a later month: no month yet, and that month is not opened ahead of time.
    ahead = await create_task(async_client, subject=subject, owning_unit_id=str(TEAM), due_at=_at(_shift_month(today, 2)))
    assert (await db_session.get(Task, uuid.UUID(ahead["id"]))).period_id is None
    periods = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/periods"))
    assert [p["id"] for p in periods] == [this_month["id"]]

    # Nothing is missed from a month that is over, so the retainer can end.
    await ok(
        await async_client.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "completed", "reason": "End"},
            headers=if_match(retainer),
        )
    )


async def test_a_task_waiting_for_its_month_joins_it_when_the_month_opens(async_client, db_session, sessions):
    from tests.test_smoke import create_task

    today = date.today()
    retainer = await _active_retainer(async_client)
    subject = {"type": "work.work_unit", "id": retainer["id"]}
    next_month = _shift_month(today, 1)
    month_after = _shift_month(today, 2)
    soon = await create_task(async_client, subject=subject, owning_unit_id=str(TEAM), start_at=_at(next_month))
    later = await create_task(async_client, subject=subject, owning_unit_id=str(TEAM), start_at=_at(month_after))

    assert await sync_periods(sessions, today=next_month) == 1
    db_session.expire_all()
    opened = await db_session.scalar(
        select(WorkUnitPeriod).where(
            WorkUnitPeriod.work_unit_id == uuid.UUID(retainer["id"]),
            WorkUnitPeriod.month == next_month.replace(day=1),
        )
    )
    assert (await db_session.get(Task, uuid.UUID(soon["id"]))).period_id == opened.id
    assert (await db_session.get(Task, uuid.UUID(later["id"]))).period_id is None


async def test_the_scan_opens_no_month_on_a_workstream(async_client, db_session, sessions):
    today = date.today()
    retainer = await _active_retainer(
        async_client,
        workstreams=[{"name": "Social", "owning_unit_id": str(TEAM), "manager_user_id": str(uuid.uuid4())}],
    )
    [stream] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]
    assert stream["ongoing"] is True  # a retainer's workstream is a retainer-type project too
    if stream["status"] != "active":
        await ok(
            await async_client.post(
                f"{BASE}/work-units/{stream['id']}/status",
                json={"to_status": "active", "reason": "Start"},
                headers=if_match(stream),
            )
        )

    await sync_periods(sessions, today=_shift_month(today, 1))
    db_session.expire_all()
    stream_periods = (
        await db_session.scalars(select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == uuid.UUID(stream["id"])))
    ).all()
    assert stream_periods == []


async def test_a_workstream_summary_counts_only_its_own_tasks_this_month(async_client, db_session, sessions):
    from tests.test_smoke import create_task

    retainer = await _active_retainer(
        async_client,
        workstreams=[{"name": "Social", "owning_unit_id": str(TEAM), "manager_user_id": str(uuid.uuid4())}],
    )
    [stream] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]
    on_retainer = {"type": "work.work_unit", "id": retainer["id"]}
    on_stream = {"type": "work.work_unit", "id": stream["id"]}
    stream_done = await create_task(async_client, subject=on_stream, owning_unit_id=str(TEAM))
    await create_task(async_client, subject=on_stream, owning_unit_id=str(TEAM))
    for _ in range(2):
        await create_task(async_client, subject=on_retainer, owning_unit_id=str(TEAM))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(stream_done["id"])).values(status="done"))
    await db_session.commit()

    summary = await ok(await async_client.get(f"{BASE}/work-units/{stream['id']}/summary"))
    tasks = summary["current_period"]["tasks"]
    assert (tasks["total"], tasks["done"]) == (2, 1)
    assert sum(summary["current_month_tasks_by_status"].values()) == 2
    # The same number the project lists show for this workstream (one formula everywhere).
    [listed] = (await ok(await async_client.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]
    assert round(listed["progress_pct"]) == 50

    retainer_summary = await ok(await async_client.get(f"{BASE}/work-units/{retainer['id']}/summary"))
    assert retainer_summary["current_period"]["tasks"]["total"] == 4
