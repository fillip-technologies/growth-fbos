"""The fixed-asset register, depreciation and disposal (Money phase 8, step 8.8)."""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from services.fixed_assets import next_month
from tests.conftest import TEST_ORG_ID
from tests.test_finance_flow import BASE, TODAY

pytestmark = pytest.mark.asyncio

LAST_END = TODAY.replace(day=1) - timedelta(days=1)
LAST = LAST_END.strftime("%Y-%m")
# First day of the month three months back: three full months to depreciate.
START = (((LAST_END.replace(day=1) - timedelta(days=1)).replace(day=1)) - timedelta(days=1)).replace(day=1)


async def _asset(client, **fields) -> dict:
    body = {"name": "Laptop", "cost": "3600", "put_to_use_on": START.isoformat(), "method": "slm", "life_months": 36}
    res = await client.post(f"{BASE}/fixed-assets", json={**body, **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def _run(client, month: str = LAST):
    res = await client.post(f"{BASE}/fixed-assets/depreciation-runs", json={"month": month})
    assert res.status_code == 200, res.text
    return res.json()


async def _balance(client, code: str) -> Decimal:
    rows = (await client.get(f"{BASE}/trial-balance")).json()["data"]
    row = next((r for r in rows if r["account"]["code"] == code), None)
    return Decimal(row["debit"]) - Decimal(row["credit"]) if row else Decimal(0)


async def test_months_are_posted_once_and_add_up(async_client):
    asset = await _asset(async_client)

    assert (await _run(async_client)) == {"month": LAST, "posted": 3, "total": "300.00"}
    assert (await _run(async_client))["posted"] == 0

    after = (await async_client.get(f"{BASE}/fixed-assets/{asset['id']}")).json()
    assert (after["accumulated_depreciation"], after["book_value"], after["depreciated_through"]) == (
        "300.00", "3300.00", LAST,
    )
    assert await _balance(async_client, "5300") == 300 and await _balance(async_client, "1590") == -300


async def test_written_down_value_part_month_and_terms(async_client):
    await _asset(async_client, cost="12000", method="wdv", rate_percent="40", life_months=None,
                 put_to_use_on=LAST_END.isoformat())
    result = await _run(async_client)
    # 40% of 12,000 a year is 400 a month, charged for the one day in use.
    assert Decimal(result["total"]) == (Decimal(400) / LAST_END.day).quantize(Decimal("0.01"))

    bad = await async_client.post(f"{BASE}/fixed-assets", json={
        "name": "x", "cost": "10", "put_to_use_on": START.isoformat(), "method": "wdv", "life_months": 12,
    })
    assert bad.status_code == 422
    early = await async_client.post(f"{BASE}/fixed-assets/depreciation-runs", json={"month": next_month(LAST)})
    assert early.status_code == 422


async def test_sale_posts_the_gain_and_stops_depreciation(async_client):
    asset = await _asset(async_client, salvage_value="0")
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    bank = next(a["id"] for a in accounts if a["code"] == "1010")
    sale = {"disposed_on": TODAY.isoformat(), "proceeds": "3500", "money_account_id": bank}
    url = f"{BASE}/fixed-assets/{asset['id']}/disposal"

    due = await async_client.post(url, json=sale)
    assert due.status_code == 409, due.text
    await _run(async_client)
    sold = await async_client.post(url, json=sale)

    assert sold.status_code == 200, sold.text
    assert (sold.json()["status"], sold.json()["book_value"]) == ("disposed", "0.00")
    assert await _balance(async_client, "4140") == -200  # sold for 200 more than the 3,300 left
    assert await _balance(async_client, "1590") == 0
    assert (await async_client.post(url, json=sale)).status_code == 409
    assert (await async_client.delete(f"{BASE}/fixed-assets/{asset['id']}")).status_code == 409


async def test_opening_figures_start_after_their_month(async_client):
    opened = (START - timedelta(days=1)).strftime("%Y-%m")
    await _asset(async_client, put_to_use_on=date(2020, 1, 1).isoformat(), opening_depreciation="3400",
                 opening_month=opened)

    assert (await _run(async_client))["total"] == "200.00"  # what was left, then nothing


async def test_a_bill_line_becomes_an_asset_once(async_client):
    vendor = await async_client.post(f"{BASE}/vendors", json={"name": "Seller"})
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    supplies = next(a["id"] for a in accounts if a["code"] == "5160")
    bill = await async_client.post(f"{BASE}/bills", json={
        "vendor_id": vendor.json()["id"], "bill_number": "S-1", "bill_date": START.isoformat(),
        "lines": [{"description": "Server", "quantity": 1, "unit_price": "900", "ledger_account_id": supplies}],
    })
    assert bill.status_code == 201, bill.text
    body = {"bill_line_id": bill.json()["lines"][0]["id"], "name": "Server", "method": "slm", "life_months": 36}

    paid = await async_client.post(f"{BASE}/vendor-payments", json={
        "vendor_id": vendor.json()["id"], "amount": "100", "payment_date": START.isoformat(), "mode": "bank_transfer",
        "allocations": [{"bill_id": bill.json()["id"], "amount": "100"}],
    }, headers={"Idempotency-Key": "asset-part-paid"})
    assert paid.status_code == 201, paid.text  # a part-paid bill is still in the books

    made = await async_client.post(f"{BASE}/fixed-assets/from-bill-line", json=body)

    assert made.status_code == 201, made.text
    assert made.json()["cost"] == "900.00"
    assert await _balance(async_client, "1500") == 900 and await _balance(async_client, "5160") == 0
    assert (await async_client.post(f"{BASE}/fixed-assets/from-bill-line", json=body)).status_code == 409


async def test_actuals_by_project_read_the_books(async_client):
    vendor = await async_client.post(f"{BASE}/vendors", json={"name": "Printer"})
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    supplies = next(a["id"] for a in accounts if a["code"] == "5160")
    project = "0191f3a2-0000-7000-8000-000000000001"
    bill = await async_client.post(f"{BASE}/bills", json={
        "vendor_id": vendor.json()["id"], "bill_number": "P-1", "bill_date": START.isoformat(),
        "lines": [{"description": "Flyers", "quantity": 2, "unit_price": "50", "ledger_account_id": supplies,
                   "work_unit_id": project}],
    })
    assert bill.status_code == 201, bill.text

    res = await async_client.get(f"{BASE}/internal/ledger-actuals", params={
        "organization_id": str(TEST_ORG_ID), "from": START.isoformat(), "to": TODAY.isoformat(), "work_unit_id": project,
    })

    assert res.status_code == 200, res.text
    [row] = res.json()["data"]
    assert (row["account_code"], row["month"], row["amount"]) == ("5160", START.strftime("%Y-%m"), "100.00")


async def test_actuals_for_a_company_wide_budget_include_untagged_entries(async_client):
    vendor = await async_client.post(f"{BASE}/vendors", json={"name": "Stationer"})
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    supplies = next(a["id"] for a in accounts if a["code"] == "5160")
    bill = await async_client.post(f"{BASE}/bills", json={
        "vendor_id": vendor.json()["id"], "bill_number": "S-1", "bill_date": START.isoformat(),
        "lines": [{"description": "Paper", "quantity": 1, "unit_price": "70", "ledger_account_id": supplies}],
    })
    assert bill.status_code == 201, bill.text
    window = {"organization_id": str(TEST_ORG_ID), "from": START.isoformat(), "to": TODAY.isoformat()}

    tagged = await async_client.get(f"{BASE}/internal/ledger-actuals", params=window)
    everything = await async_client.get(f"{BASE}/internal/ledger-actuals", params={**window, "include_untagged": "true"})

    assert tagged.status_code == everything.status_code == 200
    assert not [r for r in tagged.json()["data"] if r["account_code"] == "5160"]
    [row] = [r for r in everything.json()["data"] if r["account_code"] == "5160"]
    assert (row["work_unit_id"], row["org_unit_id"], row["amount"]) == (None, None, "70.00")


async def test_the_bill_is_held_until_the_asset_is_removed(async_client):
    vendor = await async_client.post(f"{BASE}/vendors", json={"name": "Dealer"})
    accounts = (await async_client.get(f"{BASE}/ledger-accounts")).json()["data"]
    supplies = next(a["id"] for a in accounts if a["code"] == "5160")
    bill = (await async_client.post(f"{BASE}/bills", json={
        "vendor_id": vendor.json()["id"], "bill_number": "D-1", "bill_date": START.isoformat(),
        "lines": [{"description": "Desk", "quantity": 1, "unit_price": "500", "ledger_account_id": supplies}],
    })).json()
    asset = (await async_client.post(f"{BASE}/fixed-assets/from-bill-line", json={
        "bill_line_id": bill["lines"][0]["id"], "name": "Desk", "method": "slm", "life_months": 60,
    })).json()

    assert (await async_client.post(f"{BASE}/bills/{bill['id']}/void", json={})).status_code == 409
    assert (await async_client.delete(f"{BASE}/fixed-assets/{asset['id']}")).status_code == 204
    assert await _balance(async_client, "5160") == 500 and await _balance(async_client, "1500") == 0
