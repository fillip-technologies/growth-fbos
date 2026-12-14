"""Ongoing projects (a type of category "retainer"): no due date, never late."""
from datetime import date, timedelta
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from models.work_unit import WorkUnit
from services import stats
from services.business_summary import delivery_summary
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_project, if_match, ok

pytestmark = pytest.mark.asyncio

TODAY = date(2026, 11, 18)


async def _retainer(client, **overrides) -> dict:
    body = {"work_unit_type_code": "retainer", "client_id": str(uuid.uuid4()), "planned_end": None, **overrides}
    return await create_project(client, **body)


async def test_an_ongoing_project_needs_no_due_date(act_as):
    admin = act_as(ADMIN)

    project = await _retainer(admin)

    assert project["planned_end"] is None
    assert project["ongoing"] is True
    assert project["type"]["category"] == "retainer"


async def test_a_company_type_of_category_retainer_is_ongoing_too(act_as):
    admin = act_as(ADMIN)
    await ok(
        await admin.post(
            f"{BASE}/work-unit-types",
            json={"code": "smm_retainer", "name": "SMM retainer", "category": "retainer", "requires_client": True},
        ),
        201,
    )

    project = await create_project(admin, work_unit_type_code="smm_retainer", client_id=str(uuid.uuid4()), planned_end=None)

    assert (project["planned_end"], project["ongoing"]) == (None, True)


async def test_a_normal_project_still_needs_a_due_date(act_as):
    admin = act_as(ADMIN)

    res = await admin.post(
        f"{BASE}/work-units",
        json={
            "work_unit_type_code": "internal",
            "name": "Website refresh",
            "owning_unit_id": str(uuid.uuid4()),
            "manager_user_id": str(uuid.uuid4()),
            "planned_start": TODAY.isoformat(),
        },
    )

    assert res.status_code == 422
    assert "planned_end" in res.text
    project = await create_project(admin)
    assert project["ongoing"] is False


async def test_due_date_can_be_cleared_on_an_ongoing_project_only(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    retainer = await _retainer(admin, planned_end=(TODAY + timedelta(days=30)).isoformat())
    normal = await create_project(admin)
    # Running already: changing a due date would need a change request, clearing one doesn't.
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(retainer["id"])).values(status="active"))
    await db_session.commit()
    retainer = await ok(await admin.get(f"{BASE}/work-units/{retainer['id']}"))

    cleared = await ok(
        await admin.patch(f"{BASE}/work-units/{retainer['id']}", json={"planned_end": None}, headers=if_match(retainer))
    )
    refused = await admin.patch(f"{BASE}/work-units/{normal['id']}", json={"planned_end": None}, headers=if_match(normal))

    assert cleared["planned_end"] is None
    assert refused.status_code == 422


