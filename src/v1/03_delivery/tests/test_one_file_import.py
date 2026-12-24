"""
One file of customers, projects and team cost (the website splits it by kind and drives the imports in order):
projects that take their customers from a customer import of the same file, projects already there skipped instead of
refused, a team that takes its projects from a projects import of the same file, the order of the runs, and the
internal routes the later parts ask. Every optional field left out behaves as it always did (the other import tests).
"""
from datetime import date
import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from config import settings
from models.project_import import ProjectImport, ProjectImportRow
from models.team_cost import WorkUnitTeamCost
from models.work_unit import WorkUnit
from services.builtins import BUILTIN_WORK_UNIT_TYPE_IDS
from services.revenue_client import CustomerImportNotFoundError, RevenueClient, RevenueUnavailableError
from tests.conftest import TEST_ORG_ID
from tests.test_permissions import client_as  # noqa: F401
from tests.test_project_import import IMPORTS, check, start

pytestmark = pytest.mark.asyncio

INTERNAL = "/api/delivery/v1/internal/project-imports"
HEADERS = {"X-FBOS-Internal-Token": "s3cret"}


@pytest.fixture(autouse=True)
def internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")


def project(code="P-01", customer="C-01", name="Acme website", **extra) -> dict:
    return {"code": code, "name": name, "customer_code": customer, **extra}


async def run(client, job_id: str, **body) -> httpx.Response:
    return await client.post(f"{IMPORTS}/{job_id}/run", json=body)


async def units(db) -> list[WorkUnit]:
    return list((await db.execute(select(WorkUnit).order_by(WorkUnit.code))).scalars())


async def existing_project(db, code="P-01", name="Acme website", client_id=None, org=TEST_ORG_ID) -> WorkUnit:
    unit = WorkUnit(
        id=uuid.uuid4(), organization_id=org, code=code, name=name, client_id=client_id,
        work_unit_type_id=BUILTIN_WORK_UNIT_TYPE_IDS["project"], currency="INR",
    )
    db.add(unit)
    await db.commit()
    return unit


async def start_projects(client, total: int, customer_import=None, **options) -> dict:
    extra = {"customer_import_id": str(customer_import.id)} if customer_import is not None else {}
    return await start(client, total, "projects", **extra, **options)


# ---------------------------------------------------------------------------------------------------------------------
# Projects check: customers from the same file
# ---------------------------------------------------------------------------------------------------------------------


async def test_a_customer_that_only_the_file_adds_is_accepted_and_waits(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import(total_rows=1)
    customers.will_add("C-01", row_no=2)
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project()], first_row=3))["rows"][0]
    assert row["action"] == "create" and row["errors"] == []
    assert row["client_id"] is None and row["customer_in_file_row"] == 2 and row["customer_code"] == "C-01"
    assert job["customer_import_id"] == str(customers.id) and job["skip_existing"] is False


async def test_capitals_and_spaces_in_the_customer_code_do_not_matter(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.will_add("c-01", row_no=2)
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project(customer="  C-01 ")]))["rows"][0]
    assert row["action"] == "create" and row["customer_in_file_row"] == 2


async def test_a_customer_that_exists_under_another_code_gets_the_project(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import()
    old = uuid.uuid4()
    customers.exists("NEW-1", old, row_no=2, client_code="OLD-1", message="Already there as OLD-1 (Acme).")
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project(customer="NEW-1")]))["rows"][0]
    assert row["action"] == "create" and row["client_id"] == str(old) and row["customer_code"] == "OLD-1"
    assert any("Already there as OLD-1" in w["message"] for w in row["warnings"])


async def test_a_customer_row_with_errors_makes_its_projects_an_error_with_the_row_number(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.errors("C-01", row_no=8)
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project()]))["rows"][0]
    assert row["action"] == "error"
    assert "row 8" in row["errors"][0]["message"] and row["errors"][0]["column"] == "customer_code"


