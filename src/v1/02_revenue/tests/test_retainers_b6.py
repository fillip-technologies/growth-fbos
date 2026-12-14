"""
B6: retainers and their monthly recurring revenue (MRR): what each running contract commits to per
month, how it moved since the month before (new, lost, more, less), and the month's billing.
"""

from datetime import timedelta

import pytest

from tests.test_finance_flow import accepted_contract
from tests.test_sales_flow import BASE
from tests.test_spend_fees_b4 import LAST_MONTH, THIS_MONTH

pytestmark = pytest.mark.asyncio

MONTH = THIS_MONTH.strftime("%Y-%m")
MONTH_END = (THIS_MONTH + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _recurring(amount: float, **extra) -> dict:
    return {"seq": 1, "trigger_type": "recurring", "amount": {"amount": amount, "currency": "INR"}, **extra}


async def test_mrr_and_how_it_moved(async_client, fake_documents):
    steady = await accepted_contract(async_client, fake_documents, [_recurring(40000)], start=LAST_MONTH)
    quarterly = await accepted_contract(async_client, fake_documents, [_recurring(30000, billing_period="quarter")], start=THIS_MONTH)
    ending = await accepted_contract(
        async_client, fake_documents, [_recurring(20000)], start=LAST_MONTH, end=THIS_MONTH + timedelta(days=9)
    )
    spend_only = await accepted_contract(
        async_client, fake_documents, [{"seq": 1, "trigger_type": "recurring", "fee_type": "spend_rebill"}], start=LAST_MONTH
    )
    await accepted_contract(async_client, fake_documents, [{"seq": 1, "trigger_type": "advance", "percent": 100}])  # one-time

    res = await async_client.get(f"{BASE}/retainers", params={"month": MONTH})
    assert res.status_code == 200, res.json()
    body = res.json()
    rows = {row["contract_id"]: row for row in body["data"]}
    assert set(rows) == {steady["id"], quarterly["id"], ending["id"], spend_only["id"]}
    assert (rows[steady["id"]]["monthly_fee"], rows[steady["id"]]["movement"]) == (40000, "none")
    assert (rows[quarterly["id"]]["monthly_fee"], rows[quarterly["id"]]["movement"]) == (10000, "new")
    assert (rows[ending["id"]]["monthly_fee"], rows[ending["id"]]["monthly_fee_before"], rows[ending["id"]]["movement"]) == (0, 20000, "lost")
    assert (rows[spend_only["id"]]["monthly_fee"], rows[spend_only["id"]]["fees"][0]["fee_type"]) == (0, "spend_rebill")
    assert body["data"][0]["contract_id"] == steady["id"]  # largest fee first
    assert rows[steady["id"]]["month"]["month"] == MONTH and rows[steady["id"]]["client"]["name"]

    summary = body["summary"]
    assert float(summary["mrr"]["amount"]) == 50000 and float(summary["mrr_previous"]["amount"]) == 60000
    assert summary["active"] == 2
    assert (summary["new"]["count"], float(summary["new"]["mrr"]["amount"])) == (1, 10000)
    assert (summary["lost"]["count"], float(summary["lost"]["mrr"]["amount"])) == (1, 20000)

    # One customer's retainers, and the same figures in the business summary for the CEO screen.
    one = (await async_client.get(f"{BASE}/retainers", params={"month": MONTH, "client_id": rows[steady["id"]]["client"]["id"]})).json()
    assert [row["contract_id"] for row in one["data"]] == [steady["id"]]
    business = await async_client.get(
        f"{BASE}/summaries/revenue", params={"from": THIS_MONTH.isoformat(), "to": MONTH_END.isoformat()}
    )
    assert business.status_code == 200, business.json()
    assert float(business.json()["retainers"]["mrr"]["amount"]) == 50000
    assert business.json()["retainers"]["lost"]["count"] == 1


async def test_a_month_before_any_retainer(async_client, fake_documents):
    await accepted_contract(async_client, fake_documents, [_recurring(40000)], start=THIS_MONTH)
    body = (await async_client.get(f"{BASE}/retainers", params={"month": LAST_MONTH.strftime("%Y-%m")})).json()
    assert body["data"] == [] and float(body["summary"]["mrr"]["amount"]) == 0
    bad = await async_client.get(f"{BASE}/retainers", params={"month": "2027-13"})
    assert bad.status_code == 422
