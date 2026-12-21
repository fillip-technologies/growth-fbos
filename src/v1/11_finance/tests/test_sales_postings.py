"""Billing posts to the ledger in the same transaction (Money plan phase 2, P2-f)."""
import uuid
from datetime import date

import httpx
import pytest

from tests.conftest import FakeCrm

pytestmark = pytest.mark.asyncio

BASE = "/api/finance/v1"
LINES = [{"description": "Consulting", "unit_price": {"amount": 1000.0, "currency": "INR"}, "gst_rate": 18.0}]


def _key() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}


def _inr(amount: float) -> dict:
    return {"amount": amount, "currency": "INR"}


async def _issued(client: httpx.AsyncClient, customer: str, currency: str = "INR") -> dict:
    lines = [{**line, "unit_price": {**line["unit_price"], "currency": currency}} for line in LINES]
    draft = await client.post(f"{BASE}/invoices", json={"client_id": customer, "currency": currency, "lines": lines})
    assert draft.status_code == 201, draft.text
    issued = await client.post(
        f"{BASE}/invoices/{draft.json()['id']}/issue", headers={"If-Match": draft.headers["ETag"], **_key()}
    )
    assert issued.status_code == 200, issued.text
    return issued.json()


async def _balances(client: httpx.AsyncClient) -> dict[str, tuple[str, str]]:
    trial = (await client.get(f"{BASE}/trial-balance", params={"as_of": date.today().isoformat()})).json()
    assert trial["total_debit"] == trial["total_credit"]
    return {row["account"]["code"]: (row["debit"], row["credit"]) for row in trial["data"]}


async def test_issue_payment_tds_and_write_off_post_to_the_accounts(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    invoice = await _issued(async_client, customer)

    rows = await _balances(async_client)
    assert rows["1100"] == ("1180.00", "0.00")  # trade receivables
    assert rows["4000"] == ("0.00", "1000.00")  # income from services
    assert rows["2100"] == ("0.00", "90.00") and rows["2101"] == ("0.00", "90.00")  # CGST, SGST
    read = (await async_client.get(f"{BASE}/invoices/{invoice['id']}")).json()
    assert len(read["ledger_entries"]) == 1 and read["ledger_entries"][0]["total"] == "1180.00"

    paid = await async_client.post(f"{BASE}/payments", headers=_key(), json={
        "client_id": customer, "received_on": date.today().isoformat(), "amount": _inr(1062.0),
        "allocations": [{"invoice_id": invoice["id"], "amount": _inr(1062.0), "tds_amount": _inr(100.0)}],
    })
    assert paid.status_code == 201, paid.text
    assert len(paid.json()["ledger_entries"]) == 2  # received, applied

    etag = (await async_client.get(f"{BASE}/invoices/{invoice['id']}")).headers["ETag"]
    written = await async_client.post(
        f"{BASE}/invoices/{invoice['id']}/write-offs",
        json={"amount": _inr(18.0), "reason": "Rounding the customer will not pay"},
        headers={"If-Match": etag, **_key()},
    )
    assert written.status_code == 201, written.text
    assert len(written.json()["ledger_entries"]) == 2

    rows = await _balances(async_client)
    assert "1100" not in rows or rows["1100"] == ("0.00", "0.00")  # fully settled
    assert rows["1010"] == ("1062.00", "0.00")  # bank
    assert rows["1210"] == ("100.00", "0.00")  # TDS receivable
    assert rows["5400"] == ("18.00", "0.00")  # bad debts
    assert "2300" not in rows or rows["2300"] == ("0.00", "0.00")  # no advance left


async def test_unallocated_money_is_the_customers_advance(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    paid = await async_client.post(f"{BASE}/payments", headers=_key(), json={
        "client_id": customer, "received_on": date.today().isoformat(), "amount": _inr(500.0),
    })
    assert paid.status_code == 201, paid.text
    rows = await _balances(async_client)
    assert rows["1010"] == ("500.00", "0.00")
    assert rows["2300"] == ("0.00", "500.00")

    invoice = await _issued(async_client, customer)
    allocated = await async_client.post(
        f"{BASE}/payments/{paid.json()['id']}/allocations",
        json={"allocations": [{"invoice_id": invoice["id"], "amount": _inr(500.0)}]},
        headers={"If-Match": paid.headers["ETag"], **_key()},
    )
    assert allocated.status_code == 200, allocated.text
    rows = await _balances(async_client)
    assert "2300" not in rows or rows["2300"] == ("0.00", "0.00")
    assert rows["1100"] == ("680.00", "0.00")


async def test_a_credit_note_reverses_the_invoice(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    invoice = await _issued(async_client, customer)
    credit = await async_client.post(
        f"{BASE}/invoices/{invoice['id']}/credit-notes", json={"reason": "other"}, headers=_key()
    )
    assert credit.status_code == 201, credit.text
    assert len(credit.json()["ledger_entries"]) == 1
    rows = await _balances(async_client)
    for code in ("1100", "4000", "2100", "2101"):
        assert code not in rows or rows[code] == ("0.00", "0.00"), code


async def test_drafts_and_proformas_post_nothing(async_client: httpx.AsyncClient, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    draft = await async_client.post(f"{BASE}/invoices", json={"client_id": customer, "lines": LINES})
    assert draft.status_code == 201
    assert draft.json()["ledger_entries"] == []
    trial = (await async_client.get(f"{BASE}/trial-balance", params={"as_of": date.today().isoformat()})).json()
    assert trial["total_debit"] == "0.00"
