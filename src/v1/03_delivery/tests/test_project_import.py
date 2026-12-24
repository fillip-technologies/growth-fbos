"""
Projects and optional milestones CSV imports (I5):
checked first, calls Revenue for customer codes and Identity for units/managers, installs no
workflow template and creates zero tasks (Q5), and sends zero notifications.
"""
from datetime import date
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models.delivery import Milestone
from models.outbox import OutboxEvent
from models.task import Task
from models.work_unit import WorkUnit
from models.work_unit_tracking import StatusHistory
import permissions
from services import project_import
from services.identity_client import Person
from services.project_import import (
    MILESTONE_FORMAT,
    PROJECT_FORMAT,
    check_milestone_values,
    check_project_values,
    column_key,
    parse_date,
)
from tests.conftest import TEST_ORG_ID
from tests.test_permissions import client_as  # noqa: F401

pytestmark = pytest.mark.asyncio

IMPORTS = "/api/delivery/v1/project-imports"
TODAY = date(2026, 12, 9)


def problems(checked, kind: str = "errors") -> dict:
    return {p.column: p.message for p in getattr(checked, kind)}


async def start(client: httpx.AsyncClient, total_rows: int, kind: str = "projects", **options) -> dict:
    res = await client.post(
        IMPORTS,
        json={"kind": kind, "file_name": f"{kind}.csv", "total_rows": total_rows, **options},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def check(client: httpx.AsyncClient, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def test_format_templates_and_row_validation_rules():
    assert {column_key(h) for h in ("Customer Code", "planned-end", " External_Ref ")} == {
        "customer_code",
        "planned_end",
        "external_ref",
    }
    assert parse_date("2026-01-15") == date(2026, 1, 15)
    assert parse_date("15/01/2026") == date(2026, 1, 15)

    for fmt, fn in ((PROJECT_FORMAT, check_project_values), (MILESTONE_FORMAT, check_milestone_values)):
        header, *rows = fmt.template_csv.strip().splitlines()
        keys = header.split(",")
        assert set(keys) <= {c.key for c in fmt.columns}
        for line in rows:
            assert fn(dict(zip(keys, line.split(","))), TODAY).errors == [], line

    assert problems(check_project_values({"customer_code": "A"}, TODAY)) == {"name": "A project name is needed."}
    assert "planned_end" in problems(
        check_project_values({"name": "P", "planned_start": "2026-05-01", "planned_end": "2026-04-01"}, TODAY)
    )
    assert "status" in problems(check_project_values({"name": "P", "status": "unknown"}, TODAY))
    assert "progress_pct" in problems(check_project_values({"name": "P", "progress_pct": "150"}, TODAY))

    assert "project_code" in problems(check_milestone_values({"code": "M1", "name": "MS", "planned_date": "2026-06-01"}, TODAY))
    assert "planned_date" in problems(check_milestone_values({"project_code": "P", "code": "M1", "name": "MS"}, TODAY))


async def test_projects_and_milestones_import_cleanly_with_zero_templates_tasks_or_notifications(
    async_client, db_session, people, fake_revenue
):
    unit_id = people.add_unit("Web Delivery", code="DEL-WEB")
    mgr = Person(id=uuid.uuid4(), name="Ananya")
    people.people_with_email = {"ananya@company.in": mgr}
    acme = fake_revenue.add_customer("ACME-001", "Acme Ltd")

    proj_rows = [
        {
            "external_ref": "PRJ-101",
            "code": "PRJ-ACME",
            "name": "Acme Portal",
            "type_code": "project",
            "customer_code": "acme-001",
            "owning_unit_code": "del-web",
            "manager_email": "Ananya@company.in",
            "planned_start": "15/01/2026",
            "planned_end": "2026-06-30",
            "priority": "high",
            "legacy_id": "991",
        },
        {
            "external_ref": "PRJ-102",
            "name": "Internal Security Audit",
            "type_code": "internal",
            "manager_email": "gone@company.in",
        },
    ]

    pjob = await start(async_client, 2, kind="projects")
    checked = await check(async_client, pjob["id"], proj_rows)
    assert [r["action"] for r in checked["rows"]] == ["create", "create"]
    assert "manager_email" in {w["column"] for w in checked["rows"][1]["warnings"]}
    assert (await db_session.execute(select(func.count(WorkUnit.id)))).scalar_one() == 0

    res = await async_client.post(f"{IMPORTS}/{pjob['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 2, 0)

    units = list((await db_session.execute(select(WorkUnit).order_by(WorkUnit.code))).scalars())
    by_ref = {u.external_ref: u for u in units}
    p1 = by_ref["PRJ-101"]
    assert (p1.code, p1.client_id, p1.owning_unit_id, p1.manager_user_id) == ("PRJ-ACME", acme.id, unit_id, mgr.id)
    assert p1.template_version_id is None and p1.setup_requested_at is None
    assert p1.attributes["imported"]["legacy_id"] == "991"
    p2 = by_ref["PRJ-102"]
    assert p2.code.startswith("WU-") and p2.billable is False

    # Q5 & notification rules: zero tasks created, zero outbox events queued, one StatusHistory each.
    assert (await db_session.execute(select(func.count(Task.id)))).scalar_one() == 0
    assert (await db_session.execute(select(func.count(OutboxEvent.id)))).scalar_one() == 0
    history = list((await db_session.execute(select(StatusHistory))).scalars())
    assert len(history) == 2

    # Import milestones referencing PRJ-ACME and PRJ-102.
    mjob = await start(async_client, 2, kind="milestones")
    mcheck = await check(
        async_client,
        mjob["id"],
        [
            {
                "project_code": "PRJ-ACME",
                "code": "MS-1",
                "name": "Architecture Sign-off",
                "planned_date": "2026-03-15",
                "weight": "40",
                "is_billing_milestone": "yes",
                "requires_client_acceptance": "yes",
            },
            {
                "project_code": "PRJ-102",
                "code": "MS-1",
                "name": "Final Report",
                "planned_date": "20/04/2026",
            },
        ],
    )
    assert [r["action"] for r in mcheck["rows"]] == ["create", "create"]
    mres = await async_client.post(f"{IMPORTS}/{mjob['id']}/run", json={})
    assert mres.status_code == 200 and mres.json()["created"] == 2

    milestones = list((await db_session.execute(select(Milestone).order_by(Milestone.name))).scalars())
    assert [(m.code, m.name, m.is_billing_milestone) for m in milestones] == [
        ("MS-1", "Architecture Sign-off", True),
        ("MS-1", "Final Report", False),
    ]
    assert (await db_session.execute(select(func.count(Task.id)))).scalar_one() == 0


async def test_errors_reimport_and_rollback(async_client, db_session, people, fake_revenue, monkeypatch):
    inactive_unit = people.add_unit("Closed Team", status="inactive", code="OLD-TEAM")
    assert inactive_unit is not None
    fake_revenue.add_customer("C1", "Acme")

    bad = await start(async_client, 4, kind="projects")
    checked = await check(
        async_client,
        bad["id"],
        [
            {"external_ref": "P1", "name": "Good", "customer_code": "C1"},
            {"external_ref": "P2", "name": "Missing Customer", "type_code": "project"},
            {"external_ref": "P3", "name": "Unknown Customer", "customer_code": "MISSING"},
            {"external_ref": "P4", "name": "Inactive Unit", "customer_code": "C1", "owning_unit_code": "old-team"},
        ],
    )
    assert [r["action"] for r in checked["rows"]] == ["create", "error", "error", "error"]
    assert (await async_client.post(f"{IMPORTS}/{bad['id']}/run", json={})).json()["detail"]["code"] == "PROJECT_IMPORT_HAS_ERRORS"
    run_skip = await async_client.post(f"{IMPORTS}/{bad['id']}/run", json={"skip_errors": True})
    assert (run_skip.json()["created"], run_skip.json()["skipped"]) == (1, 3)

    # Re-import skip vs update.
    re_skip = await start(async_client, 1, kind="projects")
    assert (await check(async_client, re_skip["id"], [{"external_ref": "P1", "name": "Changed", "customer_code": "C1"}]))["rows"][0]["action"] == "skip"
    assert (await async_client.post(f"{IMPORTS}/{re_skip['id']}/run", json={})).json()["skipped"] == 1

    re_upd = await start(async_client, 1, kind="projects", update_existing=True)
    assert (await check(async_client, re_upd["id"], [{"external_ref": "P1", "name": "Good Renamed", "customer_code": "C1"}]))["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{re_upd['id']}/run", json={})).json()["updated"] == 1
    [p1] = (await db_session.execute(select(WorkUnit).where(WorkUnit.external_ref == "P1"))).scalars()
    assert p1.name == "Good Renamed"

    # Rollback on DB failure writes nothing.
    fail_job = await start(async_client, 1, kind="projects")
    await check(async_client, fail_job["id"], [{"external_ref": "P-FAIL", "name": "Fail", "customer_code": "C1"}])
    real_write = project_import._write_rows

    async def fail_write(session, actor, job_obj):
        await real_write(session, actor, job_obj)
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(project_import, "_write_rows", fail_write)
    res_fail = await async_client.post(f"{IMPORTS}/{fail_job['id']}/run", json={})
    assert res_fail.status_code == 500 and res_fail.json()["detail"]["code"] == "PROJECT_IMPORT_FAILED"
    assert (await db_session.execute(select(func.count(WorkUnit.id)))).scalar_one() == 1


async def test_only_users_with_work_unit_import_permission_can_import(client_as):
    regular = client_as(uuid.uuid4(), permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE)
    assert (await regular.get(f"{IMPORTS}/format")).status_code == 403
    assert (await regular.post(IMPORTS, json={"file_name": "p.csv", "total_rows": 1})).status_code == 403
    importer = client_as(uuid.uuid4(), permissions.WORK_UNIT_IMPORT)
    res = await importer.get(f"{IMPORTS}/format")
    assert res.status_code == 200 and "customer_code" in {c["key"] for c in res.json()["columns"]}


async def test_ten_thousand_projects_and_milestone_updates_in_batches_of_500(
    async_client, db_session, people, fake_revenue
):
    people.add_unit("Core Team", code="CORE")
    fake_revenue.add_customer("ACME-001", "Acme Ltd")

    job = await start(async_client, 10_000, kind="projects")
    # Batch > 500 must be rejected.
    oversized = await async_client.post(
        f"{IMPORTS}/{job['id']}/rows",
        json={"rows": [{"row_no": 2 + i, "values": {"name": f"P {i}", "customer_code": "ACME-001"}} for i in range(501)]},
    )
    assert oversized.status_code in (400, 422)

    for batch_idx in range(20):
        offset = batch_idx * 500
        rows = [
            {
                "external_ref": f"P-10K-{offset + i}",
                "name": f"Project {offset + i}",
                "type_code": "project",
                "customer_code": "ACME-001",
                "owning_unit_code": "CORE",
                "planned_start": "2026-01-01",
                "planned_end": "2026-12-31",
            }
            for i in range(500)
        ]
        checked = await check(async_client, job["id"], rows, first_row=2 + offset)
        assert checked["project_import"]["error_rows"] == 0

    assert (await db_session.execute(select(func.count(WorkUnit.id)))).scalar_one() == 0

    page = await async_client.get(f"{IMPORTS}/{job['id']}/rows", params={"limit": 100, "after_row": 9901})
    assert page.status_code == 200 and len(page.json()["data"]) == 100

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 10_000, 0)
    assert (await db_session.execute(select(func.count(WorkUnit.id)))).scalar_one() == 10_000
    assert (await db_session.execute(select(func.count(Task.id)))).scalar_one() == 0
    assert (await db_session.execute(select(func.count(OutboxEvent.id)))).scalar_one() == 0

    # Milestones import + update_existing check.
    first_unit = (await db_session.execute(select(WorkUnit).where(WorkUnit.external_ref == "P-10K-0"))).scalar_one()
    ms_job = await start(async_client, 1, kind="milestones")
    await check(
        async_client,
        ms_job["id"],
        [{"project_code": first_unit.code, "code": "M1", "name": "Kickoff", "planned_date": "2026-02-01"}],
    )
    assert (await async_client.post(f"{IMPORTS}/{ms_job['id']}/run", json={})).json()["created"] == 1

    ms_upd = await start(async_client, 1, kind="milestones", update_existing=True)
    mchk = await check(
        async_client,
        ms_upd["id"],
        [{"project_code": first_unit.code, "code": "M1", "name": "Kickoff Revised", "planned_date": "2026-02-15"}],
    )
    assert mchk["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{ms_upd['id']}/run", json={})).json()["updated"] == 1
    [ms] = (await db_session.execute(select(Milestone).where(Milestone.work_unit_id == first_unit.id))).scalars()
    assert ms.name == "Kickoff Revised"


