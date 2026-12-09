"""Internal sales report rows (`GET /internal/report-rows/sales`) for RB-4a."""
from datetime import date, timedelta
import uuid

import httpx
import pytest

from database.session import get_db_session
from dependencies import get_delivery_client, get_identity_client
from main import app
from models.client import Client
from models.invoice import Invoice
from services.delivery_client import DeliveryClient
from services.identity_client import GRANTS_PATH, IdentityClient
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"
SALES_ROWS = f"{BASE}/internal/report-rows/sales"

EXPECTED_COLUMNS = {
    "invoice_no",
    "doc_type",
    "customer_name",
    "project_name",
    "issue_date",
    "due_date",
    "currency",
    "taxable_total",
    "igst_total",
    "cgst_total",
    "sgst_total",
    "grand_total",
    "amount_settled",
    "balance_due",
    "status",
    "days_overdue",
}


async def _seed_invoices(db_session) -> dict:
    c_acme = Client(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="ACME",
        name="Acme Corp",
        legal_name="Acme Corporation Pvt Ltd",
        client_type="enterprise",
        owner_user_id=TEST_USER_ID,
        status="active",
    )
    c_beta = Client(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="BETA",
        name="Beta Foods",
        client_type="smb",
        owner_user_id=TEST_USER_ID,
        status="active",
    )
    other_org = uuid.uuid4()
    c_other = Client(
        id=uuid.uuid4(),
        organization_id=other_org,
        code="OTH",
        name="Other Org Client",
        client_type="enterprise",
        owner_user_id=TEST_USER_ID,
        status="active",
    )
    db_session.add_all([c_acme, c_beta, c_other])
    await db_session.flush()

    project_id = uuid.uuid4()
    overdue_due = date.today() - timedelta(days=5)
    inv1 = Invoice(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=TEST_ORG_ID,
        invoice_no="INV-2026-001",
        doc_type="tax_invoice",
        work_unit_id=project_id,
        client_id=c_acme.id,
        issue_date=date(2026, 10, 1),
        due_date=overdue_due,
        supplier_gstin="29AABCF9876L1Z5",
        place_of_supply="Karnataka",
        currency="INR",
        taxable_total=1000,
        igst_total=0,
        cgst_total=90,
        sgst_total=90,
        grand_total=1180,
        amount_settled=180,
        balance_due=1000,
        status="overdue",
    )
    inv2 = Invoice(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        organization_id=TEST_ORG_ID,
        invoice_no="INV-2026-002",
        doc_type="tax_invoice",
        work_unit_id=None,
        client_id=c_beta.id,
        issue_date=date(2026, 10, 15),
        due_date=date(2026, 11, 15),
        supplier_gstin="29AABCF9876L1Z5",
        place_of_supply="Karnataka",
        currency="INR",
        taxable_total=500,
        igst_total=90,
        cgst_total=0,
        sgst_total=0,
        grand_total=590,
        amount_settled=590,
        balance_due=0,
        status="paid",
    )
    inv_other = Invoice(
        id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        organization_id=other_org,
        invoice_no="INV-OTH-001",
        doc_type="tax_invoice",
        client_id=c_other.id,
        issue_date=date(2026, 10, 10),
        supplier_gstin="29AABCF9876L1Z5",
        place_of_supply="Karnataka",
        currency="INR",
        grand_total=999,
        status="issued",
    )
    db_session.add_all([inv1, inv2, inv_other])
    await db_session.commit()
    return {"acme": c_acme, "beta": c_beta, "project_id": project_id, "other_org": other_org}


def _wire_clients(db_session, identity_handler, delivery_handler):
    async def override_db():
        yield db_session

    id_http = httpx.AsyncClient(transport=httpx.MockTransport(identity_handler), base_url="http://identity")
    del_http = httpx.AsyncClient(transport=httpx.MockTransport(delivery_handler), base_url="http://delivery")
    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")
    app.dependency_overrides[get_delivery_client] = lambda: DeliveryClient(del_http, "internal-secret")
    return id_http, del_http


