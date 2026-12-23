"""
The customer's purchase order / work order number on a contract (sale → project plan, B4).
Invoice and proforma PO tests moved to Money (`11_finance/tests/test_customer_po.py`).
"""
from datetime import timedelta
import uuid

import pytest
from sqlalchemy import select

from models.activity import Activity
from tests.helpers import TODAY, accepted_contract
from tests.test_contract_correct_cancel import HALVES, THIRDS, _bill_first_line, _correct, _pending_contract
from tests.test_sales_flow import BASE, _act, _qualified_lead, _quotation

pytestmark = pytest.mark.asyncio

PO_DATE = TODAY - timedelta(days=3)
PO = {"customer_po_number": "  WO-4500012  ", "customer_po_date": PO_DATE.isoformat()}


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


async def test_the_po_can_still_be_set_once_the_contract_is_invoiced(async_client, fake_documents, fake_finance):
    contract = await accepted_contract(async_client, fake_documents, HALVES)
    await _bill_first_line(async_client, contract)
    [first] = [
        call for call in fake_finance.draft_calls if call["contract_id"] == contract["id"]
    ]
    assert first["customer_po_number"] is None

    res = await _correct(async_client, contract, PO)
    assert res.status_code == 200, res.json()
    assert res.json()["customer_po_number"] == "WO-4500012"

    # Payments are still fixed once billed, also when sent with the PO.
    mixed = await _correct(async_client, res.json(), {**PO, "payment_terms": THIRDS})
    assert mixed.status_code == 409
    assert mixed.json()["detail"]["code"] == "CONTRACT_ALREADY_BILLED"
