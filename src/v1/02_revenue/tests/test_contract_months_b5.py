"""
B5: what a contract billed, month by month: fees, ad spend billed back, drafts and payments,
each invoice in the month of the service period it bills; credit notes count against their invoice.
"""

from datetime import timedelta
import uuid

import httpx
import pytest

from exceptions import DeliveryServiceUnavailableError
from services.billing_schedule_service import draft_due_fees
from tests.test_finance_flow import TODAY, accepted_contract, issue, key, pay
from tests.test_sales_flow import BASE
from tests.test_spend_fees_b4 import LAST_MONTH, THIS_MONTH, _campaign_with_spend, _lines, _spend_contract

pytestmark = pytest.mark.asyncio

NEXT_MONTH = (THIS_MONTH + timedelta(days=32)).replace(day=1)


def _month(day) -> str:
    return day.strftime("%Y-%m")


async def _months(client: httpx.AsyncClient, contract_id: str, first, last) -> httpx.Response:
    return await client.get(
        f"{BASE}/contracts/{contract_id}/monthly-billing", params={"from": _month(first), "to": _month(last)}
    )


async def test_fees_billed_paid_and_drafted_per_month(async_client, fake_documents, fake_delivery):
    contract = await accepted_contract(async_client, fake_documents, [
        {"seq": 1, "trigger_type": "recurring", "amount": {"amount": 40000, "currency": "INR"}},
    ], start=THIS_MONTH)
    lines = await _lines(async_client, contract)
    this_month, next_month = lines[0], lines[1]

    billed = await async_client.post(
        f"{BASE}/billing-schedules/{this_month['schedule_id']}/lines/{this_month['id']}/invoices", headers=key()
    )
    assert billed.status_code == 201, billed.json()
    invoice = await issue(async_client, billed.json())
    paid = await pay(async_client, invoice["client"]["id"], 20000, invoice["id"])
    assert paid.status_code == 201, paid.json()
    credit = await async_client.post(
        f"{BASE}/invoices/{invoice['id']}/credit-notes",
        json={"reason": "service_deficiency", "lines": [{"description": "Two posts missed", "unit_price": {"amount": 5000, "currency": "INR"}}]},
        headers=key(),
    )
    assert credit.status_code == 201, credit.json()
    drafted = await async_client.patch(
        f"{BASE}/billing-schedules/{next_month['schedule_id']}/lines/{next_month['id']}",
        json={"status": "ready"}, headers={"If-Match": f'"{next_month["version"]}"'},
    )
    assert drafted.status_code == 200, drafted.json()
    early = await async_client.post(
        f"{BASE}/billing-schedules/{next_month['schedule_id']}/lines/{next_month['id']}/invoices", headers=key()
    )
    assert early.status_code == 201, early.json()

    res = await _months(async_client, contract["id"], LAST_MONTH, NEXT_MONTH)
    assert res.status_code == 200, res.json()
    body = res.json()
    assert body["currency"] == "INR" and body["project_ids"] == []
    by_month = {row["month"]: row for row in body["months"]}
    assert list(by_month) == [_month(LAST_MONTH), _month(THIS_MONTH), _month(NEXT_MONTH)]
    assert by_month[_month(LAST_MONTH)]["fees_billed"] == 0
    now = by_month[_month(THIS_MONTH)]
    assert now["fees_billed"] == 35000  # 40,000 less the 5,000 credited, before tax
    assert now["invoiced"] == 47200 and now["paid"] == 20000  # with 18% IGST
    assert now["drafted"] == 0 and len(now["invoice_ids"]) == 2
    later = by_month[_month(NEXT_MONTH)]
    assert later["drafted"] == 40000 and later["fees_billed"] == 0


async def test_spend_billed_back_is_its_own_figure(async_client, fake_documents, fake_delivery, db_session):
    contract, project_id = await _spend_contract(async_client, fake_documents, fake_delivery, {"fee_type": "spend_rebill"})
    await _campaign_with_spend(async_client, db_session, project_id, "agency", 12000)
    assert await draft_due_fees(db_session, THIS_MONTH + timedelta(days=3), fake_delivery) == 1
    await db_session.commit()
    line = (await _lines(async_client, contract))[0]
    invoice = (await async_client.get(f"{BASE}/invoices/{line['invoice_id']}")).json()
    await issue(async_client, invoice)

    body = (await _months(async_client, contract["id"], LAST_MONTH, LAST_MONTH)).json()
    assert body["project_ids"] == [str(project_id)]
    [row] = body["months"]
    assert (row["spend_rebilled"], row["fees_billed"]) == (12000, 0)


async def test_unknown_projects_and_bad_ranges(async_client, fake_documents, fake_delivery):
    contract = await accepted_contract(async_client, fake_documents, [
        {"seq": 1, "trigger_type": "recurring", "amount": {"amount": 1000, "currency": "INR"}},
    ], start=TODAY)
    fake_delivery.refusal = DeliveryServiceUnavailableError()
    body = (await _months(async_client, contract["id"], THIS_MONTH, THIS_MONTH)).json()
    assert body["project_ids"] is None  # unknown, never "none"

    backwards = await _months(async_client, contract["id"], THIS_MONTH, LAST_MONTH)
    assert backwards.status_code == 422 and backwards.json()["detail"]["code"] == "MONTH_RANGE_INVALID"
    missing = await async_client.get(f"{BASE}/contracts/{uuid.uuid4()}/monthly-billing",
                                     params={"from": "2027-01", "to": "2027-01"})
    assert missing.status_code == 404
