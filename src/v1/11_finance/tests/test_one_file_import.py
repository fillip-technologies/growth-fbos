"""
One file of customers, projects, payments, team cost and other costs: payments and costs that take their projects from
a projects import of the same file (Delivery), the order of the runs, what is looked up again at run, the 200-code batches
of the real Delivery client, and the status route Revenue reads. Without project_import_id everything behaves as before
(test_payment_import.py and test_expense_import.py).
"""
import json
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from config import settings
from exceptions import DeliveryUnavailableError, ProjectImportNotFoundError
from models.expense_import import ExpenseImportRow
from models.finance import Expense
from models.payment import Payment
from services.delivery_client import DeliveryClient
from tests.conftest import BASE, FakeCrm, FakeDelivery, OTHER_ORG_ID, TEST_ORG_ID
from tests.test_books_start import set_start

pytestmark = pytest.mark.asyncio

PAYMENTS = BASE + "/payment-imports"
COSTS = BASE + "/expense-imports"
INTERNAL = BASE + "/internal"
HEADERS = {"X-FBOS-Internal-Token": "s3cret"}


@pytest.fixture(autouse=True)
def internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")


def payment(reference: str, project: str, day: str = "2026-05-10", amount: str = "1,50,000") -> dict:
    return {"reference": reference, "project_code": project, "date": day, "amount_received": amount}


def cost(reference: str, project: str, day: str = "2026-05-10", amount: str = "45,000") -> dict:
    return {"reference": reference, "project_code": project, "date": day, "amount": amount, "category": "software", "description": "Designer"}


async def start(client, url: str, total: int, project_import=None) -> httpx.Response:
    body = {"file_name": "one.csv", "total_rows": total}
    if project_import is not None:
        body["project_import_id"] = str(project_import)
    return await client.post(url, json=body)


async def started(client, url: str, total: int, project_import=None) -> dict:
    res = await start(client, url, total, project_import)
    assert res.status_code == 201, res.text
    return res.json()


async def check(client, url: str, job_id: str, rows: list[dict], first_row: int = 2) -> list[dict]:
    body = {"rows": [{"row_no": first_row + i, "values": v} for i, v in enumerate(rows)]}
    res = await client.post(f"{url}/{job_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()["rows"]


async def run(client, url: str, job_id: str, **body) -> httpx.Response:
    return await client.post(f"{url}/{job_id}/run", json=body)


@pytest_asyncio.fixture
async def books(async_client):
    await set_start(async_client, "2026-04-01")


@pytest.fixture
def world(crm: FakeCrm, delivery: FakeDelivery, books):
    """A customer, a project that exists, and a projects import of the same file."""
    acme = crm.add_customer("Acme")
    existing = delivery.add_project(acme, "Old site", "PRJ-OLD")
    projects = delivery.add_project_import()
    return acme, existing, projects


# ---------------------------------------------------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------------------------------------------------


async def test_a_payment_may_name_a_project_only_the_file_adds(async_client, world):
    acme, existing, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme), name="New site")
    projects.exists(existing, row_no=3)
    job = await started(async_client, PAYMENTS, 2, projects.id)
    rows = await check(async_client, PAYMENTS, job["id"], [payment("R1", " prj-new "), payment("R2", "PRJ-OLD")])
    assert [r["action"] for r in rows] == ["create", "create"]
    assert (rows[0]["project_id"], rows[0]["project_in_file_row"], rows[0]["project_name"]) == (None, 4, "New site")
    assert (rows[1]["project_id"], rows[1]["project_in_file_row"]) == (str(existing.id), None)
    assert job["project_import_id"] == str(projects.id)


async def test_a_payment_still_needs_a_customer_for_the_project(async_client, world):
    _, _, projects = world
    projects.will_add("PRJ-NEW", row_no=2, customer=None, pending_customer=False)
    projects.will_add("PRJ-FILE-CUSTOMER", row_no=3, customer=None, pending_customer=True)  # the customer is added by the file
    job = await started(async_client, PAYMENTS, 2, projects.id)
    rows = await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW"), payment("R2", "PRJ-FILE-CUSTOMER")])
    assert rows[0]["action"] == "error" and "no customer" in rows[0]["errors"][0]["message"]
    assert rows[1]["action"] == "create"


