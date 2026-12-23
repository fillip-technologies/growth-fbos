"""What the CRM asks of billing (Money plan phase 2): customer copies, tax, plan invoices, revenue figures."""
from datetime import date, timedelta
import uuid

import httpx
import pytest

from config import settings
from tests.conftest import ADDRESS, TEST_ORG_ID, TEST_USER_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue, key

pytestmark = pytest.mark.asyncio

INTERNAL = "/api/finance/v1/internal"
BASE = "/api/finance/v1"
TODAY = date.today()


def _customer_body(customer_id: str | None = None, version: int = 1, **fields) -> dict:
    import json

    return {
        "organization_id": str(TEST_ORG_ID), "id": customer_id or str(uuid.uuid4()), "code": "CL-0001", "name": "Acme",
        "legal_name": "Acme Pvt Ltd", "state_code": "29", "billing_address": json.dumps(ADDRESS), "version": version,
        "owner_user_id": str(TEST_USER_ID), **fields,
    }


def _plan_body(customer_body: dict, schedule_line_id: str | None = None) -> dict:
    return {
        "organization_id": str(TEST_ORG_ID), "user_id": str(TEST_USER_ID), "customer": customer_body,
        "contract_id": str(uuid.uuid4()), "schedule_line_id": schedule_line_id or str(uuid.uuid4()),
        "due_date": (TODAY + timedelta(days=15)).isoformat(),
        "lines": [{"description": "Milestone 1", "unit_price": "1000.00", "legacy_rate": "18"}],
    }


async def test_internal_routes_need_the_internal_token(async_client: httpx.AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    params = {"organization_id": str(TEST_ORG_ID)}
    assert (await async_client.get(f"{INTERNAL}/tax-registrations", params=params)).status_code == 403
    allowed = await async_client.get(f"{INTERNAL}/tax-registrations", params=params, headers={"X-FBOS-Internal-Token": "s3cret"})
    assert allowed.status_code == 200
    assert allowed.json()[0]["is_default"] is True


async def test_an_older_customer_version_never_overwrites_a_newer_copy(async_client: httpx.AsyncClient):
    body = _customer_body(version=3, name="Acme Three")
    assert (await async_client.post(f"{INTERNAL}/customers", json=body)).json()["source_version"] == 3
    older = await async_client.post(f"{INTERNAL}/customers", json={**body, "version": 2, "name": "Acme Two"})
    assert older.json()["source_version"] == 3
    gone = await async_client.delete(f"{INTERNAL}/customers/{body['id']}", params={"organization_id": str(TEST_ORG_ID)})
    assert gone.status_code == 204


async def test_tax_is_worked_out_on_the_organizations_setup(async_client: httpx.AsyncClient):
    res = await async_client.post(f"{INTERNAL}/tax/calculations", json={
        "organization_id": str(TEST_ORG_ID), "customer": _customer_body(), "tax_point_date": TODAY.isoformat(),
        "lines": [{"line_no": 1, "quantity": "1", "unit_price": "1000", "legacy_rate": "18"}],
    })
    assert res.status_code == 200, res.text
    result = res.json()["result"]
    assert (result["taxable_total"], result["tax_total"], result["grand_total"]) == ("1000.00", "180.00", "1180.00")
    assert {tax["component_code"] for tax in result["taxes"]} == {"CGST", "SGST"}

    snapshot = await async_client.get(f"{INTERNAL}/tax/snapshot", params={"organization_id": str(TEST_ORG_ID), "on": TODAY.isoformat()})
    assert snapshot.status_code == 200, snapshot.text


async def test_a_schedule_line_is_drafted_once(async_client: httpx.AsyncClient):
    body = _plan_body(_customer_body())
    first = await async_client.post(f"{INTERNAL}/invoices", json=body)
    assert first.status_code == 201, first.text
    assert first.json()["status"] == "draft" and first.json()["schedule_line_id"] == body["schedule_line_id"]
    again = await async_client.post(f"{INTERNAL}/invoices", json=body)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]

    facts = await async_client.get(
        f"{INTERNAL}/invoices", params={"organization_id": str(TEST_ORG_ID), "contract_id": body["contract_id"]}
    )
    assert [row["id"] for row in facts.json()["data"]] == [first.json()["id"]]


