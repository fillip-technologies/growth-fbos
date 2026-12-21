"""Tests for expense optional vendor and GST split posting (step 4.10, P4-k)."""
from decimal import Decimal

import pytest

from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def _codes(admin, entry_id: str) -> dict[str, tuple[Decimal, Decimal]]:
    lines = (await admin.get(f"{BASE}/journal-entries/{entry_id}")).json()["lines"]
    assert sum(Decimal(l["debit"]) for l in lines) == sum(Decimal(l["credit"]) for l in lines)
    return {l.get("account_code") or l.get("account", {}).get("code"): (Decimal(l["debit"]), Decimal(l["credit"])) for l in lines}


async def test_expense_gst_split_intra_inter_none_and_legacy(admin):
    cats = (await admin.get(f"{BASE}/expense-categories")).json()
    cat_id = (cats["data"] if isinstance(cats, dict) else cats)[0]["id"]
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Office Mart"})).json()

    # intra with odd paisa splits accurately (10.01 -> 5.00 + 5.01)
    intra = await admin.post(f"{BASE}/expenses", json={
        "category_id": cat_id, "description": "Stationery", "expense_date": "2026-11-10",
        "vendor_id": vendor["id"], "vendor_name": "Office Mart",
        "amount": "100.00", "tax_amount": "10.01", "gst_split": "intra",
    })
    assert intra.status_code == 201, intra.text
    ic = await _codes(admin, intra.json()["ledger_entries"][0]["id"])
    assert ic["1200"] == (Decimal("5.00"), Decimal("0.00"))
    assert ic["1201"] == (Decimal("5.01"), Decimal("0.00"))
    assert "1209" not in ic

    # inter -> IGST
    inter = await admin.post(f"{BASE}/expenses", json={
        "category_id": cat_id, "description": "Flight", "expense_date": "2026-11-11",
        "amount": "1000.00", "tax_amount": "50.00", "gst_split": "inter",
    })
    assert inter.status_code == 201, inter.text
    inter_c = await _codes(admin, inter.json()["ledger_entries"][0]["id"])
    assert inter_c["1202"] == (Decimal("50.00"), Decimal("0.00"))

    # legacy (no gst_split) -> keeps gst_input_unclassified (1209)
    legacy = await admin.post(f"{BASE}/expenses", json={
        "category_id": cat_id, "description": "Old receipt", "expense_date": "2026-11-12",
        "amount": "500.00", "tax_amount": "90.00",
    })
    assert legacy.status_code == 201, legacy.text
    lc = await _codes(admin, legacy.json()["ledger_entries"][0]["id"])
    assert lc["1209"] == (Decimal("90.00"), Decimal("0.00"))

    # none -> folded into expense
    none_exp = await admin.post(f"{BASE}/expenses", json={
        "category_id": cat_id, "description": "Meal", "expense_date": "2026-11-13",
        "amount": "200.00", "tax_amount": "10.00", "gst_split": "none",
    })
    assert none_exp.status_code == 201, none_exp.text
    nc = await _codes(admin, none_exp.json()["ledger_entries"][0]["id"])
    assert "1209" not in nc and "1200" not in nc and "1202" not in nc
    assert nc["2010"] == (Decimal("0.00"), Decimal("210.00"))