async def test_a_code_the_file_does_not_use_is_as_before_and_names_the_file_in_the_error(async_client, fake_revenue):
    fake_revenue.add_customer("KNOWN", "Known Ltd")
    customers = fake_revenue.add_customer_import()
    job = await start_projects(async_client, 2, customers)
    rows = (await check(async_client, job["id"], [project(customer="KNOWN"), project(code="P-02", customer="NOPE")]))["rows"]
    assert [r["action"] for r in rows] == ["create", "error"]
    assert rows[0]["client_id"] is not None
    assert "do not add one" in rows[1]["errors"][0]["message"]


@pytest.mark.parametrize("what", ["adds_what_exists", "other_customer", "error_beats_existing"])
async def test_a_code_that_could_mean_two_customers_is_an_error_never_a_guess(async_client, fake_revenue, what):
    existing = fake_revenue.add_customer("C-01", "Existing Ltd")
    customers = fake_revenue.add_customer_import()
    if what == "adds_what_exists":
        customers.will_add("C-01", row_no=4)  # the file adds a customer called C-01, which already is another customer
    elif what == "other_customer":
        customers.exists("C-01", uuid.uuid4(), row_no=4, client_code="OTHER-9")  # the file means a different customer
    else:
        customers.errors("C-01", row_no=4)  # not accepted by the customer check: the existing one is not used instead
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project()]))["rows"][0]
    assert row["action"] == "error" and row["client_id"] is None
    assert str(existing.id) not in json.dumps(row)


async def test_the_same_customer_by_the_file_and_the_database_is_fine(async_client, fake_revenue):
    existing = fake_revenue.add_customer("C-01", "Acme")
    customers = fake_revenue.add_customer_import()
    customers.exists("C-01", existing.id, row_no=2)
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project()]))["rows"][0]
    assert row["action"] == "create" and row["client_id"] == str(existing.id)