async def test_a_project_with_errors_or_two_meanings_is_an_error_never_a_guess(async_client, world, delivery):
    acme, existing, projects = world
    projects.errors("PRJ-BAD", row_no=6)
    projects.will_add("PRJ-OLD", row_no=7, customer=uuid.UUID(acme))  # the file adds a project the code of which exists already
    projects.exists(delivery.add_project(acme, "Other", "PRJ-X"), row_no=8)
    projects._put("PRJ-OTHER", status="exists", row_no=9, project_id=existing.id, project_code="PRJ-OLD", project_name="Old site", client_id=existing.client_id)
    job = await started(async_client, PAYMENTS, 3, projects.id)
    rows = await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-BAD"), payment("R2", "PRJ-OLD"), payment("R3", "NOPE")])
    assert [r["action"] for r in rows] == ["error"] * 3
    assert "Row 6" in rows[0]["errors"][0]["message"] and "row 7" in rows[1]["errors"][0]["message"]
    assert "do not add one" in rows[2]["errors"][0]["message"]


def make_real(delivery: FakeDelivery, projects, code: str, customer: str, name: str = "New site", row_no: int = 4):
    """The projects import ran: the project exists now, and the import says so."""
    project = delivery.add_project(customer, name, code)
    projects.status = "imported"
    projects.exists(project, row_no=row_no)
    return project


async def test_the_payments_wait_for_the_projects_and_the_job_stays_open(async_client, db_session, world, delivery):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme), name="New site")
    job = await started(async_client, PAYMENTS, 1, projects.id)
    await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW")])

    early = await run(async_client, PAYMENTS, job["id"])
    assert early.status_code == 409 and early.json()["detail"]["code"] == "PROJECT_IMPORT_NOT_RUN"
    assert early.json()["detail"]["meta"]["must_run_first"] == "projects"
    assert (await async_client.get(f"{PAYMENTS}/{job['id']}")).json()["status"] == "checking"
    assert (await db_session.execute(select(func.count()).select_from(Payment))).scalar_one() == 0

    project = make_real(delivery, projects, "PRJ-NEW", acme)
    done = await run(async_client, PAYMENTS, job["id"])
    assert done.status_code == 200, done.text
    assert (done.json()["status"], done.json()["created"]) == ("imported", 1)
    [saved] = list((await db_session.execute(select(Payment))).scalars())
    assert saved.work_unit_id == project.id and str(saved.client_id) == acme  # the real project, not the code text
    [row] = (await async_client.get(f"{PAYMENTS}/{job['id']}/rows")).json()["data"]
    assert row["project_id"] == str(project.id) and row["outcome"] == "created"


@pytest.mark.parametrize("change", ["deleted", "failed", "other_row"])
async def test_a_project_gone_or_changed_between_check_and_run_stops_the_payments(async_client, db_session, world, delivery, change):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme))
    job = await started(async_client, PAYMENTS, 2, projects.id)
    await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW"), payment("R2", "PRJ-NEW", amount="500")])
    project = make_real(delivery, projects, "PRJ-NEW", acme)
    if change == "deleted":
        projects.forget("PRJ-NEW")
    elif change == "failed":
        projects.errors("PRJ-NEW", row_no=4)
    else:
        projects.exists(project, row_no=9)
    res = await run(async_client, PAYMENTS, job["id"])
    assert res.status_code == 409 and "Check the file again" in res.json()["detail"]["message"], res.text
    assert (await db_session.execute(select(func.count()).select_from(Payment))).scalar_one() == 0
    assert (await async_client.get(f"{PAYMENTS}/{job['id']}")).json()["status"] == "failed"


async def test_a_customer_the_file_adds_that_is_gone_at_run_stops_the_payments(async_client, db_session, world, delivery, crm):
    _, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=None, pending_customer=True)
    job = await started(async_client, PAYMENTS, 1, projects.id)
    assert (await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW")]))[0]["action"] == "create"
    make_real(delivery, projects, "PRJ-NEW", str(uuid.uuid4()))  # the customer import made no such customer
    res = await run(async_client, PAYMENTS, job["id"])
    assert res.status_code == 409 and "Check the file again" in res.json()["detail"]["message"], res.text
    assert (await db_session.execute(select(func.count()).select_from(Payment))).scalar_one() == 0


async def test_a_customer_the_file_adds_is_found_at_run(async_client, db_session, world, delivery):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=None, pending_customer=True)
    job = await started(async_client, PAYMENTS, 1, projects.id)
    await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW")])
    make_real(delivery, projects, "PRJ-NEW", acme)
    assert (await run(async_client, PAYMENTS, job["id"])).json()["created"] == 1


async def test_a_project_import_that_failed_is_named_as_the_reason(async_client, world):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme))
    job = await started(async_client, PAYMENTS, 1, projects.id)
    await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW")])
    projects.status = "failed"
    res = await run(async_client, PAYMENTS, job["id"])
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["meta"]["project_import_status"] == "failed"
    assert (await async_client.get(f"{PAYMENTS}/{job['id']}")).json()["status"] == "checking"


