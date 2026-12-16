"""GET /summaries/delivery: running and at-risk projects, and costs by category, for one organization."""
from datetime import date
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from models.financial import CostEntry
from models.work_unit import WorkUnit
import permissions
from services.business_summary import delivery_summary
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_project

pytestmark = pytest.mark.asyncio

TODAY = date(2026, 11, 18)


async def _project(admin, session: AsyncSession, **values) -> uuid.UUID:
    project_id = uuid.UUID((await create_project(admin))["id"])
    await session.execute(update(WorkUnit).where(WorkUnit.id == project_id).values(**values))
    await session.commit()
    return project_id


def _cost(work_unit_id: uuid.UUID, category: str, amount: float, day: date) -> CostEntry:
    return CostEntry(work_unit_id=work_unit_id, category=category, amount=amount, occurred_on=day, source_type="manual")


async def test_summary_counts_running_and_at_risk_projects_and_sums_costs(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    healthy = await _project(admin, db_session, status="active", health="green", planned_end=date(2027, 1, 1))
    amber = await _project(admin, db_session, status="active", health="amber")
    await _project(admin, db_session, status="on_hold", health="green", planned_end=date(2026, 11, 1))  # late
    await _project(admin, db_session, status="completed", health="red")  # not running

    db_session.add_all([
        _cost(healthy, "subcontract", 30_000, date(2026, 11, 5)),
        _cost(healthy, "labour", 10_000, date(2026, 10, 20)),
        _cost(amber, "subcontract", 5_000, date(2026, 11, 10)),
        _cost(amber, "labour", 2_000, date(2026, 9, 15)),  # the previous period
    ])
    elsewhere = await _project(admin, db_session, status="active", health="red", organization_id=uuid.uuid4())
    db_session.add(_cost(elsewhere, "subcontract", 99_999, date(2026, 11, 5)))
    await db_session.commit()

    summary = await delivery_summary(db_session, TEST_ORG_ID, date(2026, 10, 1), date(2026, 11, 30), today=TODAY)

    assert (summary.projects.running, summary.projects.at_risk, summary.projects.late) == (3, 2, 1)
    assert summary.costs == 45_000
    assert summary.costs_previous == 2_000
    assert [(c.category, c.amount) for c in summary.costs_by_category] == [("subcontract", 35_000), ("labour", 10_000)]


async def test_summary_refuses_a_backwards_period(act_as):
    admin = act_as(ADMIN)
    res = await admin.get(f"{BASE}/summaries/delivery?from=2026-11-30&to=2026-11-01")
    assert res.status_code == 422


async def test_summary_route_answers_with_its_permission(act_as):
    admin = act_as(ADMIN)
    res = await admin.get(f"{BASE}/summaries/delivery?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200
    assert permissions.SUMMARY_READ == "delivery.summary.read"


async def test_partner_work_sums_subcontract_costs_per_associate(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    associate = uuid.uuid4()
    first = await _project(admin, db_session, status="active", partner_organization_id=associate)
    second = await _project(admin, db_session, status="completed", partner_organization_id=associate)
    await _project(admin, db_session, status="active")  # our own work
    db_session.add_all([
        _cost(first, "subcontract", 40_000, date(2026, 11, 5)),
        _cost(second, "subcontract", 10_000, date(2026, 11, 6)),
        _cost(first, "labour", 9_999, date(2026, 11, 5)),  # not what we paid the associate
        _cost(first, "subcontract", 7_777, date(2026, 8, 1)),  # outside the period
    ])
    await db_session.commit()

    summary = await delivery_summary(db_session, TEST_ORG_ID, date(2026, 10, 1), date(2026, 11, 30), today=TODAY)

    [partner] = summary.partners
    assert partner.organization_id == associate
    assert (partner.projects, partner.running, partner.subcontract_costs) == (2, 1, 50_000)
    assert set(partner.work_unit_ids) == {first, second}


async def test_a_project_can_name_an_associate_but_not_its_own_company(act_as):
    admin = act_as(ADMIN)
    project = await create_project(admin)
    associate = str(uuid.uuid4())
    res = await admin.patch(f"{BASE}/work-units/{project['id']}", json={"partner_organization_id": associate},
                            headers={"If-Match": f'"{project["version"]}"'})
    assert res.status_code == 200, res.text
    assert res.json()["partner_organization_id"] == associate
    own = await admin.patch(f"{BASE}/work-units/{project['id']}", json={"partner_organization_id": str(TEST_ORG_ID)},
                            headers={"If-Match": f'"{res.json()["version"]}"'})
    assert own.status_code == 422
    cleared = await admin.patch(f"{BASE}/work-units/{project['id']}", json={"partner_organization_id": None},
                                headers={"If-Match": f'"{res.json()["version"]}"'})
    assert cleared.status_code == 200 and cleared.json()["partner_organization_id"] is None


async def test_running_projects_are_counted_per_customer(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    acme, globex = uuid.uuid4(), uuid.uuid4()
    await _project(admin, db_session, status="active", client_id=acme)
    await _project(admin, db_session, status="on_hold", client_id=acme)
    await _project(admin, db_session, status="active", client_id=globex)
    await _project(admin, db_session, status="active", client_id=None)
    await _project(admin, db_session, status="completed", client_id=globex)  # not running

    summary = await delivery_summary(db_session, TEST_ORG_ID, date(2026, 11, 1), date(2026, 11, 30), today=TODAY)

    assert {row.client_id: row.count for row in summary.running_by_client} == {acme: 2, globex: 1, None: 1}


async def test_workload_names_users_with_open_tasks_or_running_projects(act_as, db_session: AsyncSession):
    from models.task import Task
    from models.task_template import TaskType
    from models.work_unit import WorkUnitMember
    from services.business_summary import workload

    admin = act_as(ADMIN)
    running = await _project(admin, db_session, status="active")
    finished = await _project(admin, db_session, status="completed")
    member, manager, tasked, idle, past_member, finished_member = (uuid.uuid4() for _ in range(6))
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == running).values(manager_user_id=manager))
    db_session.add_all([
        WorkUnitMember(work_unit_id=running, user_id=member, member_role="dev", valid_from=date(2026, 1, 1)),
        WorkUnitMember(work_unit_id=running, user_id=past_member, member_role="dev", valid_from=date(2026, 1, 1), valid_to=date(2026, 6, 30)),
        WorkUnitMember(work_unit_id=finished, user_id=finished_member, member_role="dev", valid_from=date(2026, 1, 1)),
    ])
    task_type = TaskType(organization_id=TEST_ORG_ID, code="type-w", name="Task", category="general")
    db_session.add(task_type)
    await db_session.flush()
    for assignee, status in [(tasked, "in_progress"), (idle, "completed")]:
        db_session.add(Task(organization_id=TEST_ORG_ID, code=f"TSK-{uuid.uuid4().hex[:8]}", title="t", task_type_id=task_type.id,
                            status=status, priority="p3", owning_unit_id=uuid.uuid4(), created_by=uuid.uuid4(),
                            assignee_user_id=assignee))
    await db_session.commit()

    result = await workload(db_session, TEST_ORG_ID, [member, manager, tasked, idle, past_member, finished_member], today=TODAY)

    assert set(result.working_user_ids) == {member, manager, tasked}
    assert result.running_projects == 1


async def test_workload_route_needs_the_internal_token(act_as, monkeypatch):
    from config import settings

    client = act_as(ADMIN)
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    body = {"organization_id": str(TEST_ORG_ID), "user_ids": [str(uuid.uuid4())]}
    path = "/api/delivery/v1/internal/users/workload"
    assert (await client.post(path, json=body)).status_code == 403
    res = await client.post(path, json=body, headers={"X-FBOS-Internal-Token": "s3cret"})
    assert res.status_code == 200, res.text
    assert res.json() == {"working_user_ids": [], "running_projects": 0}


async def test_summary_groups_tasks_by_top_level_department(act_as, db_session: AsyncSession, people):
    from datetime import datetime, timedelta, timezone
    from models.task import Task
    from tests.test_smoke import create_task, ok

    admin = act_as(ADMIN)
    branch = people.add_unit("HQ", unit_type="branch")
    eng = people.add_unit("Engineering", parent_id=branch, unit_type="department")
    sub_dept = people.add_unit("Platform", parent_id=eng, unit_type="department")
    backend = people.add_unit("Backend", parent_id=sub_dept, unit_type="team")
    sales = people.add_unit("Sales", parent_id=branch, unit_type="department")

    await ok(await admin.post(
        f"{BASE}/task-types",
        json={"code": "dept_sla", "name": "Dept SLA", "resolution_sla_minutes": {"p3": 120}},
    ), 201)

    now = datetime.now(timezone.utc)
    # 1. Open, overdue and breached task under nested Platform -> Backend: rolls up to top-level Engineering.
    t_eng_open = await create_task(admin, task_type_code="dept_sla", owning_unit_id=str(backend))
    await db_session.execute(
        update(Task).where(Task.id == uuid.UUID(t_eng_open["id"])).values(
            created_at=now - timedelta(hours=5),
            due_at=now - timedelta(hours=1),
        )
    )
    # 2. Finished in period on Engineering directly, met SLA (60 min < 120).
    t_eng_done = await create_task(admin, task_type_code="dept_sla", owning_unit_id=str(eng))
    await db_session.execute(
        update(Task).where(Task.id == uuid.UUID(t_eng_done["id"])).values(
            status="done",
            created_at=now - timedelta(hours=2),
            completed_at=now - timedelta(hours=1),
        )
    )
    # 3. Finished in period on Sales, missed SLA (300 min > 120).
    t_sales_done = await create_task(admin, task_type_code="dept_sla", owning_unit_id=str(sales))
    await db_session.execute(
        update(Task).where(Task.id == uuid.UUID(t_sales_done["id"])).values(
            status="done",
            created_at=now - timedelta(hours=6),
            completed_at=now - timedelta(hours=1),
        )
    )
    # 4. Branch-only task (not inside any department): excluded from department rows.
    await create_task(admin, task_type_code="dept_sla", owning_unit_id=str(branch))
    await db_session.commit()

    period_from = (now.date() - timedelta(days=5)).isoformat()
    period_to = now.date().isoformat()
    pub = await ok(await admin.get(f"{BASE}/summaries/delivery", params={"from": period_from, "to": period_to, "departments": "true"}))
    internal = await ok(
        await admin.get(
            f"{BASE}/internal/summaries/delivery",
            params={"organization_id": str(TEST_ORG_ID), "from": period_from, "to": period_to, "departments": "true"},
        )
    )
    for body in (pub, internal):
        assert len(body["departments"]) == 2
        by_id = {d["unit_id"]: d for d in body["departments"]}
        assert by_id[str(eng)] == {
            "unit_id": str(eng),
            "name": "Engineering",
            "open": 1,
            "overdue": 1,
            "finished": 1,
            "met_pct": 100.0,
            "open_over_limit": 1,
        }
        assert by_id[str(sales)] == {
            "unit_id": str(sales),
            "name": "Sales",
            "open": 0,
            "overdue": 0,
            "finished": 1,
            "met_pct": 0.0,
            "open_over_limit": 0,
        }
        assert str(sub_dept) not in by_id
        assert str(branch) not in by_id

    # Identity unavailable -> `departments` is null, rest of summary still succeeds.
    people.units_unavailable = True
    degraded = await ok(await admin.get(f"{BASE}/summaries/delivery", params={"from": period_from, "to": period_to, "departments": "true"}))
    assert degraded["departments"] is None
    assert "projects" in degraded
    assert degraded["departments_truncated"] is False


async def test_departments_only_when_asked_and_long_periods_still_work(act_as, people):
    admin = act_as(ADMIN)
    eng = people.add_unit("Engineering", unit_type="department")
    from tests.test_smoke import create_task, ok

    await create_task(admin, owning_unit_id=str(eng))
    plain = await ok(await admin.get(f"{BASE}/summaries/delivery", params={"from": "2026-01-01", "to": "2026-12-31"}))
    assert plain["departments"] is None
    # Three years: more than the time-limit summary takes, still one summary with departments.
    long = await ok(
        await admin.get(f"{BASE}/summaries/delivery", params={"from": "2024-01-02", "to": "2026-12-31", "departments": "true"})
    )
    assert [d["name"] for d in long["departments"]] == ["Engineering"]
    assert long["departments"][0]["open"] == 1


async def test_department_counts_are_exact_past_the_scan_cap(act_as, people, monkeypatch):
    from services import time_limit_stats
    from tests.test_smoke import create_task, ok

    admin = act_as(ADMIN)
    eng = people.add_unit("Engineering", unit_type="department")
    for _ in range(3):
        await create_task(admin, owning_unit_id=str(eng))
    monkeypatch.setattr(time_limit_stats, "SCAN_LIMIT", 2)
    today = date.today().isoformat()
    body = await ok(await admin.get(f"{BASE}/summaries/delivery", params={"from": today, "to": today, "departments": "true"}))
    assert body["departments"][0]["open"] == 3
    assert body["departments_truncated"] is True