async def test_all_customers_must_be_checked_before_the_projects(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import(total_rows=5, checked_rows=3)
    job = await start_projects(async_client, 1, customers)
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": project()}]})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "CUSTOMER_IMPORT_NOT_CHECKED"


async def test_a_pending_customer_cannot_have_a_contract_yet(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-01", row_no=2)
    fake_revenue.add_contract(uuid.uuid4(), contract_no="CT-1")
    job = await start_projects(async_client, 1, customers)
    row = (await check(async_client, job["id"], [project(contract_no="CT-1")]))["rows"][0]
    assert row["action"] == "error" and "only in this file" in row["errors"][0]["message"]


async def test_another_companys_customer_import_or_none_at_all_is_refused_at_start(async_client, fake_revenue):
    others = fake_revenue.add_customer_import(organization_id=uuid.uuid4())
    for import_id in (others.id, uuid.uuid4()):
        res = await async_client.post(IMPORTS, json={"kind": "projects", "file_name": "p.csv", "total_rows": 1, "customer_import_id": str(import_id)})
        assert res.status_code == 404 and res.json()["detail"]["code"] == "CUSTOMER_IMPORT_NOT_FOUND"
    assert (await async_client.get(IMPORTS)).json() == []


async def test_revenue_down_is_a_503_and_nothing_is_skipped(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-01", row_no=2)
    job = await start_projects(async_client, 1, customers)
    fake_revenue.unavailable = True
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": project()}]})
    assert res.status_code == 503
    fake_revenue.unavailable = False
    assert (await check(async_client, job["id"], [project()]))["rows"][0]["action"] == "create"


# ---------------------------------------------------------------------------------------------------------------------
# Projects run: the order, and what is looked up again
# ---------------------------------------------------------------------------------------------------------------------


async def test_the_projects_wait_for_the_customers_and_the_job_stays_open(async_client, db_session, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-01", row_no=2)
    job = await start_projects(async_client, 1, customers)
    await check(async_client, job["id"], [project()])

    early = await run(async_client, job["id"])
    assert early.status_code == 409 and early.json()["detail"]["code"] == "CUSTOMER_IMPORT_NOT_RUN"
    assert early.json()["detail"]["meta"]["must_run_first"] == "customers"
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "checking"
    assert await units(db_session) == []

    client_id = uuid.uuid4()
    customers.status = "imported"
    customers.exists("C-01", client_id, row_no=2)
    done = await run(async_client, job["id"])
    assert done.status_code == 200 and done.json()["created"] == 1
    [unit] = await units(db_session)
    assert unit.client_id == client_id  # the customer the customer import made, not the text of the code
    [row] = (await async_client.get(f"{IMPORTS}/{job['id']}/rows")).json()["data"]
    assert row["client_id"] == str(client_id) and row["work_unit_id"] == str(unit.id)


async def test_a_failed_customer_import_is_named_as_the_reason(async_client, fake_revenue):
    customers = fake_revenue.add_customer_import(status="failed")
    job = await start_projects(async_client, 1, customers)
    await check(async_client, job["id"], [project(customer="X")], first_row=2)
    res = await run(async_client, job["id"], skip_errors=True)
    assert res.status_code == 409 and res.json()["detail"]["meta"]["customer_import_status"] == "failed"


@pytest.mark.parametrize("change", ["deleted", "failed_row", "other_row", "left_out"])
async def test_a_customer_gone_or_changed_between_check_and_run_stops_everything(async_client, db_session, fake_revenue, change):
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-01", row_no=2)
    job = await start_projects(async_client, 2, customers)
    await check(async_client, job["id"], [project(), project(code="P-02", name="Other", customer="C-01")], first_row=3)
    customers.status = "imported"
    if change == "deleted":
        customers.forget("C-01")
    elif change == "failed_row":
        customers.errors("C-01", row_no=2)
    elif change == "other_row":
        customers.exists("C-01", uuid.uuid4(), row_no=6)
    else:
        customers.codes["c-01"] = type(customers.codes["c-01"])(code="C-01", status="unknown", row_no=2)
    res = await run(async_client, job["id"])
    assert res.status_code == 409 and "Check the file again" in res.json()["detail"]["message"]
    assert await units(db_session) == []
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "failed"


async def test_rows_that_do_not_wait_on_a_customer_need_no_lookup_but_the_order_still_holds(async_client, db_session, fake_revenue):
    known = fake_revenue.add_customer("C-01", "Acme")
    customers = fake_revenue.add_customer_import()
    customers.exists("C-01", known.id, row_no=2)
    job = await start_projects(async_client, 1, customers)
    await check(async_client, job["id"], [project()])
    assert (await run(async_client, job["id"])).status_code == 409  # still has to wait for the customers to be imported
    customers.status = "imported"
    assert (await run(async_client, job["id"])).status_code == 200


# ---------------------------------------------------------------------------------------------------------------------
# Existing projects are skipped (skip_existing), and running a file twice adds nothing
# ---------------------------------------------------------------------------------------------------------------------


async def test_a_project_already_there_as_the_file_says_is_skipped_and_carries_its_id(async_client, db_session, fake_revenue):
    acme = fake_revenue.add_customer("C-01", "Acme")
    unit = await existing_project(db_session, "p-01", "ACME   Website", client_id=acme.id)
    job = await start(async_client, 1, "projects", skip_existing=True)
    row = (await check(async_client, job["id"], [project(code="P-01", name="acme website")]))["rows"][0]
    assert row["action"] == "skip" and row["errors"] == [] and row["work_unit_id"] == str(unit.id)
    assert (await run(async_client, job["id"])).json()["skipped"] == 1
    assert len(await units(db_session)) == 1


@pytest.mark.parametrize(
    "values, says",
    [
        (project(name="Another name"), "another name ('Acme website')"),
        (project(customer="C-02"), "another customer"),
        (project(customer="C-02", name="Another name"), "another customer and another name"),
    ],
)
async def test_the_same_code_with_another_customer_or_name_is_an_error_naming_the_difference(async_client, db_session, fake_revenue, values, says):
    acme = fake_revenue.add_customer("C-01", "Acme")
    fake_revenue.add_customer("C-02", "Beta")
    await existing_project(db_session, "P-01", "Acme website", client_id=acme.id)
    job = await start(async_client, 1, "projects", skip_existing=True)
    row = (await check(async_client, job["id"], [values]))["rows"][0]
    assert row["action"] == "error" and says in row["errors"][0]["message"]


async def test_without_the_switch_an_existing_code_stays_an_error(async_client, db_session, fake_revenue):
    acme = fake_revenue.add_customer("C-01", "Acme")
    await existing_project(db_session, "P-01", "Acme website", client_id=acme.id)
    job = await start(async_client, 1, "projects")
    row = (await check(async_client, job["id"], [project()]))["rows"][0]
    assert row["action"] == "error" and "already belongs to" in row["errors"][0]["message"] and row["work_unit_id"] is None


async def test_a_project_there_already_never_matches_a_customer_that_is_only_in_the_file(async_client, db_session, fake_revenue):
    unit_customer = fake_revenue.add_customer("C-09", "Old")
    await existing_project(db_session, "P-01", "Acme website", client_id=unit_customer.id)
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-01", row_no=2)
    job = await start_projects(async_client, 1, customers, skip_existing=True)
    row = (await check(async_client, job["id"], [project()]))["rows"][0]
    assert row["action"] == "error" and "another customer" in row["errors"][0]["message"]


async def test_the_same_file_twice_adds_nothing(async_client, db_session, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-01", row_no=2)
    first = await start_projects(async_client, 1, customers, skip_existing=True)
    assert (await check(async_client, first["id"], [project()]))["rows"][0]["action"] == "create"
    customers.status = "imported"
    client_id = uuid.uuid4()
    customers.exists("C-01", client_id, row_no=2)
    assert (await run(async_client, first["id"])).json()["created"] == 1

    # the customer import of the second pass finds the customer there already
    second_customers = fake_revenue.add_customer_import()
    second_customers.exists("C-01", client_id, row_no=2)
    second = await start_projects(async_client, 1, second_customers, skip_existing=True)
    row = (await check(async_client, second["id"], [project()]))["rows"][0]
    assert row["action"] == "skip" and row["errors"] == []
    second_customers.status = "imported"
    done = await run(async_client, second["id"])
    assert (done.json()["created"], done.json()["skipped"]) == (0, 1)
    assert len(await units(db_session)) == 1


# ---------------------------------------------------------------------------------------------------------------------
# Row numbers are lines of the original file
# ---------------------------------------------------------------------------------------------------------------------


async def test_row_numbers_may_have_gaps_and_reach_the_last_line_of_a_10000_row_file(async_client, db_session, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, 3, "projects")
    body = {"rows": [{"row_no": n, "values": project(code=f"P-{n}", name=f"Project {n}")} for n in (2, 7, 10_001)]}
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json=body)
    assert res.status_code == 200, res.text
    assert [r["row_no"] for r in res.json()["rows"]] == [2, 7, 10_001]
    assert (await run(async_client, job["id"])).json()["created"] == 3
    over = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 10_002, "values": {}}]})
    assert over.status_code == 422


