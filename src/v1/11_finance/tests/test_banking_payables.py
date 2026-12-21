"""Tests for banking match suggestions and record creation for vendor_payment and statutory_payment (step 4.13)."""
from datetime import date
from decimal import Decimal
import uuid

import pytest

from models.banking import BankTransaction
from tests.conftest import BASE, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _bank_account(admin):
    res = await admin.post(f"{BASE}/banking/accounts", json={"name": "HDFC Main", "kind": "bank"})
    assert res.status_code == 201, res.text
    return res.json()


async def _insert_txn(db_session, money_account_id: str, txn_date: date, amount: str, desc: str, ref: str = ""):
    txn = BankTransaction(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        money_account_id=uuid.UUID(money_account_id),
        txn_date=txn_date,
        direction="out",
        amount=Decimal(amount),
        description=desc,
        reference=ref or None,
        status="unreviewed",
        fingerprint=uuid.uuid4().hex,
        version=1,
    )
    db_session.add(txn)
    await db_session.commit()
    return txn


async def test_banking_suggestions_and_record_vendor_and_statutory_payment(admin, db_session):
    acct = await _bank_account(admin)
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Acme Cloud"})).json()

    # Create a vendor payment and verify suggestion appears
    vp = (await admin.post(f"{BASE}/vendor-payments", json={
        "vendor_id": vendor["id"],
        "payment_date": "2026-11-10",
        "paid_from_account_id": acct["ledger_account_id"],
        "amount": "2500.00",
        "reference": "UTR-ACME-1",
    })).json()
    t1 = await _insert_txn(db_session, acct["id"], date(2026, 11, 10), "2500.00", "NEFT Acme Cloud", "UTR-ACME-1")
    sugs = (await admin.get(f"{BASE}/banking/transactions/{t1.id}/suggestions")).json()["data"]
    assert any(s["record_type"] == "vendor_payment" and s["record_id"] == vp["id"] for s in sugs)

    # Match it
    matched = await admin.put(
        f"{BASE}/banking/transactions/{t1.id}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "vendor_payment", "record_id": vp["id"], "amount": "2500.00"}]},
    )
    assert matched.status_code == 200, matched.text
    assert matched.json()["status"] == "matched"

    # Record a statutory payment directly from a statement line
    t2 = await _insert_txn(db_session, acct["id"], date(2026, 12, 7), "1000.00", "CBDT TDS CHALLAN", "CHL-99")
    sp_res = await admin.post(
        f"{BASE}/banking/transactions/{t2.id}/statutory-payment",
        headers={"If-Match": '"1"'},
        json={"kind": "tds", "tds_section": "194J", "period_month": "2026-11", "amount": "1000.00"},
    )
    assert sp_res.status_code == 201, sp_res.text
    assert sp_res.json()["status"] == "matched"
    assert sp_res.json()["matches"][0]["record_type"] == "statutory_payment"

    # Record a vendor payment directly from a statement line
    t3 = await _insert_txn(db_session, acct["id"], date(2026, 12, 8), "750.00", "UPI Acme Cloud", "UPI-750")
    vp_res = await admin.post(
        f"{BASE}/banking/transactions/{t3.id}/vendor-payment",
        headers={"If-Match": '"1"'},
        json={"vendor_id": vendor["id"], "mode": "upi"},
    )
    assert vp_res.status_code == 201, vp_res.text
    assert vp_res.json()["status"] == "matched"
    assert vp_res.json()["matches"][0]["record_type"] == "vendor_payment"
