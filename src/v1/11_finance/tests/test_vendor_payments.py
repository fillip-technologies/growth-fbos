"""Tests for vendor payments, advances, vendor credits and reversals (step 4.8)."""
from decimal import Decimal

import pytest

from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def _accounts_by_key(admin) -> dict[str, dict]:
    rows = (await admin.get(f"{BASE}/ledger-accounts")).json()
    items = rows["data"] if isinstance(rows, dict) else rows
    return {a["system_key"]: a for a in items if a.get("system_key")}


async def _entry_codes(admin, entry_id: str) -> dict[str, tuple[Decimal, Decimal]]:
    lines = (await admin.get(f"{BASE}/journal-entries/{entry_id}")).json()["lines"]
    dr = sum((Decimal(l["debit"]) for l in lines), Decimal("0"))
    cr = sum((Decimal(l["credit"]) for l in lines), Decimal("0"))
    assert dr == cr
    return {l.get("account_code") or l.get("account", {}).get("code"): (Decimal(l["debit"]), Decimal(l["credit"])) for l in lines}


async def test_vendor_payment_advance_apply_and_delete(admin):
    accts = await _accounts_by_key(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Payables Vendor"})).json()

    b1 = (await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"], "bill_date": "2026-11-05",
        "lines": [{"line_kind": "expense", "ledger_account_id": accts["expense_other"]["id"], "description": "B1", "quantity": 1, "unit_price": "1000.00"}],
    })).json()
    b2 = (await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"], "bill_date": "2026-11-06",
        "lines": [{"line_kind": "expense", "ledger_account_id": accts["expense_other"]["id"], "description": "B2", "quantity": 1, "unit_price": "500.00"}],
    })).json()

    # Over-allocation refused
    bad = await admin.post(f"{BASE}/vendor-payments", json={
        "vendor_id": vendor["id"], "payment_date": "2026-11-10", "amount": "1200.00",
        "allocations": [{"bill_id": b1["id"], "amount": "1200.00"}],
    })
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "ALLOCATION_EXCEEDS_BALANCE"

    # Pay 1200: settle B1 (1000), leave 200 as vendor advance
    pay_res = await admin.post(f"{BASE}/vendor-payments", json={
        "vendor_id": vendor["id"], "payment_date": "2026-11-10", "amount": "1200.00",
        "paid_from_account_id": accts["bank"]["id"],
        "reference": "UTR-123",
        "allocations": [{"bill_id": b1["id"], "amount": "1000.00"}],
    })
    assert pay_res.status_code == 201, pay_res.text
    pay = pay_res.json()
    assert pay["allocated_amount"] == "1000.00"
    assert pay["unallocated_amount"] == "200.00"

    codes = await _entry_codes(admin, pay["ledger_entries"][0]["id"])
    assert codes["2000"] == (Decimal("1000.00"), Decimal("0.00"))
    assert codes["1310"] == (Decimal("200.00"), Decimal("0.00"))
    assert codes["1010"] == (Decimal("0.00"), Decimal("1200.00"))

    # B1 is paid and cannot be voided
    assert (await admin.get(f"{BASE}/bills/{b1['id']}")).json()["status"] == "paid"
    assert (await admin.post(f"{BASE}/bills/{b1['id']}/void", json={})).status_code == 409

    # Apply the 200 advance to B2
    app_res = await admin.post(f"{BASE}/vendor-payments/{pay['id']}/allocations", json={
        "applied_on": "2026-11-12",
        "allocations": [{"bill_id": b2["id"], "amount": "200.00"}],
    })
    assert app_res.status_code == 200, app_res.text
    assert app_res.json()["unallocated_amount"] == "0.00"
    assert len(app_res.json()["ledger_entries"]) == 2
    b2_after = (await admin.get(f"{BASE}/bills/{b2['id']}")).json()
    assert b2_after["status"] == "partially_paid"
    assert b2_after["balance_due"] == "300.00"

    # Vendor balances reflect owed (300) and advance (0)
    v_now = (await admin.get(f"{BASE}/vendors/{vendor['id']}")).json()
    assert v_now["balance_owed"] == "300.00"
    assert v_now["advance_balance"] == "0.00"

    # Delete payment reverses entries and reopens bills
    deleted = await admin.delete(f"{BASE}/vendor-payments/{pay['id']}")
    assert deleted.status_code == 204
    assert (await admin.get(f"{BASE}/bills/{b1['id']}")).json()["status"] == "open"
    assert (await admin.get(f"{BASE}/bills/{b2['id']}")).json()["status"] == "open"


async def test_vendor_credit_posting_and_apply(admin):
    accts = await _accounts_by_key(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Credit Vendor"})).json()
    bill = (await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"], "bill_date": "2026-11-05",
        "lines": [{"line_kind": "expense", "ledger_account_id": accts["expense_other"]["id"], "description": "B", "quantity": 1, "unit_price": "1000.00"}],
    })).json()

    vc_res = await admin.post(f"{BASE}/vendor-credits", json={
        "vendor_id": vendor["id"], "vendor_note_no": "CN-99", "credit_date": "2026-11-08",
        "lines": [{
            "ledger_account_id": accts["expense_other"]["id"],
            "description": "Overcharge refund",
            "taxable_amount": "200.00",
            "cgst_amount": "18.00",
            "sgst_amount": "18.00",
        }],
    })
    assert vc_res.status_code == 201, vc_res.text
    vc = vc_res.json()
    assert vc["grand_total"] == "236.00"
    codes = await _entry_codes(admin, vc["ledger_entries"][0]["id"])
    assert codes["2000"] == (Decimal("236.00"), Decimal("0.00"))
    assert codes["5900"] == (Decimal("0.00"), Decimal("200.00"))
    assert codes["1200"] == (Decimal("0.00"), Decimal("18.00"))
    assert codes["1201"] == (Decimal("0.00"), Decimal("18.00"))

    applied = await admin.post(f"{BASE}/vendor-credits/{vc['id']}/apply", json={
        "bill_id": bill["id"], "amount": "236.00", "applied_on": "2026-11-09",
    })
    assert applied.status_code == 200
    assert applied.json()["status"] == "closed"
    b_now = (await admin.get(f"{BASE}/bills/{bill['id']}")).json()
    assert b_now["credit_applied"] == "236.00"
    assert b_now["balance_due"] == "764.00"
    assert b_now["status"] == "partially_paid"