async def test_the_options_belong_to_their_kind(async_client):
    for kind, extra in (("team", {"skip_existing": True}), ("team", {"customer_import_id": str(uuid.uuid4())}),
                        ("projects", {"project_import_id": str(uuid.uuid4())}), ("milestones", {"skip_existing": True})):
        res = await async_client.post(IMPORTS, json={"kind": kind, "file_name": "x.csv", "total_rows": 1, **extra})
        assert res.status_code == 422, (kind, extra)


# ---------------------------------------------------------------------------------------------------------------------
# Team: projects from the same file
# ---------------------------------------------------------------------------------------------------------------------


def line(project_code="P-01", employee="EMP-1", start="2024-04-01", end="2024-06-30", share="50") -> dict:
    return {"project_code": project_code, "employee_code": employee, "from": start, "to": end, "share_pct": share}


async def projects_import(async_client, db_session, fake_revenue, rows, total=None, **options) -> dict:
    if "c-01" not in fake_revenue.customers:
        fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, total or len(rows), "projects", skip_existing=True, **options)
    await check(async_client, job["id"], rows)
    return job


async def team_import(async_client, projects_job: dict, total: int = 1) -> dict:
    return await start(async_client, total, "team", project_import_id=projects_job["id"])


async def test_a_team_row_may_name_a_project_only_the_projects_of_the_file_add(async_client, db_session, fake_revenue, fake_people_cost):
    fake_people_cost.add("EMP-1", "Asha Rao")
    projects = await projects_import(async_client, db_session, fake_revenue, [project(), project(code="P-ERR", customer="NOPE")])
    team = await team_import(async_client, projects, 3)
    rows = (await check(async_client, team["id"], [line(), line(project_code=" p-01 ", start="2024-08-01", end="2024-08-31"), line(project_code="P-ERR")], first_row=5))["rows"]
    assert [r["action"] for r in rows] == ["create", "create", "error"]
    assert rows[0]["project_in_file_row"] == 2 and rows[0]["project_name"] == "Acme website" and rows[0]["work_unit_id"] is None
    assert "row 3" in rows[2]["errors"][0]["message"]
    assert team["project_import_id"] == projects["id"]