async def test_milestone_csv_rejects_empty_planned_date_and_ongoing_update(async_client, db_session):
    assert "planned_date" in problems(
        check_milestone_values({"project_code": "P", "code": "M1", "name": "MS", "planned_date": ""}, TODAY)
    )

    from services.builtins import BUILTIN_WORK_UNIT_TYPE_IDS

    retainer = WorkUnit(
        organization_id=TEST_ORG_ID,
        code="RET-CSV-1",
        name="Retainer CSV",
        work_unit_type_id=BUILTIN_WORK_UNIT_TYPE_IDS["retainer"],
        owning_unit_id=uuid.uuid4(),
        client_id=uuid.uuid4(),
        manager_user_id=uuid.uuid4(),
        status="active",
    )
    db_session.add(retainer)
    await db_session.flush()
    db_session.add(
        Milestone(
            work_unit_id=retainer.id,
            code="STREAM1",
            name="Monthly stream",
            ongoing=True,
            seq=1,
            planned_date=None,
            status="pending",
        )
    )
    await db_session.commit()

    ms_upd = await start(async_client, 1, kind="milestones", update_existing=True)
    checked = await check(
        async_client,
        ms_upd["id"],
        [{"project_code": retainer.code, "code": "STREAM1", "name": "Tried overwrite", "planned_date": "2026-12-31"}],
    )
    assert checked["rows"][0]["action"] == "error"
    assert "ongoing stream" in checked["rows"][0]["errors"][0]["message"]


