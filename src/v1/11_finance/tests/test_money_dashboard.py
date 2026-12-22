"""Tests for the Money dashboard endpoint (Money phase 6, step 6.2)."""
from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest

from models.banking import BankTransaction, MoneyAccount
from models.bill import Bill
from models.customer import Customer
from models.invoice import Invoice
from models.recurring import Subscription, SubscriptionItem
from models.vendor import Vendor
import permissions
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def _chart_map(client) -> dict[str, dict]:
    res = await client.get(f"{BASE}/ledger-accounts")
    assert res.status_code == 200, res.text
    return {a["system_key"] or a["code"]: a for a in res.json()["data"]}


async def test_empty_company_returns_zeros_not_errors(admin):
    res = await admin.get(f"{BASE}/dashboard?as_of=2026-06-15")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["currency"] == "INR"
    assert body["cash"]["total"] == "0.00"
    assert len(body["money_in_out"]["months"]) == 6
    assert all(m["money_in"] == "0.00" and m["money_out"] == "0.00" for m in body["money_in_out"]["months"])
    assert body["receivables"]["outstanding"] == "0.00"
    assert body["receivables"]["overdue"] == "0.00"
    assert body["receivables"]["top_customers"] == []
    assert body["payables"]["outstanding"] == "0.00"
    assert body["payables"]["overdue"] == "0.00"
    assert body["payables"]["due_in_7_days"] == "0.00"
    assert body["profit"]["ytd_net_profit"] == "0.00"
    assert body["profit"]["month_net_profit"] == "0.00"
    assert body["mrr"]["mrr"] == "0.00"
    assert body["mrr"]["active_count"] == 0
    assert body["to_review"] == 0


async def test_bank_read_only_gets_bank_tiles_and_null_elsewhere(client_as):
    client = client_as(permissions.BANK_READ)
    res = await client.get(f"{BASE}/dashboard?as_of=2026-06-15")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["cash"] is not None
    assert body["money_in_out"] is not None
    assert body["to_review"] == 0
    assert body["receivables"] is None
    assert body["payables"] is None
    assert body["profit"] is None
    assert body["mrr"] is None


async def test_dashboard_without_any_tile_permission_is_403(client_as):
    client = client_as(permissions.EXPENSE_READ)
    res = await client.get(f"{BASE}/dashboard")
    assert res.status_code == 403