async def test_team_rows_of_one_pending_project_still_clash_with_each_other(async_client, db_session, fake_revenue, fake_people_cost):
    fake_people_cost.add("EMP-1")
    projects = await projects_import(async_client, db_session, fake_revenue, [project()])
    team = await team_import(async_client, projects, 2)
    first = await check(async_client, team["id"], [line()], first_row=2)
    second = await check(async_client, team["id"], [line(start="2024-05-01", end="2024-05-31")], first_row=4)  # another batch
    assert first["rows"][0]["action"] == "create"
    assert second["rows"][0]["action"] == "error" and "overlaps" in second["rows"][0]["errors"][0]["message"]


async def test_the_team_waits_for_the_projects_then_takes_the_real_project(async_client, db_session, fake_revenue, fake_people_cost):
    fake_people_cost.add("EMP-1")
    projects = await projects_import(async_client, db_session, fake_revenue, [project()])
    team = await team_import(async_client, projects)
    await check(async_client, team["id"], [line()])

    early = await run(async_client, team["id"])
    assert early.status_code == 409 and early.json()["detail"]["code"] == "PROJECT_IMPORT_NOT_RUN"
    assert early.json()["detail"]["meta"]["must_run_first"] == "projects"
    assert (await async_client.get(f"{IMPORTS}/{team['id']}")).json()["status"] == "checking"

    assert (await run(async_client, projects["id"])).json()["created"] == 1
    done = await run(async_client, team["id"])
    assert done.status_code == 200 and done.json()["created"] == 1
    [unit] = await units(db_session)
    [cost] = list((await db_session.execute(select(WorkUnitTeamCost))).scalars())
    assert cost.work_unit_id == unit.id
    [row] = (await async_client.get(f"{IMPORTS}/{team['id']}/rows")).json()["data"]
    assert row["work_unit_id"] == str(unit.id) and row["project_code"] == "P-01"


@pytest.mark.parametrize("change", ["deleted", "row_replaced"])
async def test_a_project_gone_or_changed_between_check_and_run_stops_the_team(async_client, db_session, fake_revenue, fake_people_cost, change):
    fake_people_cost.add("EMP-1")
    projects = await projects_import(async_client, db_session, fake_revenue, [project()])
    team = await team_import(async_client, projects)
    await check(async_client, team["id"], [line()])
    await run(async_client, projects["id"])
    if change == "deleted":
        unit = (await units(db_session))[0]
        await db_session.delete(unit)
        await db_session.commit()
    else:  # the projects file was checked again with the project on another line
        await db_session.execute(ProjectImportRow.__table__.update().where(ProjectImportRow.import_id == uuid.UUID(projects["id"])).values(row_no=9))
        await db_session.commit()
    res = await run(async_client, team["id"])
    assert res.status_code == 409 and "Check the file again" in res.json()["detail"]["message"]
    assert (await db_session.execute(select(func.count()).select_from(WorkUnitTeamCost))).scalar_one() == 0


