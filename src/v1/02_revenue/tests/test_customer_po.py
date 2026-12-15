"""
The customer's purchase order / work order number (sale → project plan, B4): kept on the contract,
copied onto every invoice drafted for it (from the billing schedule or by hand), editable on a draft
only, carried onto a credit note and a converted proforma, and printed on the proforma.
"""
from datetime import timedelta
import uuid

import httpx
import pytest
from sqlalchemy import select

from models.activity import Activity
from schemas.invoice import InvoiceResponse
from services import pdf_render
from tests.test_contract_correct_cancel import HALVES, THIRDS, _bill_first_line, _correct, _pending_contract, _version
from tests.test_finance_flow import BASE, TODAY, accepted_contract, customer, draft, issue, key
from tests.test_proforma import proforma
from tests.test_sales_flow import _act, _qualified_lead, _quotation

pytestmark = pytest.mark.asyncio

PO_DATE = TODAY - timedelta(days=3)
PO = {"customer_po_number": "  WO-4500012  ", "customer_po_date": PO_DATE.isoformat()}


async def _edit(client: httpx.AsyncClient, invoice: dict, body: dict, headers: dict | None = None) -> httpx.Response:
    return await client.patch(
        f"{BASE}/invoices/{invoice['id']}", json=body, headers=headers if headers is not None else _version(invoice)
    )


async def _invoices_of(client: httpx.AsyncClient, contract: dict) -> list[dict]:
    res = await client.get(f"{BASE}/invoices", params={"contract_id": contract["id"]})
    assert res.status_code == 200, res.json()
    return res.json()["data"]


# ------------------------------------------------------------------ contract


async def test_a_contract_keeps_the_customers_po(async_client):
    converted = await _qualified_lead(async_client)
    quote = await _quotation(async_client, converted["opportunity"]["id"])
    for action in ("submit", "send", "accept"):
        quote = (await _act(async_client, quote, action)).json()
    body = {"quotation_id": quote["id"], "start_date": TODAY.isoformat(), "payment_terms": HALVES}

    too_long = await async_client.post(f"{BASE}/contracts", json={**body, "customer_po_number": "9" * 101})
    assert too_long.status_code == 422
    blank = await async_client.post(f"{BASE}/contracts", json={**body, "customer_po_number": "   "})
    assert blank.status_code == 422

    made = await async_client.post(f"{BASE}/contracts", json={**body, **PO})
    assert made.status_code == 201, made.json()
    assert made.json()["customer_po_number"] == "WO-4500012"
    assert made.json()["customer_po_date"] == PO_DATE.isoformat()

    read = (await async_client.get(f"{BASE}/contracts/{made.json()['id']}")).json()
    assert (read["customer_po_number"], read["customer_po_date"]) == ("WO-4500012", PO_DATE.isoformat())


async def test_the_po_is_corrected_with_history_and_cleared_with_null(async_client, db_session):
    contract = await _pending_contract(async_client)
    assert contract["customer_po_number"] is None

    res = await _correct(async_client, contract, PO)
    assert res.status_code == 200, res.json()
    corrected = res.json()
    assert corrected["customer_po_number"] == "WO-4500012" and corrected["version"] == contract["version"] + 1

    same = await _correct(async_client, corrected, {"customer_po_number": "WO-4500012"})
    assert same.json()["version"] == corrected["version"]

    cleared = await _correct(async_client, corrected, {"customer_po_number": None, "customer_po_date": None})
    assert cleared.status_code == 200, cleared.json()
    assert cleared.json()["customer_po_number"] is None and cleared.json()["customer_po_date"] is None

    notes = (await db_session.execute(
        select(Activity.summary).where(Activity.subject_id == uuid.UUID(contract["id"]), Activity.outcome == "corrected")
    )).scalars().all()
    assert len(notes) == 2
    assert any(f"PO number none → WO-4500012; PO date none → {PO_DATE.isoformat()}." in note for note in notes)
    assert any(f"PO number WO-4500012 → none; PO date {PO_DATE.isoformat()} → none." in note for note in notes)

    assert (await _correct(async_client, cleared.json(), {"customer_po_number": "x" * 101})).status_code == 422


