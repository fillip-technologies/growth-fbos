"""
A lead is qualified into a prospect before its billing address is known; the address is needed
before the first quotation is sent or invoice issued (CLIENT_ADDRESS_REQUIRED).
"""
import httpx
import pytest

from models.client import Client
from services.client_service import has_billing_address
from tests.conftest import TEST_USER_ID
from tests.test_finance_flow import KARNATAKA_ADDRESS, draft, key
from tests.test_sales_flow import BASE, _accepted_proposal, _act, _offering, _worked_lead

pytestmark = pytest.mark.asyncio


async def qualified_without_address(client: httpx.AsyncClient, **customer) -> dict:
    lead_id, etag = await _worked_lead(client)
    res = await client.post(
        f"{BASE}/leads/{lead_id}/qualify",
        json={
            "new_client": {"name": "Zenith", "legal_name": "Zenith Foods Pvt Ltd", "owner_user_id": str(TEST_USER_ID), **customer},
            "opportunity": {"name": "Canteen app", "expected_value": {"amount": 50000.0, "currency": "INR"}, "expected_close_date": "2026-12-31"},
        },
        headers={"If-Match": etag},
    )
    assert res.status_code == 200, res.text
    return res.json()


async def add_address(client: httpx.AsyncClient, client_id: str) -> None:
    current = await client.get(f"{BASE}/clients/{client_id}")
    res = await client.patch(
        f"{BASE}/clients/{client_id}", json={"billing_address": KARNATAKA_ADDRESS},
        headers={"If-Match": current.headers.get("ETag") or f'"{current.json()["version"]}"'},
    )
    assert res.status_code == 200, res.text


async def test_a_lead_qualifies_without_an_address_and_quotes_once_it_has_one(async_client: httpx.AsyncClient):
    qualified = await qualified_without_address(async_client)
    assert qualified["client"]["status"] == "prospect" and qualified["client"]["billing_address"] is None

    # Meanwhile a draft is made by naming the customer's state for its tax.
    await _accepted_proposal(async_client, qualified["opportunity"]["id"])
    made = await async_client.post(
        f"{BASE}/opportunities/{qualified['opportunity']['id']}/quotations",
        json={"valid_until": "2026-12-31", "place_of_supply": "29",
              "items": [{"offering_id": await _offering(async_client), "quantity": 1}]},
    )
    assert made.status_code == 201, made.text
    quote = made.json()
    refused = await _act(async_client, quote, "send")
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "CLIENT_ADDRESS_REQUIRED"
    assert refused.json()["detail"]["meta"]["client_id"] == qualified["client"]["id"]

    await add_address(async_client, qualified["client"]["id"])
    sent = await _act(async_client, quote, "send")
    assert sent.status_code == 200, sent.text
    assert sent.json()["status"] == "sent"


async def test_a_customer_without_an_address_is_not_invoiced(async_client: httpx.AsyncClient):
    qualified = await qualified_without_address(async_client)
    body = {"client_id": qualified["client"]["id"],
            "lines": [{"description": "Consulting", "unit_price": {"amount": 100.0, "currency": "INR"}}]}
    res = await async_client.post(f"{BASE}/invoices", json=body)
    assert res.status_code == 422 and res.json()["detail"]["code"] == "CLIENT_ADDRESS_REQUIRED"

    await add_address(async_client, qualified["client"]["id"])
    invoice = await draft(async_client, qualified["client"]["id"])
    issued = await async_client.post(
        f"{BASE}/invoices/{invoice['id']}/issue", headers={"If-Match": f'"{invoice["version"]}"', **key()}
    )
    assert issued.status_code == 200, issued.text


async def test_a_gstin_without_an_address_is_still_checked(async_client: httpx.AsyncClient):
    lead_id, etag = await _worked_lead(async_client)
    res = await async_client.post(
        f"{BASE}/leads/{lead_id}/qualify",
        json={
            "new_client": {"name": "Bad", "legal_name": "Bad Ltd", "gstin": "NOT-A-GSTIN", "owner_user_id": str(TEST_USER_ID)},
            "opportunity": {"name": "X", "expected_value": {"amount": 1.0, "currency": "INR"}, "expected_close_date": "2026-12-31"},
        },
        headers={"If-Match": etag},
    )
    assert res.status_code == 422 and res.json()["detail"]["code"] == "GSTIN_INVALID"


async def test_a_customer_made_directly_still_needs_an_address(async_client: httpx.AsyncClient):
    res = await async_client.post(
        f"{BASE}/clients", json={"name": "Direct", "legal_name": "Direct Ltd", "owner_user_id": str(TEST_USER_ID)},
    )
    assert res.status_code == 422


def test_an_address_kept_as_free_text_counts():
    assert has_billing_address(Client(name="Old", billing_address="12 Park Street\nKolkata"))
    assert has_billing_address(Client(name="New", billing_address='{"line1": "MG Road", "state_code": "29"}'))
    assert not has_billing_address(Client(name="Prospect", billing_address=None))
    assert not has_billing_address(Client(name="Blank", billing_address="  "))