async def test_a_team_may_use_a_project_the_file_skips_because_it_is_already_there(async_client, db_session, fake_revenue, fake_people_cost):
    fake_people_cost.add("EMP-1")
    acme = fake_revenue.add_customer("C-01", "Acme")
    unit = await existing_project(db_session, client_id=acme.id)
    projects = await projects_import(async_client, db_session, fake_revenue, [project()])
    team = await team_import(async_client, projects)
    row = (await check(async_client, team["id"], [line()]))["rows"][0]
    assert row["action"] == "create" and row["work_unit_id"] == str(unit.id) and row["project_in_file_row"] == 2
    await run(async_client, projects["id"])
    assert (await run(async_client, team["id"])).json()["created"] == 1


async def test_a_project_import_of_another_company_or_of_another_kind_is_not_found_for_a_team(async_client, db_session, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    other = ProjectImport(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), kind="projects", file_name="x.csv", status="checking", total_rows=1,
        update_existing=False, skip_existing=False, created=0, updated=0, skipped=0, started_by=uuid.uuid4(), version=1,
    )
    db_session.add(other)
    await db_session.commit()
    milestones = await start(async_client, 1, "milestones")
    for import_id in (other.id, uuid.uuid4(), milestones["id"]):
        res = await async_client.post(IMPORTS, json={"kind": "team", "file_name": "t.csv", "total_rows": 1, "project_import_id": str(import_id)})
        assert res.status_code == 404, import_id


# ---------------------------------------------------------------------------------------------------------------------
# The internal routes later parts ask
# ---------------------------------------------------------------------------------------------------------------------


async def resolve(client, import_id, *codes: str, org=TEST_ORG_ID, headers=HEADERS) -> httpx.Response:
    return await client.get(f"{INTERNAL}/{import_id}/resolve", params={"organization_id": str(org), "code": list(codes)}, headers=headers)


def answer(res: httpx.Response, code: str) -> dict:
    return next(a for a in res.json()["data"] if a["code"] == code)


async def test_resolve_says_what_the_projects_import_makes_of_a_code(async_client, db_session, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.will_add("C-NEW", row_no=2)
    acme = fake_revenue.add_customer("C-01", "Acme")
    there = await existing_project(db_session, "P-OLD", "Old site", client_id=acme.id)
    job = await start_projects(async_client, 4, customers, skip_existing=True)
    await check(async_client, job["id"], [
        project(code="P-NEW", customer="C-NEW", name="New site"),      # row 2: customer only in the file
        project(code="P-OLD", customer="C-01", name="Old site"),       # row 3: already there
        project(code="P-BAD", customer="NOPE", name="Bad"),            # row 4: error
        {"external_ref": "X-9", "name": "No code yet", "customer_code": "C-01"},  # row 5: found by its reference
    ])
    res = await resolve(async_client, job["id"], "p-new", "P-OLD", " P-BAD ", "x-9", "P-NONE")
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"import_id", "import_status", "total_rows", "checked_rows", "data"}
    assert body["import_status"] == "checking" and body["checked_rows"] == 4
    assert set(body["data"][0]) == {
        "code", "status", "row_no", "work_unit_id", "project_code", "project_name", "currency", "client_id", "customer_pending", "message",
    }
    new = answer(res, "p-new")
    assert (new["status"], new["row_no"], new["customer_pending"], new["client_id"], new["project_name"]) == ("will_be_added", 2, True, None, "New site")
    old = answer(res, "P-OLD")
    assert (old["status"], old["row_no"], old["work_unit_id"], old["client_id"]) == ("exists", 3, str(there.id), str(acme.id))
    bad = answer(res, " P-BAD ")
    assert bad["status"] == "has_errors" and bad["row_no"] == 4 and "row 4" in bad["message"]
    assert answer(res, "x-9")["status"] == "will_be_added" and answer(res, "x-9")["row_no"] == 5
    assert answer(res, "P-NONE")["status"] == "unknown"


