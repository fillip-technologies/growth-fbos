"""
A contract made from a quotation with recurring lines gets a recurring fee term per line, from the
terms the line copied from its offering (retainer plan O3). The one-time payment terms are of the
one-time lines only, and each invoice bills only its own lines.
"""

import httpx
import pytest

from tests.test_finance_flow import TODAY, amount, key
from tests.test_quotation_recurring_lines import _retainer_quote
from tests.test_sales_flow import BASE, _act

pytestmark = pytest.mark.asyncio


async def _contract(client: httpx.AsyncClient, fake_documents, quote: dict, payment_terms: list) -> httpx.Response:
    for action in ("submit", "send", "accept"):
        quote = (await _act(client, quote, action)).json()
    return await client.post(f"{BASE}/contracts", json={
        "quotation_id": quote["id"], "contract_type": "retainer", "start_date": TODAY.replace(day=1).isoformat(),
        "payment_terms": payment_terms,
    })


async def _activate(client: httpx.AsyncClient, fake_documents, made: httpx.Response) -> dict:
    contract = made.json()
    signed = fake_documents.add_linked("revenue.contract", contract["id"])
    attached = await client.put(
        f"{BASE}/contracts/{contract['id']}/signed-document", json={"document_id": signed}, headers={"If-Match": made.headers["ETag"]},
    )
    active = await client.post(f"{BASE}/contracts/{contract['id']}/activate", headers={"If-Match": attached.headers["ETag"]})
    assert active.status_code == 200, active.json()
    return active.json()


async def test_each_recurring_line_gets_its_fee_term(async_client: httpx.AsyncClient, fake_documents):
    quote, _, _ = await _retainer_quote(async_client)
    made = await _contract(async_client, fake_documents, quote, [{"seq": 1, "trigger_type": "advance", "percent": 100}])
    assert made.status_code == 201, made.json()
    terms = made.json()["payment_terms"]
    assert [(t["trigger_type"], t["quotation_line_no"]) for t in terms] == [("advance", None), ("recurring", 1)]
    recurring = terms[1]
    assert (amount(recurring["amount"]), recurring["billing_period"], recurring["bill_timing"], recurring["prorate"]) == (
        "40000.00", "month", "advance", True,
    )

    contract = await _activate(async_client, fake_documents, made)
    [schedule] = (await async_client.get(f"{BASE}/billing-schedules", params={"contract_id": contract["id"]})).json()
    assert amount(schedule["basis_amount"]) == "25000.00"  # the one-time line only
    lines = schedule["lines"]
    assert [(line["milestone_type"], amount(line["amount"])) for line in lines] == [
        ("advance", "25000.00"), ("recurring", "40000.00"), ("recurring", "40000.00"),
    ]

    fee = await async_client.post(f"{BASE}/billing-schedules/{schedule['id']}/lines/{lines[1]['id']}/invoices", headers=key())
    assert fee.status_code == 201, fee.json()
    [invoice_line] = fee.json()["lines"]
    assert invoice_line["description"].startswith("Services for ")
    assert amount(invoice_line["taxable_value"]) == "40000.00"

    setup = await async_client.post(f"{BASE}/billing-schedules/{schedule['id']}/lines/{lines[0]['id']}/invoices", headers=key())
    assert [amount(line["taxable_value"]) for line in setup.json()["lines"]] == ["25000.00"]


async def test_one_time_terms_are_still_needed_for_one_time_lines(async_client: httpx.AsyncClient, fake_documents):
    quote, _, _ = await _retainer_quote(async_client)
    made = await _contract(async_client, fake_documents, quote, [])
    assert made.status_code == 422
    assert made.json()["detail"]["code"] == "PAYMENT_TERMS_TOTAL_INVALID"
