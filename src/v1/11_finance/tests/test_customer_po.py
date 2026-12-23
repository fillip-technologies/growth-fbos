"""
The customer's purchase order / work order number on billing documents (sale → project plan, B4):
copied from the contract onto an invoice drafted for it, editable on a draft only, carried onto a
converted proforma, and printed on the proforma. The contract side stays with the CRM's tests.
"""
from datetime import timedelta
import uuid

import httpx
import pytest

from schemas.invoice import InvoiceResponse
from services import pdf_render
from tests.conftest import FakeCrm
from tests.test_finance_flow import BASE, TODAY, customer, draft, issue, key
from tests.test_proforma import proforma

pytestmark = pytest.mark.asyncio

PO_DATE = TODAY - timedelta(days=3)
PO = {"customer_po_number": "  WO-4500012  ", "customer_po_date": PO_DATE.isoformat()}


def _version(record: dict) -> dict:
    return {"If-Match": f'"{record["version"]}"'}


async def _edit(client: httpx.AsyncClient, invoice: dict, body: dict, headers: dict | None = None) -> httpx.Response:
    return await client.patch(
        f"{BASE}/invoices/{invoice['id']}", json=body, headers=headers if headers is not None else _version(invoice)
    )


async def test_a_draft_for_a_contract_copies_its_po_unless_one_is_sent(async_client, crm: FakeCrm):
    client_id = customer(crm)
    contract_id = crm.add_contract(client_id, customer_po_number="WO-4500012", customer_po_date=PO_DATE)
    line = {"description": "Extra visit", "unit_price": {"amount": 500.0, "currency": "INR"}}
    body = {"client_id": client_id, "contract_id": contract_id, "lines": [line]}

    copied = await async_client.post(f"{BASE}/invoices", json=body)
    assert copied.status_code == 201, copied.json()
    assert copied.json()["customer_po_number"] == "WO-4500012"

    own = await async_client.post(f"{BASE}/invoices", json={**body, "customer_po_number": "PO-77"})
    assert own.status_code == 201, own.json()
    assert (own.json()["customer_po_number"], own.json()["customer_po_date"]) == ("PO-77", None)

    none = await async_client.post(f"{BASE}/invoices", json={**body, "customer_po_number": None})
    assert none.json()["customer_po_number"] is None


async def test_the_po_is_edited_on_a_draft_only(async_client, crm: FakeCrm):
    invoice = await draft(async_client, customer(crm))
    assert invoice["customer_po_number"] is None

    assert (await _edit(async_client, invoice, PO, headers={})).status_code == 428
    for body in ({}, {"customer_po_number": "1" * 101}, {"due_date": TODAY.isoformat()}):
        assert (await _edit(async_client, invoice, body)).status_code == 422, body

    res = await _edit(async_client, invoice, PO)
    assert res.status_code == 200, res.json()
    edited = res.json()
    assert (edited["customer_po_number"], edited["customer_po_date"]) == ("WO-4500012", PO_DATE.isoformat())
    assert res.headers["ETag"] == f'"{invoice["version"] + 1}"'

    stale = await _edit(async_client, invoice, {"customer_po_number": "X"})
    assert stale.status_code == 412
    assert stale.json()["detail"]["code"] == "VERSION_CONFLICT"

    cleared = await _edit(async_client, edited, {"customer_po_date": None})
    assert cleared.json()["customer_po_date"] is None and cleared.json()["customer_po_number"] == "WO-4500012"

    issued = await issue(async_client, cleared.json())
    refused = await _edit(async_client, issued, {"customer_po_number": "X"})
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "INVALID_STATE_TRANSITION"


async def test_another_organizations_draft_is_not_found(async_client, crm: FakeCrm):
    invoice = await draft(async_client, customer(crm))
    res = await async_client.patch(
        f"{BASE}/invoices/{invoice['id']}", json=PO, headers={**_version(invoice), "X-Organization-Id": str(uuid.uuid4())}
    )
    assert res.status_code == 404


# ------------------------------------------------------------------ proforma


async def test_the_proforma_prints_the_po_and_its_tax_invoice_keeps_it(async_client, crm: FakeCrm):
    made = await proforma(async_client, customer(crm))
    edited = (await _edit(async_client, made, PO)).json()

    html = pdf_render.proforma_html(None, pdf_render.Party(name="Acme Pvt Ltd"), InvoiceResponse(**edited), TODAY, draft=True)
    assert f"PO No. WO-4500012 dated {PO_DATE:%d %b %Y}" in html
    plain = pdf_render.proforma_html(None, pdf_render.Party(name="Acme Pvt Ltd"), InvoiceResponse(**made), TODAY, draft=True)
    assert "PO No." not in plain

    converted = await async_client.post(f"{BASE}/invoices/{edited['id']}/convert", headers={**_version(edited), **key()})
    assert converted.status_code in (200, 201), converted.json()
    assert converted.json()["customer_po_number"] == "WO-4500012"