async def test_an_ongoing_project_with_an_old_due_date_is_never_late(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    retainer = await _retainer(admin, planned_end=(TODAY - timedelta(days=40)).isoformat())
    overdue = await create_project(admin)
    for project in (retainer, overdue):
        await db_session.execute(
            update(WorkUnit)
            .where(WorkUnit.id == uuid.UUID(project["id"]))
            .values(status="active", health="green", planned_end=TODAY - timedelta(days=3))
        )
    await db_session.commit()

    project_stats = await stats.project_stats(db_session, TEST_ORG_ID, view=None, today=TODAY)
    summary = await delivery_summary(db_session, TEST_ORG_ID, TODAY, TODAY, today=TODAY)

    assert project_stats.late == 1
    assert [p.id for p in project_stats.needs_attention] == [uuid.UUID(overdue["id"])]
    assert sum(u.late for u in project_stats.units) == 1
    assert (summary.projects.running, summary.projects.late, summary.projects.at_risk) == (2, 1, 1)


async def test_retainer_summary_and_monthly_progress_consistency(act_as, db_session: AsyncSession):
    from calendar import monthrange
    from datetime import datetime, timezone
    from sqlalchemy import select
    from models.task import Task
    from models.work_unit import WorkUnitPeriod
    from services.work_units import progress_pct
    from tests.test_smoke import create_task

    admin = act_as(ADMIN)
    real_today = date.today()
    first_of_this_month = real_today.replace(day=1)
    prev_last = first_of_this_month - timedelta(days=1)
    prev_first = prev_last.replace(day=1)
    this_last = first_of_this_month.replace(day=monthrange(real_today.year, real_today.month)[1])
    team_id = uuid.uuid4()

    retainer = await _retainer(
        admin,
        owning_unit_id=str(team_id),
        planned_start=prev_first.isoformat(),
        workstreams=[
            {"name": "Social Media", "owning_unit_id": str(team_id), "manager_user_id": str(uuid.uuid4())},
        ],
    )
    retainer_id = uuid.UUID(retainer["id"])
    retainer = await ok(
        await admin.post(
            f"{BASE}/work-units/{retainer['id']}/status",
            json={"to_status": "active", "reason": "Go live"},
            headers=if_match(retainer),
        )
    )
    [stream] = (await ok(await admin.get(f"{BASE}/work-units", params={"parent_id": retainer["id"]})))["data"]
    stream_id = uuid.UUID(stream["id"])

    # Closed previous month (100% done: 2/2) should not inflate this month.
    prev_period = WorkUnitPeriod(
        organization_id=TEST_ORG_ID,
        work_unit_id=retainer_id,
        month=prev_first,
        starts_on=prev_first,
        ends_on=prev_last,
        status="closed",
        closed_at=datetime.now(timezone.utc),
    )
    db_session.add(prev_period)
    await db_session.flush()
    prev_t1 = await create_task(admin, subject={"type": "work.work_unit", "id": retainer["id"]}, owning_unit_id=str(team_id))
    prev_t2 = await create_task(admin, subject={"type": "work.work_unit", "id": retainer["id"]}, owning_unit_id=str(team_id))
    await db_session.execute(
        update(Task)
        .where(Task.id.in_([uuid.UUID(prev_t1["id"]), uuid.UUID(prev_t2["id"])]))
        .values(period_id=prev_period.id, status="done")
    )

    # Current month (activated above): 1 done on retainer + 1 open on workstream + 1 cancelled = 50%.
    cur_t_done = await create_task(admin, subject={"type": "work.work_unit", "id": retainer["id"]}, owning_unit_id=str(team_id))
    cur_t_open = await create_task(admin, subject={"type": "work.work_unit", "id": stream["id"]}, owning_unit_id=str(team_id))
    cur_t_cancel = await create_task(admin, subject={"type": "work.work_unit", "id": retainer["id"]}, owning_unit_id=str(team_id))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(cur_t_done["id"])).values(status="done"))
    await db_session.execute(update(Task).where(Task.id == uuid.UUID(cur_t_cancel["id"])).values(status="cancelled"))
    await db_session.commit()

    # Check detail, list, stats, workstream, and summary all agree on 50.0% / current month.
    fetched = await ok(await admin.get(f"{BASE}/work-units/{retainer['id']}"))
    assert fetched["progress_pct"] == 50.0
    listed = (await ok(await admin.get(f"{BASE}/work-units", params={"top_level": "true"})))["data"]
    assert next(p for p in listed if p["id"] == retainer["id"])["progress_pct"] == 50.0
    fetched_stream = await ok(await admin.get(f"{BASE}/work-units/{stream['id']}"))
    assert fetched_stream["progress_pct"] == 0.0  # 0/1 in current month on workstream

    summary = await ok(await admin.get(f"{BASE}/work-units/{retainer['id']}/summary"))
    cp = summary["current_period"]
    assert cp is not None
    assert (cp["month"], cp["delivery_status"]) == (first_of_this_month.isoformat(), "in_progress")
    assert (cp["tasks"]["total"], cp["tasks"]["done"], cp["tasks"]["cancelled"], cp["tasks"]["expected_total"]) == (3, 1, 1, 2)
    assert summary["current_month_tasks_by_status"] == {"done": 1, "open": 1, "cancelled": 1}

    project_stats = await ok(await admin.get(f"{BASE}/work-units/stats"))
    ref = next(p for p in project_stats["running_projects"] if p["id"] == retainer["id"])
    assert (ref["ongoing"], ref["progress_pct"]) == (True, 50.0)

    # Check deterministic SQL `progress_pct(today=...)` around month changeover (1st before sync_periods vs after):
    # On prev_last (still in previous month), progress reflects previous month (100.0%).
    pct_prev = await db_session.scalar(select(progress_pct(today=prev_last)).where(WorkUnit.id == retainer_id))
    assert float(pct_prev) == 100.0
    # Wait: remove current month and verify on TODAY (if TODAY > prev_last) latest month fallback gives 100.0% instead of 0%.
    await db_session.execute(update(Task).where(Task.period_id != prev_period.id, Task.work_unit_id.in_([retainer_id, stream_id])).values(period_id=None))
    cur_p = await db_session.scalar(select(WorkUnitPeriod).where(WorkUnitPeriod.work_unit_id == retainer_id, WorkUnitPeriod.month == first_of_this_month))
    if cur_p is not None:
        await db_session.delete(cur_p)
    await db_session.commit()
    pct_before_sync = await db_session.scalar(select(progress_pct(today=real_today)).where(WorkUnit.id == retainer_id))
    assert float(pct_before_sync) == 100.0  # latest by month DESC, not a blank 0%

    # Regression check: fixed project keeps all-time direct-only `tasks_by_status` (no workstreams, no current_period).
    fixed = await create_project(
        admin,
        workstreams=[{"name": "Sub", "owning_unit_id": str(team_id), "manager_user_id": str(uuid.uuid4())}],
    )
    [fixed_sub] = (await ok(await admin.get(f"{BASE}/work-units", params={"parent_id": fixed["id"]})))["data"]
    await create_task(admin, subject={"type": "work.work_unit", "id": fixed["id"]}, owning_unit_id=str(team_id))
    await create_task(admin, subject={"type": "work.work_unit", "id": fixed_sub["id"]}, owning_unit_id=str(team_id))
    fixed_summary = await ok(await admin.get(f"{BASE}/work-units/{fixed['id']}/summary"))
    assert fixed_summary["current_period"] is None
    assert fixed_summary["current_month_tasks_by_status"] == {}
    assert fixed_summary["tasks_by_status"] == {"open": 1}
    assert this_last >= first_of_this_month
