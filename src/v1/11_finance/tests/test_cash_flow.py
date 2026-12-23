"""The cash flow statement (Money phase 8, step 8.10): it must end at what the money accounts hold."""
from decimal import Decimal

import pytest

from tests.test_finance_flow import BASE, TODAY, customer, draft, issue, pay
from tests.test_fixed_assets import LAST_END, START, _asset, _run

pytestmark = pytest.mark.asyncio


async def _ids(client) -> dict[str, str]:
    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    return {a["code"]: a["id"] for a in accounts}


async def _journal(client, ids, debit: str, credit: str, amount: str, on=TODAY) -> None:
    res = await client.post(f"{BASE}/journal-entries", json={
        "entry_date": on.isoformat(), "memo": "test",
        "lines": [{"account_id": ids[debit], "debit": amount}, {"account_id": ids[credit], "credit": amount}],
    })
    assert res.status_code == 201, res.text


def _rows(section: dict) -> dict[str, str]:
    return {row["name"]: row["amount"] for row in section["rows"]}


async def test_each_kind_of_movement_lands_in_its_section(async_client, crm):
    ids = await _ids(async_client)
    await _journal(async_client, ids, "1010", "3000", "10000")  # capital paid in
    await _journal(async_client, ids, "1500", "1010", "3600", START)  # equipment bought
    await _asset(async_client)
    await _run(async_client)  # 300 of depreciation, no cash
    buyer = customer(crm)
    invoice = await issue(async_client, await draft(async_client, buyer, price=1000))
    assert (await pay(async_client, buyer, 500, invoice["id"])).status_code == 201

    res = await async_client.get(f"{BASE}/reports/cash-flow", params={"from": START.isoformat(), "compare": "previous_period"})

    assert res.status_code == 200, res.text
    flow = res.json()
    operating = _rows(flow["operating"])
    assert operating["Net profit"] == "700.00" and operating["Add back depreciation"] == "300.00"
    assert operating["Trade receivables"] == "-680.00" and operating["GST output: CGST"] == "90.00"
    assert _rows(flow["investing"]) == {"Fixed assets bought and sold": "-3600.00"}
    assert _rows(flow["financing"]) == {"Owners' capital": "10000.00"}
    total = sum(Decimal(flow[name]["total"]) for name in ("operating", "investing", "financing"))
    assert total == Decimal(flow["net_change"]) == Decimal("6900.00")
    assert (flow["opening_cash"], flow["closing_cash"]) == ("0.00", "6900.00")


async def test_bad_range(async_client):
    res = await async_client.get(f"{BASE}/reports/cash-flow", params={"from": TODAY.isoformat(), "to": LAST_END.isoformat()})
    assert res.status_code == 422
