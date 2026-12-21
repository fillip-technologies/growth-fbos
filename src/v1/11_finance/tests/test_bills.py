"""Tests for bills: numbering, GST/RCM/TDS calculation, ITC default, MSME warning, aging (step 4.5)."""
from datetime import date, timedelta

import pytest

from tests.conftest import BASE, OTHER_ORG_ID, TEST_SUPPLIER_GSTIN, valid_gstin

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


async def _make_vendor(admin, **overrides):
    body = {
        "name": f"Vendor {overrides.get('tag', 'A')}",
        "gstin": valid_gstin("29"),
        "payment_terms_days": 30,
        "default_tds_section": "PROFESSIONAL_FEES",
        "deductee_type": "company",
    }
    body.update(overrides)
    body.pop("tag", None)
    res = await admin.post(f"{BASE}/vendors", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def _account_id(admin, key: str) -> str:
    rows = (await admin.get(f"{BASE}/ledger-accounts")).json()
    items = rows["data"] if isinstance(rows, dict) else rows
    return next(a["id"] for a in items if a.get("system_key") == key)


async def test_bill_numbering_gst_tds_and_msme_warning(admin):
    await _setup_org_tax(admin)
    acct = await _account_id(admin, "expense_professional_fees")
    vendor = await _make_vendor(admin, is_msme=True, payment_terms_days=60)

    # Preview shows CGST+SGST (intra-state 29->29), TDS 10%, threshold hint and MSME warning
    prev = await admin.post(f"{BASE}/bills/preview", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": acct,
            "description": "Audit fee",
            "quantity": 1,
            "unit_price": "10000.00",
            "tax_category_code": "SVC_18",
        }],
    })
    assert prev.status_code == 200, prev.text
    p = prev.json()
    assert p["msme_warning"] is True
    assert p["taxable_total"] == "10000.00"
    assert p["cgst_total"] == "900.00"
    assert p["sgst_total"] == "900.00"
    assert p["igst_total"] == "0.00"
    assert p["grand_total"] == "11800.00"
    assert p["tds_enabled"] is True
    assert p["tds_amount"] == "1000.00"
    assert p["net_payable"] == "10800.00"
    assert p["tds_threshold_hint"] and "50,000" in p["tds_threshold_hint"]

    created = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "vendor_invoice_no": "INV-V-001",
        "bill_date": "2026-11-10",
        "submit": False,
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": acct,
            "description": "Audit fee",
            "quantity": 1,
            "unit_price": "10000.00",
            "tax_category_code": "SVC_18",
        }],
    })
    assert created.status_code == 201, created.text
    bill = created.json()
    assert bill["bill_no"].startswith("BILL/")
    assert bill["status"] == "draft"
    assert bill["balance_due"] == "10800.00"
    assert len(bill["taxes"]) == 2

    # Duplicate vendor_invoice_no for same vendor is refused
    dup = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "vendor_invoice_no": "inv-v-001",
        "bill_date": "2026-11-11",
        "submit": False,
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": acct,
            "description": "Duplicate",
            "quantity": 1,
            "unit_price": "100.00",
        }],
    })
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "DUPLICATE_VENDOR_INVOICE_NO"

    # Deleting a vendor with a bill is refused
    del_v = await admin.delete(f"{BASE}/vendors/{vendor['id']}")
    assert del_v.status_code == 409
    assert del_v.json()["detail"]["code"] == "VENDOR_HAS_BILLS"


async def test_interstate_rcm_and_tds_off(admin):
    await _setup_org_tax(admin)
    acct = await _account_id(admin, "expense_software")
    # Unregistered vendor in Maharashtra (27) -> inter-state to Karnataka (29)
    vendor = await _make_vendor(admin, tag="RCM", gstin=None, state_code="27", default_tds_section="CONTRACTOR")

    res = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-15",
        "reverse_charge": True,
        "tds_enabled": False,
        "submit": False,
        "lines": [{
            "line_kind": "expense",
            "ledger_account_id": acct,
            "description": "Consulting",
            "quantity": 1,
            "unit_price": "20000.00",
            "tax_category_code": "SVC_18",
        }],
    })
    assert res.status_code == 201, res.text
    b = res.json()
    assert b["igst_total"] == "3600.00"
    assert b["rcm_tax_total"] == "3600.00"
    # Vendor is NOT paid reverse-charge GST
    assert b["grand_total"] == "20000.00"
    assert b["tds_enabled"] is False
    assert b["tds_amount"] == "0.00"
    assert b["net_payable"] == "20000.00"
    # ITC defaults to True on reverse-charge lines even when vendor has no GSTIN (R4.2)
    assert b["lines"][0]["itc_claimable"] is True


async def test_bill_aging_and_org_isolation(admin, client_as):
    acct = await _account_id(admin, "expense_other")
    vendor = await _make_vendor(admin, tag="Age", default_tds_section=None)
    today = date.today()

    for days_ago, amt in ((0, "100.00"), (15, "200.00"), (45, "300.00"), (75, "400.00"), (110, "500.00")):
        due = today - timedelta(days=days_ago)
        res = await admin.post(f"{BASE}/bills", json={
            "vendor_id": vendor["id"],
            "bill_date": (due - timedelta(days=1)).isoformat(),
            "due_date": due.isoformat(),
            "submit": True,
            "lines": [{"line_kind": "expense", "ledger_account_id": acct, "description": "Bill", "quantity": 1, "unit_price": amt}],
        })
        assert res.status_code == 201, res.text

    aging = {b["label"]: b["amount"] for b in (await admin.get(f"{BASE}/bills/aging")).json()}
    assert aging["Not due"] == "100.00"
    assert aging["1-30 days"] == "200.00"
    assert aging["31-60 days"] == "300.00"
    assert aging["61-90 days"] == "400.00"
    assert aging["90+ days"] == "500.00"

    other = client_as("finance.bill.read", org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/bills")).json()["data"] == []


async def test_documents_may_attach_to_a_bill(client_as, admin):
    acct = await _account_id(admin, "expense_other")
    vendor = await _make_vendor(admin, tag="DOC")
    bill = (await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "submit": False,
        "lines": [{"line_kind": "expense", "ledger_account_id": acct, "description": "Invoice PDF", "quantity": 1, "unit_price": "500.00"}],
    })).json()
    path = f"{BASE}/internal/subject-access/finance.bill/{bill['id']}"

    reader = client_as("finance.bill.read")
    ok = await reader.get(path, params={"action": "read"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["label"] == bill["bill_no"]
    assert (await reader.get(path, params={"action": "attach"})).status_code == 403

    writer = client_as("finance.bill.read", "finance.bill.write")
    assert (await writer.get(path, params={"action": "attach"})).status_code == 200

    outsider = client_as("finance.bill.read", "finance.bill.write", org_id=OTHER_ORG_ID)
    assert (await outsider.get(path)).status_code == 404
