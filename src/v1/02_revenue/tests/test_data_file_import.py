"""
The record of a file that holds several kinds of data: who may start it and attach parts, that its state comes from the
owning services and not from the browser, that nobody learns about parts they may not use, that it survives a browser
that closed, and that a service that cannot answer is a 503 and never a guess.
"""
from datetime import datetime, timedelta
import uuid

import httpx
import pytest

from dependencies import get_delivery_client
from exceptions import DeliveryServiceUnavailableError
from main import app
import permissions
from services import data_file_import
from services.data_file_import import PartView, derive_status
from tests.conftest import TEST_ORG_ID
from tests.test_client_import import check, start as start_customers
from tests.test_permissions import client_as  # noqa: F401
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio

FILES = f"{BASE}/data-file-imports"
NOW = datetime(2026, 12, 27, 12, 0)


def view(kind: str, status: str, total: int = 3, checked: int = 3) -> PartView:
    return PartView(kind, total, uuid.uuid4(), status, total, checked, 0, 0, 0, 0, None)


@pytest.fixture
def delivery(fake_delivery):
    app.dependency_overrides[get_delivery_client] = lambda: fake_delivery
    return fake_delivery


async def start_file(client, total_rows: int = 10) -> dict:
    res = await client.post(FILES, json={"file_name": "everything.csv", "total_rows": total_rows})
    assert res.status_code == 201, res.text
    return res.json()


async def attach(client, file_id: str, kind: str, import_id, row_count: int = 1) -> httpx.Response:
    return await client.post(f"{FILES}/{file_id}/parts", json={"kind": kind, "row_count": row_count, "import_id": str(import_id)})


@pytest.mark.parametrize(
    "parts, importing, expected",
    [
        ([], None, "checking"),
        ([view("customers", "checking", 3, 2)], None, "checking"),
        ([view("customers", "checking"), view("payments", "checking")], None, "ready"),
        ([view("customers", "imported"), view("payments", "imported")], None, "imported"),
        ([view("customers", "imported"), view("payments", "checking")], None, "partly imported"),
        ([view("customers", "imported"), view("payments", "failed")], None, "partly imported"),
        ([view("customers", "failed"), view("payments", "checking")], None, "failed"),
        ([view("customers", "missing")], None, "failed"),
        ([view("customers", "checking"), view("payments", "checking")], NOW - timedelta(minutes=2), "importing"),
        ([view("customers", "imported"), view("payments", "checking")], NOW - timedelta(minutes=2), "importing"),
        # the browser's word is not enough once it is old, or against a failure
        ([view("customers", "imported"), view("payments", "checking")], NOW - timedelta(minutes=16), "partly imported"),
        ([view("customers", "imported"), view("payments", "failed")], NOW - timedelta(minutes=2), "partly imported"),
        # saying it is importing changes nothing when nothing is checked yet
        ([view("customers", "checking", 3, 1)], NOW - timedelta(minutes=2), "checking"),
    ],
)
async def test_status_is_worked_out_from_the_parts(parts, importing, expected):
    assert derive_status(parts, importing, NOW) == expected


async def test_a_file_record_is_started_by_anyone_who_may_import_one_kind(client_as, delivery):
    for code in (permissions.CLIENT_IMPORT, permissions.DELIVERY_WORK_UNIT_IMPORT, permissions.FINANCE_PAYMENT_IMPORT, permissions.FINANCE_EXPENSE_IMPORT):
        res = await client_as(code).post(FILES, json={"file_name": "f.csv", "total_rows": 5})
        assert res.status_code == 201, code
    refused = await client_as("revenue.client.read").post(FILES, json={"file_name": "f.csv", "total_rows": 5})
    assert refused.status_code == 403
    assert (await client_as("revenue.client.read").get(FILES)).status_code == 403


async def test_a_new_record_has_no_parts_and_stores_no_rows(async_client, delivery):
    created = await start_file(async_client)
    assert created["status"] == "checking" and created["parts"] == [] and created["total_rows"] == 10
    assert set(created) == {"id", "file_name", "total_rows", "status", "started_by", "started_at", "updated_at", "parts", "version"}
    assert (await async_client.get(f"{FILES}/{created['id']}")).json()["id"] == created["id"]