async def test_sales_rows_permissions_visibility_names_and_pagination(db_session):
    seeded = await _seed_invoices(db_session)
    reader_id = TEST_USER_ID
    no_access_id = uuid.uuid4()
    seen_calls: list[dict] = []

    def identity(request: httpx.Request) -> httpx.Response:
        assert request.url.path == GRANTS_PATH
        assert request.headers["x-fbos-internal-token"] == "internal-secret"
        uid = request.url.params["user_id"]
        seen_calls.append(dict(request.url.params))
        if uid == str(reader_id):
            return httpx.Response(
                200,
                json={
                    "user_id": str(reader_id),
                    "organization_id": str(TEST_ORG_ID),
                    "is_superuser": False,
                    "grants": [{"permission": "revenue.invoice.read", "scope_path": None, "self_only": False}],
                },
            )
        return httpx.Response(
            200,
            json={
                "user_id": str(no_access_id),
                "organization_id": str(TEST_ORG_ID),
                "is_superuser": False,
                "grants": [{"permission": "revenue.lead.read", "scope_path": None, "self_only": False}],
            },
        )

    def delivery(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/delivery/v1/internal/work-units/names"
        return httpx.Response(
            200,
            json={"data": [{"id": str(seeded["project_id"]), "name": "Cloud Migration"}]},
        )

    id_http, del_http = _wire_clients(db_session, identity, delivery)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # Outsider without revenue.invoice.read is refused with 403 (same as GET /invoices)
            denied = await client.get(
                SALES_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(no_access_id)},
            )
            assert denied.status_code == 403
            assert denied.json()["detail"]["meta"]["required_permission"] == "revenue.invoice.read"

            # Page 1 (limit=1) -> inv1 + next_after cursor
            p1 = await client.get(
                SALES_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(reader_id), "limit": 1},
            )
            assert p1.status_code == 200, p1.text
            b1 = p1.json()
            assert len(b1["rows"]) == 1
            assert b1["next_after"] is not None
            row1 = b1["rows"][0]
            assert set(row1.keys()) == EXPECTED_COLUMNS
            assert row1["invoice_no"] == "INV-2026-001"
            assert row1["customer_name"] == "Acme Corp"
            assert row1["project_name"] == "Cloud Migration"
            assert row1["grand_total"] == 1180.0
            assert row1["balance_due"] == 1000.0
            assert row1["days_overdue"] == 5

            # Page 2 -> inv2 and next_after=None (other org's inv_other is never included)
            p2 = await client.get(
                SALES_ROWS,
                params={
                    "organization_id": str(TEST_ORG_ID),
                    "user_id": str(reader_id),
                    "after": b1["next_after"],
                    "limit": 1,
                },
            )
            assert p2.status_code == 200
            b2 = p2.json()
            assert len(b2["rows"]) == 1
            assert b2["next_after"] is None
            assert b2["rows"][0]["invoice_no"] == "INV-2026-002"
            assert b2["rows"][0]["customer_name"] == "Beta Foods"
            assert b2["rows"][0]["project_name"] is None
            assert b2["rows"][0]["days_overdue"] == 0

            # Filters: status, customer substring, issue date range
            by_customer = await client.get(
                SALES_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(reader_id), "customer": "acme"},
            )
            assert [r["invoice_no"] for r in by_customer.json()["rows"]] == ["INV-2026-001"]

            # Matches GET /invoices list screen rows for the same reader
            def _list_actor(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "user_id": str(reader_id),
                        "organization_id": str(TEST_ORG_ID),
                        "user_type": "employee",
                        "name": "Reader",
                        "is_superuser": False,
                        "permissions": ["revenue.invoice.read"],
                    },
                )

            id_list_http = httpx.AsyncClient(transport=httpx.MockTransport(_list_actor), base_url="http://identity")
            app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_list_http, "internal-secret")
            list_res = await client.get(f"{BASE}/invoices", headers={"Authorization": "Bearer t"})
            assert list_res.status_code == 200
            assert {r["invoice_no"] for r in list_res.json()["data"]} == {"INV-2026-001", "INV-2026-002"}
            await id_list_http.aclose()
            app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")

            by_date = await client.get(
                SALES_ROWS,
                params={
                    "organization_id": str(TEST_ORG_ID),
                    "user_id": str(reader_id),
                    "issue_from": "2026-10-10",
                    "issue_to": "2026-10-31",
                },
            )
            assert [r["invoice_no"] for r in by_date.json()["rows"]] == ["INV-2026-002"]

            # Unknown source -> 404; limit > 1000 -> 422; reversed dates -> 422
            assert (
                await client.get(
                    f"{BASE}/internal/report-rows/tasks",
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(reader_id)},
                )
            ).status_code == 404
            assert (
                await client.get(
                    SALES_ROWS,
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(reader_id), "limit": 1001},
                )
            ).status_code == 422
            assert (
                await client.get(
                    SALES_ROWS,
                    params={
                        "organization_id": str(TEST_ORG_ID),
                        "user_id": str(reader_id),
                        "issue_from": "2026-10-20",
                        "issue_to": "2026-10-01",
                    },
                )
            ).status_code == 422
    finally:
        await id_http.aclose()
        await del_http.aclose()
        app.dependency_overrides.clear()


async def test_sales_rows_survive_delivery_down_and_reject_identity_down(db_session):
    await _seed_invoices(db_session)

    def identity_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "user_id": str(TEST_USER_ID),
                "organization_id": str(TEST_ORG_ID),
                "is_superuser": False,
                "grants": [{"permission": "revenue.invoice.read", "scope_path": None, "self_only": False}],
            },
        )

    def delivery_down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    id_http, del_http = _wire_clients(db_session, identity_ok, delivery_down)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get(
                SALES_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(TEST_USER_ID)},
            )
            assert res.status_code == 200
            assert res.json()["rows"][0]["project_name"] is None
    finally:
        await id_http.aclose()
        await del_http.aclose()
        app.dependency_overrides.clear()

    def identity_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    id_http2, del_http2 = _wire_clients(db_session, identity_down, delivery_down)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get(
                SALES_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(TEST_USER_ID)},
            )
            assert res.status_code == 503
    finally:
        await id_http2.aclose()
        await del_http2.aclose()
        app.dependency_overrides.clear()