async def test_resolve_after_the_run_names_the_projects_that_were_made(async_client, db_session, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, 2, "projects", skip_existing=True)
    await check(async_client, job["id"], [project(), {"name": "Generated code", "customer_code": "C-01", "external_ref": "REF-2"}])
    await run(async_client, job["id"])
    made = await units(db_session)
    res = await resolve(async_client, job["id"], "P-01", "REF-2")
    assert res.json()["import_status"] == "imported"
    assert answer(res, "P-01")["status"] == "exists" and answer(res, "P-01")["work_unit_id"] in {str(u.id) for u in made}
    generated = answer(res, "REF-2")
    assert generated["status"] == "exists" and generated["project_code"].startswith("WU-")

    await db_session.delete(next(u for u in made if u.code == "P-01"))
    await db_session.commit()
    gone = answer(await resolve(async_client, job["id"], "P-01"), "P-01")
    assert gone["status"] == "unknown" and "no longer there" in gone["message"]


async def test_two_rows_claiming_one_code_is_an_error(async_client, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, 2, "projects")
    await check(async_client, job["id"], [{"code": "A-1", "name": "First", "customer_code": "C-01"}, {"code": "B-1", "external_ref": "A-1", "name": "Second", "customer_code": "C-01"}])
    got = answer(await resolve(async_client, job["id"], "A-1"), "A-1")
    assert got["status"] == "has_errors" and "Rows 2 and 3" in got["message"]


async def test_resolve_hides_other_companies_and_needs_the_token(async_client, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, 1, "projects")
    await check(async_client, job["id"], [project()])
    other = await resolve(async_client, job["id"], "P-01", org=uuid.uuid4())
    missing = await resolve(async_client, uuid.uuid4(), "P-01", org=uuid.uuid4())
    assert other.status_code == missing.status_code == 404
    assert other.json()["detail"]["code"] == missing.json()["detail"]["code"]
    assert (await resolve(async_client, job["id"], "P-01", headers={})).status_code == 403
    assert (await resolve(async_client, job["id"], "P-01", headers={"X-FBOS-Internal-Token": "no"})).status_code == 403
    team = await start(async_client, 1, "team")
    assert (await resolve(async_client, team["id"], "P-01")).status_code == 404  # a team import names no projects


async def test_resolve_takes_200_codes_and_refuses_more(async_client, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, 1, "projects")
    assert len((await resolve(async_client, job["id"], *[f"P-{i}" for i in range(200)])).json()["data"]) == 200
    assert (await resolve(async_client, job["id"], *[f"P-{i}" for i in range(201)])).status_code == 422


async def test_the_status_route_gives_counts_and_state_only(async_client, db_session, fake_revenue):
    fake_revenue.add_customer("C-01", "Acme")
    job = await start(async_client, 2, "projects")
    await check(async_client, job["id"], [project(), project(code="P-02", customer="NOPE")])
    other = ProjectImport(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), kind="projects", file_name="x.csv", status="checking", total_rows=1,
        update_existing=False, skip_existing=False, created=0, updated=0, skipped=0, started_by=uuid.uuid4(), version=1,
    )
    db_session.add(other)
    await db_session.commit()
    params = {"organization_id": str(TEST_ORG_ID), "id": [job["id"], str(other.id), str(uuid.uuid4())]}
    res = await async_client.get(f"{INTERNAL}/status", params=params, headers=HEADERS)
    assert res.status_code == 200
    assert res.json() == {"data": [{
        "id": job["id"], "kind": "projects", "status": "checking", "total_rows": 2, "checked_rows": 2, "error_rows": 1,
        "created": 0, "updated": 0, "skipped": 0, "failure": None,
    }]}
    assert (await async_client.get(f"{INTERNAL}/status", params=params)).status_code == 403
    too_many = {"organization_id": str(TEST_ORG_ID), "id": [str(uuid.uuid4()) for _ in range(201)]}
    assert (await async_client.get(f"{INTERNAL}/status", params=too_many, headers=HEADERS)).status_code == 422


