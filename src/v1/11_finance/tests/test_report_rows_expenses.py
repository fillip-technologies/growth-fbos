"""Internal expense report rows (`GET /internal/report-rows/expenses`) for RB-4d."""
from datetime import date
from decimal import Decimal
import uuid

import httpx
import pytest

from database.session import get_db
from dependencies import get_delivery_client, get_identity_client
from main import app
from models.finance import Expense, ExpenseCategory
from services.delivery_client import WORK_UNIT_NAMES_PATH, DeliveryClient
from services.identity_client import GRANTS_PATH, ORG_UNITS_PATH, PEOPLE_NAMES_PATH, IdentityClient
from tests.conftest import OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/finance/v1"
EXPENSE_ROWS = f"{BASE}/internal/report-rows/expenses"

EXPECTED_COLUMNS = {
    "expense_date",
    "category_name",
    "description",
    "vendor_name",
    "amount",
    "tax_amount",
    "currency",
    "project_name",
    "department_name",
    "approval_status",
    "payment_status",
    "paid_on",
    "submitted_by_name",
}


async def _seed_expenses(db_session):
    cat_travel = ExpenseCategory(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="travel",
        name="Travel & Lodging",
        is_builtin=True,
    )
    cat_soft = ExpenseCategory(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="software",
        name="Software Subscriptions",
        is_builtin=True,
    )
    cat_other = ExpenseCategory(
        id=uuid.uuid4(),
        organization_id=OTHER_ORG_ID,
        code="other",
        name="Other",
        is_builtin=True,
    )
    db_session.add_all([cat_travel, cat_soft, cat_other])
    await db_session.flush()

    dept_eng = uuid.UUID("00000000-0000-0000-0000-00000000d001")
    dept_sales = uuid.UUID("00000000-0000-0000-0000-00000000d002")
    proj_cloud = uuid.UUID("00000000-0000-0000-0000-00000000f001")
    alice = uuid.UUID("00000000-0000-0000-0000-00000000a001")
    bob = uuid.UUID("00000000-0000-0000-0000-00000000b001")

    exp1 = Expense(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=TEST_ORG_ID,
        category_id=cat_travel.id,
        description="Flight to Bengaluru",
        vendor_name="IndiGo",
        expense_date=date(2026, 10, 5),
        amount=Decimal("12000.00"),
        tax_amount=Decimal("600.00"),
        currency="INR",
        payment_status="paid",
        paid_on=date(2026, 10, 8),
        work_unit_id=proj_cloud,
        org_unit_id=dept_eng,
        approval_status="approved",
        created_by=alice,
    )
    exp2 = Expense(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        organization_id=TEST_ORG_ID,
        category_id=cat_soft.id,
        description="CRM renewal",
        vendor_name="Zoho",
        expense_date=date(2026, 10, 20),
        amount=Decimal("5000.00"),
        tax_amount=Decimal("900.00"),
        currency="INR",
        payment_status="unpaid",
        paid_on=None,
        work_unit_id=None,
        org_unit_id=dept_sales,
        approval_status="pending_approval",
        created_by=bob,
    )
    exp_other = Expense(
        id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        organization_id=OTHER_ORG_ID,
        category_id=cat_other.id,
        description="Secret Other Org",
        vendor_name="Secret",
        expense_date=date(2026, 10, 5),
        amount=Decimal("999.00"),
        tax_amount=Decimal("0.00"),
        currency="INR",
        payment_status="paid",
        approval_status="approved",
        created_by=alice,
    )
    db_session.add_all([exp1, exp2, exp_other])
    await db_session.commit()
    return {"dept_eng": dept_eng, "dept_sales": dept_sales, "proj_cloud": proj_cloud, "alice": alice, "bob": bob}


