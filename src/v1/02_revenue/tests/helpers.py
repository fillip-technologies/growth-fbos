"""Shared helpers for Revenue CRM tests (extracted from the moved test_finance_flow.py)."""
from datetime import date
import uuid

import httpx

from tests.conftest import TEST_USER_ID
from tests.test_sales_flow import BASE, _act, _qualified_lead, _quotation

TODAY = date.today()
KARNATAKA_ADDRESS = {
    "line1": "MG Road", "city": "Bengaluru", "state": "Karnataka", "state_code": "29", "postal_code": "560001", "country": "IN",
}


def key() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}


def amount(money: dict) -> str:
    return money["amount"]


async def customer(client: httpx.AsyncClient, address: dict | None = None, name: str = "Acme", headers: dict | None = None) -> str:
    res = await client.post(
        f"{BASE}/clients",
        json={"name": name, "legal_name": f"{name} Pvt Ltd", "billing_address": address or KARNATAKA_ADDRESS,
              "owner_user_id": str(TEST_USER_ID)},
        headers=headers,
    )
    assert res.status_code == 201, res.json()
    return res.json()["id"]


async def accepted_contract(
    client: httpx.AsyncClient, fake_documents, payment_terms: list, start: date = TODAY, end: date | None = None
) -> dict:
    converted = await _qualified_lead(client)  # a Maharashtra customer: inter-state from Karnataka
    quote = await _quotation(client, converted["opportunity"]["id"])  # one offering at 100,000 before tax
    for action in ("submit", "send", "accept"):
        quote = (await _act(client, quote, action)).json()
    body = {"quotation_id": quote["id"], "start_date": start.isoformat(), "payment_terms": payment_terms}
    if end:
        body["end_date"] = end.isoformat()
    contract = await client.post(f"{BASE}/contracts", json=body)
    assert contract.status_code == 201, contract.json()
    signed = fake_documents.add_linked("revenue.contract", contract.json()["id"])
    attached = await client.put(
        f"{BASE}/contracts/{contract.json()['id']}/signed-document", json={"document_id": signed},
        headers={"If-Match": contract.headers["ETag"]},
    )
    active = await client.post(f"{BASE}/contracts/{contract.json()['id']}/activate", headers={"If-Match": attached.headers["ETag"]})
    assert active.status_code == 200, active.json()
    return active.json()