async def test_revenue_lines_and_receivables_for_the_business_summary(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer_id = customer(crm)
    offering = crm.add_offering(gst_code="18")
    invoice = await issue(async_client, await draft(async_client, customer_id, offering_id=offering))
    credit = await async_client.post(f"{BASE}/invoices/{invoice['id']}/credit-notes", json={"reason": "other"}, headers=key())
    assert credit.status_code == 201, credit.text
    await issue(async_client, await draft(async_client, customer_id, price=500.0))

    window = {"organization_id": str(TEST_ORG_ID), "from": (TODAY - timedelta(days=1)).isoformat(), "to": TODAY.isoformat()}
    lines = (await async_client.get(f"{INTERNAL}/revenue-lines", params=window)).json()
    assert sorted(row["taxable_total"] for row in lines["invoices"]) == ["-1000.00", "1000.00", "500.00"]
    assert {row["country"] for row in lines["invoices"]} == {"IN"}
    by_offering = [row for row in lines["lines"] if row["offering_id"] == offering]
    assert sorted(row["taxable_value"] for row in by_offering) == ["-1000.00", "1000.00"]

    owed = (await async_client.get(f"{INTERNAL}/receivables", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert (owed["outstanding"], owed["overdue"]) == ("590.00", "0.00")

    backwards = await async_client.get(f"{INTERNAL}/revenue-lines", params={**window, "from": TODAY.isoformat(), "to": "2000-01-01"})
    assert backwards.status_code == 422


async def test_journey_billing_and_search_hits(async_client: httpx.AsyncClient, crm: FakeCrm):
    from tests.test_finance_flow import pay

    customer_id = customer(crm)
    contract_id = crm.add_contract(customer_id)
    drafted = await async_client.post(f"{BASE}/invoices", json={
        "client_id": customer_id, "contract_id": contract_id,
        "lines": [{"description": "Consulting", "unit_price": {"amount": 1000.0, "currency": "INR"}}],
    })
    assert drafted.status_code == 201, drafted.text
    invoice = await issue(async_client, drafted.json())
    paid = await pay(async_client, customer_id, 500.0, invoice["id"], tds=100.0)
    assert paid.status_code == 201, paid.text
    loose = await issue(async_client, await draft(async_client, customer_id, price=10.0))

    params = {"organization_id": str(TEST_ORG_ID), "contract_id": contract_id, "invoice_id": loose["id"]}
    journey = (await async_client.get(f"{INTERNAL}/journey-billing", params=params)).json()
    assert [row["id"] for row in journey["invoices"]] == [invoice["id"], loose["id"]]
    assert journey["invoices"][0]["client_id"] == customer_id
    assert [(row["receipt_no"], row["applied"]) for row in journey["payments"]] == [(paid.json()["code"], "600.00")]

    hits = await async_client.get(f"{INTERNAL}/search-hits", params={
        "organization_id": str(TEST_ORG_ID), "q": invoice["invoice_no"][-4:], "kind": ["invoice", "payment"],
    })
    assert hits.status_code == 200, hits.text
    found = {(row["type"], row["id"]) for row in hits.json()["data"]}
    assert ("invoice", invoice["id"]) in found
    assert all(row["subtitle"] == "Acme" for row in hits.json()["data"])


async def test_customer_record_counts_block_the_crm_delete(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer_id = customer(crm)
    url = f"{INTERNAL}/customers/{customer_id}/record-counts"
    assert (await async_client.get(url, params={"organization_id": str(TEST_ORG_ID)})).json() == {
        "invoices": 0, "payments": 0, "collection_cases": 0, "tds_receivables": 0, "subscriptions": 0,
    }
    await draft(async_client, customer_id)
    assert (await async_client.get(url, params={"organization_id": str(TEST_ORG_ID)})).json()["invoices"] == 1


async def test_customer_versions_lists_only_the_asked_organization(async_client: httpx.AsyncClient):
    customer_id = str(uuid.uuid4())
    other_org = uuid.uuid4()
    other_id = uuid.uuid4()
    assert (await async_client.post(f"{INTERNAL}/customers", json=_customer_body(customer_id, version=4))).status_code == 200
    assert (await async_client.post(f"{INTERNAL}/customers", json={
        "organization_id": str(other_org), "id": str(other_id), "code": "C-O", "name": "Other", "version": 9,
    })).status_code == 200
    res = await async_client.get(f"{INTERNAL}/customers/versions", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 200, res.text
    assert res.json()["versions"] == {customer_id: 4}