async def test_a_reference_repeated_in_the_file_is_an_error_even_for_a_pending_project(async_client, world):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme))
    job = await started(async_client, PAYMENTS, 3, projects.id)
    rows = await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW"), payment("r1", "prj-new", amount="5"), payment("R2", "PRJ-NEW")])
    assert rows[0]["action"] == "create"
    assert rows[1]["action"] == "error" and "already has the reference" in rows[1]["errors"][0]["message"]
    # the same project, date and amount under another reference is only a warning, also for a project not made yet
    assert rows[2]["action"] == "create" and "same project, date and amount" in rows[2]["warnings"][0]["message"]


async def test_the_same_file_twice_adds_nothing(async_client, db_session, world, delivery):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme))
    first = await started(async_client, PAYMENTS, 1, projects.id)
    await check(async_client, PAYMENTS, first["id"], [payment("R1", "PRJ-NEW")])
    make_real(delivery, projects, "PRJ-NEW", acme)
    assert (await run(async_client, PAYMENTS, first["id"])).json()["created"] == 1

    second_projects = delivery.add_project_import()
    second_projects.exists(delivery.projects_by_code and next(iter(delivery.projects.values())) if False else [p for p in delivery.projects.values() if p.code == "PRJ-NEW"][0], row_no=4)
    second = await started(async_client, PAYMENTS, 1, second_projects.id)
    row = (await check(async_client, PAYMENTS, second["id"], [payment("R1", "PRJ-NEW")]))[0]
    assert row["action"] == "skip"
    second_projects.status = "imported"
    done = await run(async_client, PAYMENTS, second["id"])
    assert (done.json()["created"], done.json()["skipped"]) == (0, 1)
    assert (await db_session.execute(select(func.count()).select_from(Payment))).scalar_one() == 1


async def test_without_a_project_import_nothing_changes(async_client, world):
    _, existing, _ = world
    job = await started(async_client, PAYMENTS, 2)
    rows = await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-OLD"), payment("R2", "PRJ-NEW")])
    assert [r["action"] for r in rows] == ["create", "error"]
    assert rows[0]["project_in_file_row"] is None and job["project_import_id"] is None
    assert "do not add one" not in rows[1]["errors"][0]["message"]
    assert (await run(async_client, PAYMENTS, job["id"], skip_errors=True)).status_code == 200


async def test_row_numbers_may_have_gaps_and_reach_10001_while_a_job_holds_2000_rows(async_client, world):
    _, existing, _ = world
    job = await started(async_client, PAYMENTS, 3)
    body = {"rows": [{"row_no": n, "values": payment(f"R{n}", "PRJ-OLD", amount=str(n))} for n in (2, 40, 10_001)]}
    res = await async_client.post(f"{PAYMENTS}/{job['id']}/rows", json=body)
    assert res.status_code == 200, res.text
    assert [r["row_no"] for r in res.json()["rows"]] == [2, 40, 10_001]
    assert (await run(async_client, PAYMENTS, job["id"])).json()["created"] == 3
    over = await async_client.post(f"{PAYMENTS}/{job['id']}/rows", json={"rows": [{"row_no": 10_002, "values": {}}]})
    assert over.status_code == 422
    assert (await start(async_client, PAYMENTS, 2_001)).status_code in (409, 422)


async def test_a_projects_import_of_another_company_or_none_at_all_is_refused_at_start(async_client, delivery, books):
    other = delivery.add_project_import(organization_id=OTHER_ORG_ID)
    for import_id in (other.id, uuid.uuid4()):
        for url in (PAYMENTS, COSTS):
            res = await start(async_client, url, 1, import_id)
            assert res.status_code == 404 and res.json()["detail"]["code"] == "PROJECT_IMPORT_NOT_FOUND"


async def test_delivery_down_is_a_503_at_start_check_and_run_and_nothing_is_skipped(async_client, world, delivery):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme))
    delivery.down = True
    assert (await start(async_client, PAYMENTS, 1, projects.id)).status_code == 503
    delivery.down = False
    job = await started(async_client, PAYMENTS, 1, projects.id)
    delivery.down = True
    res = await async_client.post(f"{PAYMENTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": payment("R1", "PRJ-NEW")}]})
    assert res.status_code == 503
    delivery.down = False
    await check(async_client, PAYMENTS, job["id"], [payment("R1", "PRJ-NEW")])
    make_real(delivery, projects, "PRJ-NEW", acme)
    delivery.down = True
    assert (await run(async_client, PAYMENTS, job["id"])).status_code == 503
    delivery.down = False
    assert (await async_client.get(f"{PAYMENTS}/{job['id']}")).json()["status"] == "checking"