async def test_the_po_can_still_be_set_once_the_contract_is_invoiced(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    await _bill_first_line(async_client, contract)
    [first] = await _invoices_of(async_client, contract)
    assert first["customer_po_number"] is None

    res = await _correct(async_client, contract, PO)
    assert res.status_code == 200, res.json()
    assert res.json()["customer_po_number"] == "WO-4500012"

    # Payments are still fixed once billed, also when sent with the PO.
    mixed = await _correct(async_client, res.json(), {**PO, "payment_terms": THIRDS})
    assert mixed.status_code == 409
    assert mixed.json()["detail"]["code"] == "CONTRACT_ALREADY_BILLED"

    # The invoice already drafted keeps what it had.
    [still] = await _invoices_of(async_client, contract)
    assert still["customer_po_number"] is None


# ------------------------------------------------------------------ invoices


async def test_a_schedule_draft_copies_the_contracts_po(async_client, fake_documents):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    contract = (await _correct(async_client, contract, PO)).json()
    await _bill_first_line(async_client, contract)

    [invoice] = await _invoices_of(async_client, contract)
    assert (invoice["customer_po_number"], invoice["customer_po_date"]) == ("WO-4500012", PO_DATE.isoformat())

    issued = await issue(async_client, invoice)
    assert issued["customer_po_number"] == "WO-4500012"
    credit = await async_client.post(f"{BASE}/invoices/{issued['id']}/credit-notes", json={"reason": "other"}, headers=key())
    assert credit.status_code == 201, credit.json()
    assert credit.json()["customer_po_number"] == "WO-4500012"


async def test_a_draft_for_a_contract_copies_its_po_unless_one_is_sent(async_client):
    contract = await _pending_contract(async_client)
    contract = (await _correct(async_client, contract, PO)).json()
    line = {"description": "Extra visit", "unit_price": {"amount": 500.0, "currency": "INR"}}
    body = {"client_id": contract["client"]["id"], "contract_id": contract["id"], "lines": [line]}

    copied = await async_client.post(f"{BASE}/invoices", json=body)
    assert copied.status_code == 201, copied.json()
    assert copied.json()["customer_po_number"] == "WO-4500012"

    own = await async_client.post(f"{BASE}/invoices", json={**body, "customer_po_number": "PO-77"})
    assert own.status_code == 201, own.json()
    assert (own.json()["customer_po_number"], own.json()["customer_po_date"]) == ("PO-77", None)

    none = await async_client.post(f"{BASE}/invoices", json={**body, "customer_po_number": None})
    assert none.json()["customer_po_number"] is None


async def test_the_po_is_edited_on_a_draft_only(async_client):
    invoice = await draft(async_client, await customer(async_client))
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


async def test_another_organizations_draft_is_not_found(async_client):
    invoice = await draft(async_client, await customer(async_client))
    res = await async_client.patch(
        f"{BASE}/invoices/{invoice['id']}", json=PO, headers={**_version(invoice), "X-Organization-Id": str(uuid.uuid4())}
    )
    assert res.status_code == 404


# ------------------------------------------------------------------ proforma


async def test_the_proforma_prints_the_po_and_its_tax_invoice_keeps_it(async_client):
    made = await proforma(async_client, await customer(async_client))
    edited = (await _edit(async_client, made, PO)).json()

    html = pdf_render.proforma_html(None, pdf_render.Party(name="Acme Pvt Ltd"), InvoiceResponse(**edited), TODAY, draft=True)
    assert f"PO No. WO-4500012 dated {PO_DATE:%d %b %Y}" in html
    plain = pdf_render.proforma_html(None, pdf_render.Party(name="Acme Pvt Ltd"), InvoiceResponse(**made), TODAY, draft=True)
    assert "PO No." not in plain

    converted = await async_client.post(f"{BASE}/invoices/{edited['id']}/convert", headers={**_version(edited), **key()})
    assert converted.status_code in (200, 201), converted.json()
    assert converted.json()["customer_po_number"] == "WO-4500012"