async def test_a_project_imported_without_team_manager_or_start_can_be_listed_and_opened(
    async_client, db_session, fake_revenue
):
    """These three are optional in the file; the projects list and page answered 500 for such a project."""
    fake_revenue.add_customer("ACME-001", "Acme Ltd")
    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [{"code": "P-BARE", "name": "Bare project", "customer_code": "ACME-001"}])
    assert checked["rows"][0]["errors"] == [], checked
    run = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={"skip_errors": False})
    assert run.status_code == 200, run.text

    listed = await async_client.get("/api/delivery/v1/work-units?limit=10")
    assert listed.status_code == 200, listed.text
    unit = (await db_session.execute(select(WorkUnit).where(WorkUnit.code == "P-BARE"))).scalars().one()
    opened = await async_client.get(f"/api/delivery/v1/work-units/{unit.id}")
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert (body["owning_unit"], body["manager"], body["planned_start"]) == (None, None, None)


async def test_the_added_twice_warning_is_not_shown_when_a_code_makes_the_row_be_skipped():
    row = {"code": "P-1", "name": "P"}
    assert "external_ref" in problems(check_project_values(row, TODAY), "warnings")
    assert "external_ref" not in problems(check_project_values(row, TODAY, skip_existing=True), "warnings")
    assert "external_ref" in problems(check_project_values({"name": "P"}, TODAY, skip_existing=True), "warnings")