async def test_expense_rows_permissions_own_only_readable_names_and_paging(db_session):
    seeded = await _seed_expenses(db_session)
    full_reader = TEST_USER_ID
    no_access = uuid.UUID("00000000-0000-0000-0000-000000000999")
    alice = seeded["alice"]
    bob = seeded["bob"]
    dept_eng = seeded["dept_eng"]
    dept_sales = seeded["dept_sales"]
    proj_cloud = seeded["proj_cloud"]

    async def override_db():
        yield db_session

    def identity(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANTS_PATH:
            uid = request.url.params["user_id"]
            if uid == str(full_reader):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "finance.expense.read", "scope_path": None, "self_only": False}],
                        "own_records_only": [],
                        "unit_scopes": {},
                    },
                )
            if uid == str(alice):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "finance.expense.read", "scope_path": None, "self_only": True}],
                        "own_records_only": ["finance.expense.read"],
                        "unit_scopes": {},
                    },
                )
            if uid == str(bob):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "finance.expense.read", "scope_path": f"/{dept_sales}/", "self_only": False}],
                        "own_records_only": [],
                        "unit_scopes": {"finance.expense.read": [str(dept_sales)]},
                    },
                )
            return httpx.Response(
                200,
                json={"user_id": uid, "organization_id": str(TEST_ORG_ID), "is_superuser": False, "grants": []},
            )
        if request.url.path == ORG_UNITS_PATH:
            units = {
                str(dept_eng): {"id": str(dept_eng), "code": "ENG", "name": "Engineering", "status": "active"},
                str(dept_sales): {"id": str(dept_sales), "code": "SALES", "name": "Sales Team", "status": "active"},
            }
            return httpx.Response(
                200,
                json={"data": [units[uid] for uid in request.url.params.get_list("unit_id") if uid in units]},
            )
        if request.url.path == PEOPLE_NAMES_PATH:
            people_map = {str(alice): "Alice Rao", str(bob): "Bob Roy"}
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": uid, "name": people_map[uid]}
                        for uid in request.url.params.get_list("user_id")
                        if uid in people_map
                    ]
                },
            )
        raise AssertionError(f"Unexpected identity path {request.url.path}")

    def delivery(request: httpx.Request) -> httpx.Response:
        assert request.url.path == WORK_UNIT_NAMES_PATH
        return httpx.Response(200, json={"data": [{"id": str(proj_cloud), "name": "Cloud ERP"}]})

    id_http = httpx.AsyncClient(transport=httpx.MockTransport(identity), base_url="http://identity")
    del_http = httpx.AsyncClient(transport=httpx.MockTransport(delivery), base_url="http://delivery")
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")
    app.dependency_overrides[get_delivery_client] = lambda: DeliveryClient(del_http, "internal-secret")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # No finance.expense.read -> 403
            denied = await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(no_access)})
            assert denied.status_code == 403

            # Own-records-only user (Alice) sees only her own expense
            alice_res = await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(alice)})
            assert alice_res.status_code == 200, alice_res.text
            assert [r["description"] for r in alice_res.json()["rows"]] == ["Flight to Bengaluru"]

            # Unit-scoped user (Bob) sees Sales Team expense only
            bob_res = await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(bob)})
            assert bob_res.status_code == 200
            assert [r["description"] for r in bob_res.json()["rows"]] == ["CRM renewal"]

            # Exact parity with GET /expenses list screen under own_records_only and unit_scopes
            from services.identity_client import ACTOR_PATH

            def _actor_handler(uid: uuid.UUID, codes: list[str], own_only: list[str], u_scopes: dict):
                def _handler(request: httpx.Request) -> httpx.Response:
                    if request.url.path == ACTOR_PATH:
                        return httpx.Response(
                            200,
                            json={
                                "user_id": str(uid),
                                "organization_id": str(TEST_ORG_ID),
                                "user_type": "employee",
                                "name": "User",
                                "is_superuser": False,
                                "permissions": codes,
                                "own_records_only": own_only,
                                # Identity names the units only when asked (`with_units=true`), as live.
                                "unit_scopes": u_scopes if request.url.params.get("with_units") == "true" else None,
                                "member_unit_ids": [],
                            },
                        )
                    return identity(request)

                return _handler

            for uid, own_only, u_scopes, expected_descs in (
                (alice, ["finance.expense.read"], {}, {"Flight to Bengaluru"}),
                (bob, [], {"finance.expense.read": [str(dept_sales)]}, {"CRM renewal"}),
                (full_reader, [], {}, {"Flight to Bengaluru", "CRM renewal"}),
            ):
                list_http = httpx.AsyncClient(
                    transport=httpx.MockTransport(_actor_handler(uid, ["finance.expense.read"], own_only, u_scopes)),
                    base_url="http://identity",
                )
                id_client = IdentityClient(list_http, "internal-secret")
                app.dependency_overrides[get_identity_client] = (lambda c: (lambda: c))(id_client)
                list_res = await client.get(f"{BASE}/expenses", headers={"Authorization": "Bearer t"})
                assert list_res.status_code == 200
                rep_res = await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(uid)})
                assert {e["description"] for e in list_res.json()["data"]} == {r["description"] for r in rep_res.json()["rows"]} == expected_descs
                await list_http.aclose()
            app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")

            # Full reader sees both org expenses across pages and never other org's expense
            p1 = await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "limit": 1})
            assert p1.status_code == 200
            r1 = p1.json()["rows"][0]
            assert set(r1.keys()) == EXPECTED_COLUMNS
            assert r1["description"] == "Flight to Bengaluru"
            assert r1["category_name"] == "Travel & Lodging"
            assert r1["department_name"] == "Engineering"
            assert r1["project_name"] == "Cloud ERP"
            assert r1["submitted_by_name"] == "Alice Rao"
            assert r1["amount"] == 12000.0
            assert r1["tax_amount"] == 600.0

            p2 = await client.get(
                EXPENSE_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "after": p1.json()["next_after"], "limit": 1},
            )
            assert [r["description"] for r in p2.json()["rows"]] == ["CRM renewal"]
            assert p2.json()["next_after"] is None

            # Filters: category, department, project, status, date range
            assert [
                r["description"]
                for r in (
                    await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "category": "software"})
                ).json()["rows"]
            ] == ["CRM renewal"]
            assert [
                r["description"]
                for r in (
                    await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "department": "engineering"})
                ).json()["rows"]
            ] == ["Flight to Bengaluru"]
            assert [
                r["description"]
                for r in (
                    await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "project": "cloud"})
                ).json()["rows"]
            ] == ["Flight to Bengaluru"]
            assert [
                r["description"]
                for r in (
                    await client.get(EXPENSE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "status": "approved"})
                ).json()["rows"]
            ] == ["Flight to Bengaluru"]

            # Unknown source 404, limit > 1000 -> 422, reversed dates -> 422
            assert (
                await client.get(
                    f"{BASE}/internal/report-rows/sales",
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader)},
                )
            ).status_code == 404
            assert (
                await client.get(
                    EXPENSE_ROWS,
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(full_reader), "limit": 1001},
                )
            ).status_code == 422
            assert (
                await client.get(
                    EXPENSE_ROWS,
                    params={
                        "organization_id": str(TEST_ORG_ID),
                        "user_id": str(full_reader),
                        "from_date": "2026-10-25",
                        "to_date": "2026-10-01",
                    },
                )
            ).status_code == 422
    finally:
        await id_http.aclose()
        await del_http.aclose()
        app.dependency_overrides.clear()
