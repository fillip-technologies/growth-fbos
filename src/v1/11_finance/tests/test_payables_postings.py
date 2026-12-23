"""Tests for bill posting rules: regular, TDS, unclaimable ITC, RCM, asset line, void, closed month (step 4.7)."""
from decimal import Decimal
import uuid

import pytest

from tests.conftest import BASE, TEST_SUPPLIER_GSTIN, valid_gstin

pytestmark = pytest.mark.asyncio


async def _setup_org_tax(admin):
    res = await admin.post(f"{BASE}/tax-registrations", json={
        "regime_code": "IN-GST",
        "registration_no": TEST_SUPPLIER_GSTIN,
        "legal_name": "Fillip Technologies Pvt Ltd",
        "jurisdiction_code": "29",
        "registration_type": "regular",
        "valid_from": "2025-04-01",
        "is_default": True,
    })
    assert res.status_code in (200, 201), res.text


async def _accounts_by_key(admin) -> dict[str, dict]:
    rows = (await admin.get(f"{BASE}/ledger-accounts")).json()
    items = rows["data"] if isinstance(rows, dict) else rows
    return {a["system_key"]: a for a in items if a.get("system_key")}


async def _entry_lines(admin, entry_id: str) -> list[dict]:
    res = await admin.get(f"{BASE}/journal-entries/{entry_id}")
    assert res.status_code == 200
    return res.json()["lines"]


async def _balanced(lines: list[dict]) -> tuple[Decimal, Decimal]:
    dr = sum((Decimal(l["debit"]) for l in lines), Decimal("0"))
    cr = sum((Decimal(l["credit"]) for l in lines), Decimal("0"))
    assert dr == cr
    return dr, cr


async def test_bill_posting_regular_tds_and_void(admin):
    await _setup_org_tax(admin)
    accts = await _accounts_by_key(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={
        "name": "Legal Counsel LLP",
        "gstin": valid_gstin("29"),
        "default_tds_section": "PROFESSIONAL_FEES",
        "deductee_type": "firm",
    })).json()

    created = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "submit": True,
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": accts["expense_professional_fees"]["id"],
            "description": "Retainer fee",
            "quantity": 1,
            "unit_price": "10000.00",
            "tax_category_code": "SVC_18",
            "itc_claimable": True,
        }],
    })
    assert created.status_code == 201, created.text
    bill = created.json()
    assert len(bill["ledger_entries"]) == 1
    lines = await _entry_lines(admin, bill["ledger_entries"][0]["id"])
    dr, cr = await _balanced(lines)
    assert dr == Decimal("11800.00")

    by_code = {}
    for l in lines:
        code = l.get("account_code") or l.get("account", {}).get("code")
        by_code[code] = (Decimal(l["debit"]), Decimal(l["credit"]))

    assert by_code["5150"] == (Decimal("10000.00"), Decimal("0.00"))
    assert by_code["1200"] == (Decimal("900.00"), Decimal("0.00"))
    assert by_code["1201"] == (Decimal("900.00"), Decimal("0.00"))
    assert by_code["2000"] == (Decimal("0.00"), Decimal("10800.00"))
    assert by_code["2110-194J"] == (Decimal("0.00"), Decimal("1000.00"))

    # Void reverses the entry -> nets to zero
    voided = await admin.post(f"{BASE}/bills/{bill['id']}/void", json={"reason": "Cancelled"})
    assert voided.status_code == 200
    assert voided.json()["status"] == "void"
    assert voided.json()["ledger_entries"] == []

    # Check original entry is reversed
    orig = (await admin.get(f"{BASE}/journal-entries/{bill['ledger_entries'][0]['id']}")).json()
    assert orig["status"] == "reversed"