async def test_each_part_is_attached_with_the_state_the_owning_service_reports(async_client, delivery, fake_finance):
    file = await start_file(async_client)
    customers = await start_customers(async_client, 2)
    projects, team, payments, costs = (uuid.uuid4() for _ in range(4))
    delivery.add_import(projects, "projects", total_rows=4, checked_rows=1)
    delivery.add_import(team, "team", total_rows=2, error_rows=1)
    fake_finance.add_import("payments", payments, total_rows=5)
    fake_finance.add_import("costs", costs, total_rows=6)

    assert (await attach(async_client, file["id"], "customers", customers["id"], 2)).status_code == 200
    assert (await attach(async_client, file["id"], "projects", projects, 4)).status_code == 200
    assert (await attach(async_client, file["id"], "team", team, 2)).status_code == 200
    assert (await attach(async_client, file["id"], "payments", payments, 5)).status_code == 200
    body = (await attach(async_client, file["id"], "costs", costs, 6)).json()

    assert [p["kind"] for p in body["parts"]] == ["customers", "projects", "payments", "team", "costs"]
    by_kind = {p["kind"]: p for p in body["parts"]}
    assert by_kind["projects"]["checked_rows"] == 1 and by_kind["team"]["error_rows"] == 1
    assert set(by_kind["payments"]) == {
        "kind", "row_count", "import_id", "status", "total_rows", "checked_rows", "error_rows", "created", "updated", "skipped", "failure",
    }
    assert body["status"] == "checking"  # customers and projects are not fully checked


async def test_status_follows_the_services_not_the_browser(async_client, delivery, fake_finance):
    file = await start_file(async_client)
    projects, payments = uuid.uuid4(), uuid.uuid4()
    delivery.add_import(projects, "projects", total_rows=2)
    fake_finance.add_import("payments", payments, total_rows=3)
    await attach(async_client, file["id"], "projects", projects, 2)
    await attach(async_client, file["id"], "payments", payments, 3)
    assert (await async_client.get(f"{FILES}/{file['id']}")).json()["status"] == "ready"

    delivery.add_import(projects, "projects", status="imported", total_rows=2, created=2)
    assert (await async_client.get(f"{FILES}/{file['id']}")).json()["status"] == "partly imported"

    # the browser claiming it is importing is believed for a while ...
    said = await async_client.patch(f"{FILES}/{file['id']}", json={"importing": True})
    assert said.json()["status"] == "importing"
    # ... but not when Money says the part failed
    fake_finance.add_import("payments", payments, status="failed", total_rows=3, failure="The import stopped and nothing was imported.")
    assert (await async_client.get(f"{FILES}/{file['id']}")).json()["status"] == "partly imported"

    fake_finance.add_import("payments", payments, status="imported", total_rows=3, created=3)
    assert (await async_client.get(f"{FILES}/{file['id']}")).json()["status"] == "imported"
    listed = (await async_client.get(FILES)).json()
    assert [f["status"] for f in listed] == ["imported"]


async def test_the_record_is_enough_to_carry_on_after_the_browser_closed(async_client, delivery):
    file = await start_file(async_client)
    projects = uuid.uuid4()
    delivery.add_import(projects, "projects", total_rows=2, checked_rows=2)
    await attach(async_client, file["id"], "projects", projects, 2)
    # a new session knows nothing but the record's id
    again = (await async_client.get(f"{FILES}/{file['id']}")).json()
    assert again["parts"][0]["import_id"] == str(projects) and again["status"] == "ready"


async def test_an_import_that_does_not_exist_or_has_another_size_is_refused(async_client, delivery):
    file = await start_file(async_client)
    missing = await attach(async_client, file["id"], "projects", uuid.uuid4())
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "DATA_FILE_PART_NOT_FOUND"

    projects = uuid.uuid4()
    delivery.add_import(projects, "projects", total_rows=4)
    wrong_size = await attach(async_client, file["id"], "projects", projects, 3)
    assert wrong_size.status_code == 422 and wrong_size.json()["detail"]["code"] == "DATA_FILE_PART_MISMATCH"

    team = uuid.uuid4()
    delivery.add_import(team, "team", total_rows=1)
    as_projects = await attach(async_client, file["id"], "projects", team, 1)  # a team import is not the projects
    assert as_projects.status_code == 404


async def test_naming_a_part_again_replaces_it_until_it_has_been_imported(async_client, delivery):
    file = await start_file(async_client)
    first, second, third = (uuid.uuid4() for _ in range(3))
    for import_id in (first, second, third):
        delivery.add_import(import_id, "projects", total_rows=1)
    await attach(async_client, file["id"], "projects", first)
    same = await attach(async_client, file["id"], "projects", first)
    assert same.status_code == 200 and len(same.json()["parts"]) == 1
    swapped = (await attach(async_client, file["id"], "projects", second)).json()
    assert [p["import_id"] for p in swapped["parts"]] == [str(second)]

    delivery.add_import(second, "projects", status="imported", total_rows=1, created=1)
    refused = await attach(async_client, file["id"], "projects", third)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "DATA_FILE_PART_ALREADY_IMPORTED"