# ---------------------------------------------------------------------------------------------------------------------
# Other costs
# ---------------------------------------------------------------------------------------------------------------------


async def test_a_cost_may_name_a_project_only_the_file_adds_and_runs_after_it(async_client, db_session, world, delivery):
    acme, existing, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme), name="New site")
    job = await started(async_client, COSTS, 2, projects.id)
    rows = await check(async_client, COSTS, job["id"], [cost("C1", "prj-new"), cost("C2", "PRJ-OLD")])
    assert [r["action"] for r in rows] == ["create", "create"]
    assert (rows[0]["project_id"], rows[0]["project_in_file_row"]) == (None, 4)

    early = await run(async_client, COSTS, job["id"])
    assert early.status_code == 409 and early.json()["detail"]["code"] == "PROJECT_IMPORT_NOT_RUN"
    assert (await async_client.get(f"{COSTS}/{job['id']}")).json()["status"] == "checking"

    project = make_real(delivery, projects, "PRJ-NEW", acme)
    projects.exists(existing, row_no=3)
    done = await run(async_client, COSTS, job["id"])
    assert done.status_code == 200, done.text
    saved = {e.external_ref: e for e in (await db_session.execute(select(Expense))).scalars()}
    assert saved["C1"].work_unit_id == project.id and saved["C2"].work_unit_id == existing.id


@pytest.mark.parametrize("change", ["deleted", "other_row"])
async def test_a_project_gone_or_changed_between_check_and_run_stops_the_costs(async_client, db_session, world, delivery, change):
    acme, _, projects = world
    projects.will_add("PRJ-NEW", row_no=4, customer=uuid.UUID(acme))
    job = await started(async_client, COSTS, 1, projects.id)
    await check(async_client, COSTS, job["id"], [cost("C1", "PRJ-NEW")])
    project = make_real(delivery, projects, "PRJ-NEW", acme)
    projects.forget("PRJ-NEW") if change == "deleted" else projects.exists(project, row_no=9)
    res = await run(async_client, COSTS, job["id"])
    assert res.status_code == 409 and "Check the file again" in res.json()["detail"]["message"]
    assert (await db_session.execute(select(func.count()).select_from(Expense))).scalar_one() == 0


async def test_a_cost_may_have_no_project_customer_and_errors_name_the_row(async_client, world):
    _, _, projects = world
    projects.errors("PRJ-BAD", row_no=5)
    job = await started(async_client, COSTS, 2, projects.id)
    rows = await check(async_client, COSTS, job["id"], [cost("C1", "PRJ-BAD"), cost("C2", "NOPE")])
    assert [r["action"] for r in rows] == ["error", "error"]
    assert "Row 5" in rows[0]["errors"][0]["message"]


async def test_costs_with_gaps_and_a_late_line_number(async_client, world):
    _, _, projects = world
    job = await started(async_client, COSTS, 2)
    body = {"rows": [{"row_no": n, "values": cost(f"C{n}", "PRJ-OLD")} for n in (3, 10_001)]}
    res = await async_client.post(f"{COSTS}/{job['id']}/rows", json=body)
    assert res.status_code == 200, res.text
    assert (await run(async_client, COSTS, job["id"])).json()["created"] == 2


async def test_old_cost_import_behaviour_without_the_option(async_client, world):
    job = await started(async_client, COSTS, 1)
    assert job["project_import_id"] is None
    assert (await check(async_client, COSTS, job["id"], [cost("C1", "PRJ-OLD")]))[0]["action"] == "create"
    assert (await run(async_client, COSTS, job["id"])).json()["created"] == 1