# ---------------------------------------------------------------------------------------------------------------------
# The real client of Revenue's answer: the shape Revenue's own test asserts, more than 200 codes, a 404, an outage
# ---------------------------------------------------------------------------------------------------------------------


def revenue_answer(codes: list[str]) -> dict:
    """Exactly the shape Revenue's /internal/client-imports/{id}/resolve test asserts."""
    return {
        "import_id": str(uuid.uuid4()), "import_status": "checking", "total_rows": 5, "checked_rows": 5,
        "data": [
            {"code": c, "status": "will_be_added", "row_no": 2, "client_id": None, "client_code": None, "client_name": None, "message": None}
            for c in codes
        ],
    }


async def test_the_real_revenue_client_asks_in_batches_of_200_and_reads_the_answer():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=revenue_answer(request.url.params.get_list("code")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://revenue") as http:
        client = RevenueClient(http, "tok")
        import_id = uuid.uuid4()
        answer_ = await client.customer_import(TEST_ORG_ID, import_id, [f"C-{i}" for i in range(450)] + ["  c-1 "])
        none = await client.customer_import(TEST_ORG_ID, import_id, [])
    assert [len(c.url.params.get_list("code")) for c in calls] == [200, 200, 50, 0]
    assert all(c.headers["X-FBOS-Internal-Token"] == "tok" and c.url.params["organization_id"] == str(TEST_ORG_ID) for c in calls)
    assert calls[0].url.path == f"/api/revenue/v1/internal/client-imports/{import_id}/resolve"
    assert len(answer_.codes) == 450 and answer_.codes["c-7"].status == "will_be_added" and answer_.codes["c-7"].row_no == 2
    assert answer_.checked_rows == 5 and none.codes == {}


async def test_the_real_revenue_client_turns_a_404_and_an_outage_into_clear_errors():
    def answers(status_code: int):
        return lambda request: httpx.Response(status_code, json={"detail": {"code": "CLIENT_IMPORT_NOT_FOUND"}})

    for status_code, error in ((404, CustomerImportNotFoundError), (500, RevenueUnavailableError), (422, RevenueUnavailableError)):
        async with httpx.AsyncClient(transport=httpx.MockTransport(answers(status_code)), base_url="http://revenue") as http:
            with pytest.raises(error):
                await RevenueClient(http, "tok").customer_import(TEST_ORG_ID, uuid.uuid4(), ["C-1"])

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken), base_url="http://revenue") as http:
        with pytest.raises(RevenueUnavailableError):
            await RevenueClient(http, "tok").customer_import(TEST_ORG_ID, uuid.uuid4(), ["C-1"])


async def test_a_reference_already_imported_for_another_customer_is_not_skipped(async_client, db_session, fake_revenue):
    """Its payments and costs would go to the other customer's project."""
    unit = await existing_project(db_session, client_id=uuid.uuid4())
    unit.external_ref = "OLD-77"
    await db_session.commit()
    mine = fake_revenue.add_customer("C-01", "Acme")
    job = await start_projects(async_client, 1, skip_existing=True)
    [row] = (await check(async_client, job["id"], [project(external_ref="OLD-77")]))["rows"]
    assert row["action"] == "error" and row["work_unit_id"] is None
    assert "another customer" in row["errors"][0]["message"] and str(mine.id) != str(unit.client_id)


async def test_a_customer_that_was_there_at_the_check_but_not_at_the_run_stops_the_projects(async_client, db_session, fake_revenue):
    customers = fake_revenue.add_customer_import()
    customers.exists("C-01", uuid.uuid4(), row_no=2, client_code="OLD-1")
    job = await start_projects(async_client, 1, customers)
    await check(async_client, job["id"], [project()])
    customers.status = "imported"
    customers.forget("C-01")
    stopped = await run(async_client, job["id"])
    assert stopped.status_code == 409 and "no longer there" in stopped.json()["detail"]["message"]
    assert await units(db_session) == []