async def test_each_part_needs_its_own_permission_and_hidden_parts_are_not_shown(client_as, delivery, fake_finance):
    admin = client_as(*data_file_import.ANY_IMPORT_PERMISSION)
    file = await start_file(admin)
    projects, payments = uuid.uuid4(), uuid.uuid4()
    delivery.add_import(projects, "projects", total_rows=2)
    fake_finance.add_import("payments", payments, total_rows=3)
    await attach(admin, file["id"], "projects", projects, 2)
    await attach(admin, file["id"], "payments", payments, 3)
    fake_finance.add_import("payments", payments, status="imported", total_rows=3, created=3)

    accountant = client_as(permissions.FINANCE_PAYMENT_IMPORT)
    refused = await attach(accountant, file["id"], "projects", projects, 2)
    assert refused.status_code == 403 and refused.json()["detail"]["meta"]["required_permission"] == permissions.DELIVERY_WORK_UNIT_IMPORT

    # the other kind is not mentioned, and the status counts only what is shown
    seen = (await accountant.get(f"{FILES}/{file['id']}")).json()
    assert [p["kind"] for p in seen["parts"]] == ["payments"]
    assert seen["status"] == "imported"
    assert str(projects) not in (await accountant.get(FILES)).text


async def test_a_service_that_cannot_answer_is_a_503_not_a_missing_part(async_client, delivery, fake_finance):
    file = await start_file(async_client)
    projects, payments = uuid.uuid4(), uuid.uuid4()
    delivery.add_import(projects, "projects", total_rows=2)
    fake_finance.add_import("payments", payments, total_rows=3)
    await attach(async_client, file["id"], "projects", projects, 2)
    await attach(async_client, file["id"], "payments", payments, 3)

    delivery.imports_down = True
    down = await async_client.get(f"{FILES}/{file['id']}")
    assert down.status_code == 503 and down.json()["detail"]["code"] == "DELIVERY_SERVICE_UNAVAILABLE"
    assert (await async_client.get(FILES)).status_code == 503
    delivery.imports_down = False

    fake_finance.down = True
    assert (await async_client.get(f"{FILES}/{file['id']}")).status_code == 503
    fake_finance.down = False
    assert (await async_client.get(f"{FILES}/{file['id']}")).status_code == 200


async def test_a_part_the_service_no_longer_knows_makes_the_file_failed(async_client, delivery):
    file = await start_file(async_client)
    projects = uuid.uuid4()
    delivery.add_import(projects, "projects", total_rows=1)
    await attach(async_client, file["id"], "projects", projects, 1)
    del delivery.imports[projects]
    body = (await async_client.get(f"{FILES}/{file['id']}")).json()
    assert body["status"] == "failed" and body["parts"][0]["status"] == "missing"


async def test_another_companys_record_is_not_found(async_client, delivery):
    file = await start_file(async_client)
    other = {"X-Organization-Id": str(uuid.uuid4())}
    assert (await async_client.get(f"{FILES}/{file['id']}", headers=other)).status_code == 404
    assert (await async_client.get(FILES, headers=other)).json() == []
    assert (await async_client.patch(f"{FILES}/{file['id']}", json={"importing": True}, headers=other)).status_code == 404
    assert (await attach(async_client, file["id"], "customers", uuid.uuid4())).status_code == 404  # no such import


async def test_the_real_clients_read_the_services_answers(delivery, fake_finance):
    """The shape the owning services answer with (their own tests assert it too) is what the real clients parse."""
    import json
    from services.delivery_client import DeliveryClient
    from services.finance_client import FinanceClient

    import_id = str(uuid.uuid4())
    answer = {"id": import_id, "kind": "team", "status": "imported", "total_rows": 4, "checked_rows": 4, "error_rows": 0,
              "created": 3, "updated": 1, "skipped": 0, "failure": None}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=json.dumps({"data": [answer]}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://svc") as http:
        found = await DeliveryClient(http, "tok").project_import_statuses(TEST_ORG_ID, [uuid.UUID(import_id)])
        paid = await FinanceClient(http, "tok").import_statuses("payments", TEST_ORG_ID, [uuid.UUID(import_id)])
    assert found[uuid.UUID(import_id)].kind == "team" and found[uuid.UUID(import_id)].updated == 1
    assert paid[uuid.UUID(import_id)].created == 3
    assert [r.url.path for r in seen] == [
        "/api/delivery/v1/internal/project-imports/status", "/api/finance/v1/internal/payment-imports/status",
    ]
    assert all(r.headers["X-FBOS-Internal-Token"] == "tok" and r.url.params["organization_id"] == str(TEST_ORG_ID) for r in seen)