async def test_bill_posting_rcm_and_unclaimable_itc_and_asset(admin):
    await _setup_org_tax(admin)
    accts = await _accounts_by_key(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={
        "name": "Unreg InterState",
        "gstin": None,
        "state_code": "27",
    })).json()

    # Reverse charge with claimable ITC on an asset line
    created = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-12",
        "reverse_charge": True,
        "submit": True,
        "lines": [{
            "line_kind": "asset",
            "description": "Server rack",
            "quantity": 1,
            "unit_price": "50000.00",
            "tax_category_code": "SVC_18",
            "itc_claimable": True,
            "asset_id": str(uuid.uuid4()),
        }],
    })
    assert created.status_code == 201, created.text
    bill = created.json()
    lines = await _entry_lines(admin, bill["ledger_entries"][0]["id"])
    dr, cr = await _balanced(lines)
    assert dr == Decimal("59000.00")

    by_code = {l.get("account_code") or l.get("account", {}).get("code"): (Decimal(l["debit"]), Decimal(l["credit"])) for l in lines}
    assert by_code["1500"] == (Decimal("50000.00"), Decimal("0.00"))
    assert by_code["1202"] == (Decimal("9000.00"), Decimal("0.00"))
    assert by_code["2106"] == (Decimal("0.00"), Decimal("9000.00"))
    assert by_code["2000"] == (Decimal("0.00"), Decimal("50000.00"))

    # Unclaimable ITC folds GST into the expense line
    unclaim = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-13",
        "reverse_charge": False,
        "submit": True,
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": accts["expense_other"]["id"],
            "description": "Food catering",
            "quantity": 1,
            "unit_price": "1000.00",
            "tax_category_code": "SVC_18",
            "itc_claimable": False,
        }],
    })
    assert unclaim.status_code == 201, unclaim.text
    ulines = await _entry_lines(admin, unclaim.json()["ledger_entries"][0]["id"])
    dr, cr = await _balanced(ulines)
    assert dr == Decimal("1180.00")
    ucodes = {l.get("account_code") or l.get("account", {}).get("code"): (Decimal(l["debit"]), Decimal(l["credit"])) for l in ulines}
    assert ucodes["5900"] == (Decimal("1180.00"), Decimal("0.00"))
    assert "1202" not in ucodes
    assert ucodes["2000"] == (Decimal("0.00"), Decimal("1180.00"))


async def test_bill_closed_month_refused(admin):
    accts = await _accounts_by_key(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Closed Month Vendor"})).json()
    # Make sure periods exist for Nov 2026
    periods = (await admin.get(f"{BASE}/accounting-periods", params={"on": "2026-11-01"})).json()
    items = periods["data"] if isinstance(periods, dict) else periods
    nov = next(p for p in items if p["starts_on"] == "2026-11-01")
    closed = await admin.patch(f"{BASE}/accounting-periods/{nov['id']}", json={"status": "closed"})
    assert closed.status_code == 200, closed.text

    res = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "submit": True,
        "lines": [{"line_kind": "expense", "ledger_account_id": accts["expense_other"]["id"], "description": "Late", "quantity": 1, "unit_price": "100.00"}],
    })
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "PERIOD_CLOSED"


async def test_bill_legal_rcm_category_with_switch_off_posts_balanced(admin):
    await _setup_org_tax(admin)
    accts = await _accounts_by_key(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={
        "name": "Advocate Chambers",
        "gstin": None,
        "state_code": "29",
    })).json()

    created = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-14",
        "reverse_charge": False,
        "submit": True,
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": accts["expense_professional_fees"]["id"],
            "description": "Legal opinion",
            "quantity": 1,
            "unit_price": "10000.00",
            "tax_category_code": "LEGAL_RCM",
            # itc_claimable omitted: must default to True for RCM even without vendor GSTIN
        }],
    })
    assert created.status_code == 201, created.text
    bill = created.json()
    assert bill["reverse_charge"] is True
    assert bill["lines"][0]["itc_claimable"] is True
    assert Decimal(bill["grand_total"]) == Decimal("10000.00")
    assert Decimal(bill["rcm_tax_total"]) == Decimal("1800.00")
    assert len(bill["ledger_entries"]) == 1

    lines = await _entry_lines(admin, bill["ledger_entries"][0]["id"])
    dr, cr = await _balanced(lines)
    assert dr == Decimal("11800.00")
    by_code = {(l.get("account_code") or l.get("account", {}).get("code")): (Decimal(l["debit"]), Decimal(l["credit"])) for l in lines}
    assert by_code["5150"] == (Decimal("10000.00"), Decimal("0.00"))
    assert by_code["1200"] == (Decimal("900.00"), Decimal("0.00"))
    assert by_code["1201"] == (Decimal("900.00"), Decimal("0.00"))
    assert by_code["2104"] == (Decimal("0.00"), Decimal("900.00"))
    assert by_code["2105"] == (Decimal("0.00"), Decimal("900.00"))
    assert by_code["2000"] == (Decimal("0.00"), Decimal("10000.00"))