# ---------------------------------------------------------------------------------------------------------------------
# The status routes Revenue reads
# ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind, url, path, body", [("payments", PAYMENTS, "payment-imports", payment("R1", "PRJ-OLD")), ("costs", COSTS, "expense-imports", cost("C1", "PRJ-OLD"))])
async def test_the_status_route_gives_state_and_counts_only(async_client, world, kind, url, path, body):
    mine = await started(async_client, url, 2)
    await check(async_client, url, mine["id"], [body, {**body, "project_code": "NOPE", "reference": "X2"}])
    params = {"organization_id": str(TEST_ORG_ID), "id": [mine["id"], str(uuid.uuid4())]}
    res = await async_client.get(f"{INTERNAL}/{path}/status", params=params, headers=HEADERS)
    assert res.status_code == 200
    assert res.json() == {"data": [{
        "id": mine["id"], "kind": kind, "status": "checking", "total_rows": 2, "checked_rows": 2, "error_rows": 1,
        "created": 0, "updated": 0, "skipped": 0, "failure": None,
    }]}
    other_org = await async_client.get(f"{INTERNAL}/{path}/status", params={**params, "organization_id": str(OTHER_ORG_ID)}, headers=HEADERS)
    assert other_org.status_code == 200 and other_org.json() == {"data": []}  # like an import that does not exist
    assert (await async_client.get(f"{INTERNAL}/{path}/status", params=params)).status_code == 403
    too_many = {"organization_id": str(TEST_ORG_ID), "id": [str(uuid.uuid4()) for _ in range(201)]}
    assert (await async_client.get(f"{INTERNAL}/{path}/status", params=too_many, headers=HEADERS)).status_code == 422


# ---------------------------------------------------------------------------------------------------------------------
# The real client of Delivery's answer
# ---------------------------------------------------------------------------------------------------------------------


def delivery_answer(codes: list[str]) -> dict:
    """Exactly the shape Delivery's /internal/project-imports/{id}/resolve test asserts."""
    return {
        "import_id": str(uuid.uuid4()), "import_status": "imported", "total_rows": 5, "checked_rows": 5,
        "data": [
            {"code": c, "status": "exists", "row_no": 2, "work_unit_id": str(uuid.uuid4()), "project_code": c.upper(),
             "project_name": "Site", "currency": "INR", "client_id": str(uuid.uuid4()), "customer_pending": False, "message": None}
            for c in codes
        ],
    }


async def test_the_real_delivery_client_asks_in_batches_of_200_and_reads_the_answer():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=delivery_answer(request.url.params.get_list("code")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://delivery") as http:
        client = DeliveryClient(http, "tok")
        import_id = uuid.uuid4()
        answer = await client.project_import(TEST_ORG_ID, import_id, [f"p-{i}" for i in range(450)] + [" P-1 "])
        state_only = await client.project_import(TEST_ORG_ID, import_id, [])
    assert [len(c.url.params.get_list("code")) for c in calls] == [200, 200, 50, 0]
    assert all(c.headers["X-FBOS-Internal-Token"] == "tok" and c.url.params["organization_id"] == str(TEST_ORG_ID) for c in calls)
    assert calls[0].url.path == f"/api/delivery/v1/internal/project-imports/{import_id}/resolve"
    said = answer.codes["p-7"]
    assert (said.status, said.row_no, said.project_code, said.project_name) == ("exists", 2, "P-7", "Site")
    assert said.project_id is not None and said.client_id is not None and said.customer_pending is False
    assert len(answer.codes) == 450 and answer.import_status == "imported" and state_only.codes == {}


@pytest.mark.parametrize("status_code, error", [(404, ProjectImportNotFoundError), (500, DeliveryUnavailableError), (422, DeliveryUnavailableError)])
async def test_the_real_delivery_client_turns_a_404_and_an_outage_into_clear_errors(status_code, error):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status_code, json={})), base_url="http://delivery") as http:
        with pytest.raises(error):
            await DeliveryClient(http, "tok").project_import(TEST_ORG_ID, uuid.uuid4(), ["P-1"])

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken), base_url="http://delivery") as http:
        with pytest.raises(DeliveryUnavailableError):
            await DeliveryClient(http, "tok").project_import(TEST_ORG_ID, uuid.uuid4(), ["P-1"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"nope": 1})), base_url="http://delivery") as http:
        with pytest.raises(DeliveryUnavailableError):  # an answer of another shape is never read as "not in the file"
            await DeliveryClient(http, "tok").project_import(TEST_ORG_ID, uuid.uuid4(), ["P-1"])


@pytest.mark.parametrize("url,body", [(PAYMENTS, payment), (COSTS, cost)])
async def test_a_row_may_name_the_project_by_the_reference_the_file_gives_it(async_client, world, url, body):
    """The projects import also knows a project by its external reference; what is looked up again at run is its real code."""
    _, existing, projects = world
    projects.status = "imported"
    projects._put(
        "OLD-77", status="exists", row_no=3, project_id=existing.id, project_code="PRJ-OLD", project_name="Old site",
        client_id=existing.client_id,
    )
    job = await started(async_client, url, 1, projects.id)
    [row] = await check(async_client, url, job["id"], [body("R1", "old-77")])
    assert row["action"] == "create" and row["project_code"] == "PRJ-OLD"
    done = await run(async_client, url, job["id"])
    assert done.status_code == 200, done.text
    assert done.json()["created"] == 1