async def test_dashboard_aggregates_tiles_and_isolates_tenants(admin, client_as, db_session):
    as_of = date(2026, 6, 15)
    c = await _chart_map(admin)

    # Bank income 10000 and expense 3000 in June; card charge 1000 reduces net cash to 6000.
    for entry_date, memo, lines in (
        ("2026-06-05", "Sale", [
            {"account_id": c["bank"]["id"], "debit": "10000.00"},
            {"account_id": c["service_income"]["id"], "credit": "10000.00"},
        ]),
        ("2026-06-07", "Rent", [
            {"account_id": c["expense_rent"]["id"], "debit": "3000.00"},
            {"account_id": c["bank"]["id"], "credit": "3000.00"},
        ]),
        ("2026-06-08", "Card software", [
            {"account_id": c["expense_software"]["id"], "debit": "1000.00"},
            {"account_id": c["credit_cards"]["id"], "credit": "1000.00"},
        ]),
        ("2026-04-10", "April sale", [
            {"account_id": c["bank"]["id"], "debit": "2000.00"},
            {"account_id": c["service_income"]["id"], "credit": "2000.00"},
        ]),
    ):
        r = await admin.post(f"{BASE}/journal-entries", json={"entry_date": entry_date, "memo": memo, "lines": lines})
        assert r.status_code == 201, r.text

    # Unreviewed bank transaction in org + one in other org.
    ma = MoneyAccount(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        ledger_account_id=uuid.UUID(c["bank"]["id"]),
        kind="bank",
    )
    db_session.add(ma)
    db_session.add(BankTransaction(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        money_account_id=ma.id,
        txn_date=as_of,
        direction="in",
        amount=Decimal("500.00"),
        description="Unreviewed deposit",
        fingerprint="fp-1",
        status="unreviewed",
    ))

    # Customer + receivable invoices (one overdue, one current).
    cust = Customer(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="C-1", name="Acme", status="active",
    )
    db_session.add(cust)
    db_session.add_all([
        Invoice(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="INV-1",
            client_id=cust.id, issue_date=date(2026, 5, 1), due_date=date(2026, 5, 31),
            supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
            grand_total=4000, balance_due=4000, status="overdue",
        ),
        Invoice(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no="INV-2",
            client_id=cust.id, issue_date=date(2026, 6, 10), due_date=date(2026, 6, 30),
            supplier_gstin="27AABCU9603R1ZM", place_of_supply="27", currency="INR",
            grand_total=1500, balance_due=1500, status="issued",
        ),
    ])

    # Vendor + bills (one overdue, one due in 5 days, one in USD not mixed into INR).
    vendor = Vendor(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="V-1", name="Cloud Host", status="active",
    )
    db_session.add(vendor)
    db_session.add_all([
        Bill(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, vendor_id=vendor.id, bill_no="B-1",
            bill_date=date(2026, 5, 1), due_date=date(2026, 5, 20), currency="INR",
            grand_total=Decimal("800.00"), balance_due=Decimal("800.00"), status="open",
            created_by=TEST_USER_ID,
        ),
        Bill(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, vendor_id=vendor.id, bill_no="B-2",
            bill_date=date(2026, 6, 1), due_date=as_of + timedelta(days=5), currency="INR",
            grand_total=Decimal("1200.00"), balance_due=Decimal("1200.00"), status="open",
            created_by=TEST_USER_ID,
        ),
        Bill(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, vendor_id=vendor.id, bill_no="B-3",
            bill_date=date(2026, 6, 1), due_date=as_of + timedelta(days=3), currency="USD",
            grand_total=Decimal("999.00"), balance_due=Decimal("999.00"), status="open",
            created_by=TEST_USER_ID,
        ),
    ])

    # Subscription for MRR.
    sub = Subscription(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, customer_id=cust.id,
        source="manual", billing="invoice", name="Retainer", currency="INR",
        period="month", start_date=date(2026, 5, 1), status="active",
    )
    db_session.add(sub)
    db_session.add(SubscriptionItem(
        id=uuid.uuid4(), subscription_id=sub.id, line_no=1, description="Monthly fee",
        quantity=Decimal("1"), unit_price=Decimal("2500.00"),
    ))

    # Other org noise must never appear.
    other_vendor = Vendor(id=uuid.uuid4(), organization_id=OTHER_ORG_ID, code="OV-1", name="Other V", status="active")
    db_session.add(other_vendor)
    db_session.add(Bill(
        id=uuid.uuid4(), organization_id=OTHER_ORG_ID, vendor_id=other_vendor.id, bill_no="OB-1",
        bill_date=date(2026, 5, 1), due_date=date(2026, 5, 10), currency="INR",
        grand_total=Decimal("50000.00"), balance_due=Decimal("50000.00"), status="open",
        created_by=TEST_USER_ID,
    ))
    await db_session.commit()

    other = client_as(*permissions.ALL, user_id=TEST_USER_ID, org_id=OTHER_ORG_ID)
    oc = await _chart_map(other)
    await other.post(f"{BASE}/journal-entries", json={
        "entry_date": "2026-06-10", "memo": "Other cash",
        "lines": [
            {"account_id": oc["bank"]["id"], "debit": "88000.00"},
            {"account_id": oc["service_income"]["id"], "credit": "88000.00"},
        ],
    })

    primary = client_as(*permissions.ALL, user_id=TEST_USER_ID, org_id=TEST_ORG_ID)
    res = await primary.get(f"{BASE}/dashboard?as_of=2026-06-15")
    assert res.status_code == 200, res.text
    b = res.json()
    # Bank debit 12000 - credit 3000 = 9000; card credit 1000 -> net cash 8000.
    assert b["cash"]["total"] == "8000.00"
    assert b["money_in_out"]["months"][-1] == {
        "month": "2026-06", "money_in": "10000.00", "money_out": "3000.00", "net": "7000.00",
    }
    assert b["money_in_out"]["months"][-3] == {
        "month": "2026-04", "money_in": "2000.00", "money_out": "0.00", "net": "2000.00",
    }
    assert b["to_review"] == 1
    assert b["receivables"]["outstanding"] == "5500.00"
    assert b["receivables"]["overdue"] == "4000.00"
    assert b["receivables"]["top_customers"][0]["name"] == "Acme"
    assert b["payables"]["outstanding"] == "2000.00"
    assert b["payables"]["overdue"] == "800.00"
    assert b["payables"]["due_in_7_days"] == "1200.00"
    assert b["payables"]["mixed_currencies"] is True
    assert b["profit"]["ytd_net_profit"] == "8000.00"
    assert b["profit"]["month_net_profit"] == "6000.00"
    assert b["mrr"]["mrr"] == "2500.00"
    assert b["mrr"]["arr"] == "30000.00"
    assert b["mrr"]["active_count"] == 1


async def test_money_in_out_nets_own_account_transfers_and_excludes_reversals(admin):
    c = await _chart_map(admin)
    # Transfer between Bank and Cash in June: must add 0 to both money_in and money_out.
    r_xfer = await admin.post(f"{BASE}/journal-entries", json={
        "entry_date": "2026-06-02", "memo": "Bank to cash transfer",
        "lines": [
            {"account_id": c["cash"]["id"], "debit": "5000.00"},
            {"account_id": c["bank"]["id"], "credit": "5000.00"},
        ],
    })
    assert r_xfer.status_code == 201, r_xfer.text

    # Reversed sale in June: original + reversal must both be excluded (0 in, 0 out).
    r_err = await admin.post(f"{BASE}/journal-entries", json={
        "entry_date": "2026-06-04", "memo": "Mistaken receipt",
        "lines": [
            {"account_id": c["bank"]["id"], "debit": "9000.00"},
            {"account_id": c["service_income"]["id"], "credit": "9000.00"},
        ],
    })
    assert r_err.status_code == 201, r_err.text
    r_rev = await admin.post(f"{BASE}/journal-entries/{r_err.json()['id']}/reversals", json={"memo": "Undo"})
    assert r_rev.status_code == 201, r_rev.text

    # Real sale in June: 3000 in, 0 out.
    r_ok = await admin.post(f"{BASE}/journal-entries", json={
        "entry_date": "2026-06-10", "memo": "Real receipt",
        "lines": [
            {"account_id": c["bank"]["id"], "debit": "3000.00"},
            {"account_id": c["service_income"]["id"], "credit": "3000.00"},
        ],
    })
    assert r_ok.status_code == 201, r_ok.text

    res = await admin.get(f"{BASE}/dashboard?as_of=2026-06-15")
    assert res.status_code == 200, res.text
    june = res.json()["money_in_out"]["months"][-1]
    assert june == {"month": "2026-06", "money_in": "3000.00", "money_out": "0.00", "net": "3000.00"}
