"""Banking tests: money accounts (step 3.2)."""
from datetime import date
from decimal import Decimal
import uuid

import pytest

from models.banking import BankTransaction
from models.ledger import LedgerAccount
import permissions
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_phase1_money_accounts_appear_automatically_with_new_templates(admin):
    res = await admin.get(f"{BASE}/banking/accounts")
    assert res.status_code == 200, res.text
    rows = res.json()["data"]
    by_code = {row["code"]: row for row in rows}
    assert {"1000", "1010", "1020", "2050"} <= set(by_code)
    assert by_code["1000"]["kind"] == "cash" and by_code["1000"]["is_system"]
    assert by_code["1010"]["kind"] == "bank" and by_code["1010"]["is_system"]
    assert by_code["1020"]["kind"] == "gateway" and by_code["1020"]["is_system"]
    assert by_code["2050"]["kind"] == "card" and by_code["2050"]["is_system"]

    # Calling twice is idempotent and keeps the same IDs.
    again = await admin.get(f"{BASE}/banking/accounts")
    assert again.status_code == 200
    assert {r["code"]: r["id"] for r in again.json()["data"]} == {r["code"]: r["id"] for r in rows}

    # /money-accounts keeps its original shape and includes card and gateway accounts.
    picker = await admin.get(f"{BASE}/money-accounts")
    assert picker.status_code == 200
    picker_body = picker.json()
    assert "default_account_id" in picker_body
    picker_sub_types = {a["sub_type"] for a in picker_body["data"]}
    assert {"cash", "bank", "card", "gateway"} <= picker_sub_types


async def test_create_each_money_account_kind_with_unique_codes(admin):
    created = {}
    for kind, name, extra in (
        ("bank", "HDFC Current", {"bank_name": "HDFC Bank", "account_number_last4": "4321", "ifsc": "hdfc0001234"}),
        ("cash", "Petty Cash Delhi", {}),
        ("card", "HDFC Corporate Card", {"bank_name": "HDFC Bank", "account_number_last4": "9876"}),
        ("gateway", "Razorpay", {"holder_name": "Fillip Technologies"}),
    ):
        res = await admin.post(f"{BASE}/banking/accounts", json={"kind": kind, "name": name, **extra})
        assert res.status_code == 201, res.text
        body = res.json()
        assert body["kind"] == kind
        assert body["name"] == name
        assert not body["is_system"]
        assert body["version"] == 1
        assert body["books_balance"] == "0.00"
        if "ifsc" in extra:
            assert body["ifsc"] == "HDFC0001234"
        created[kind] = body

    codes = [row["code"] for row in created.values()]
    assert len(codes) == len(set(codes))
    assert created["bank"]["code"] == "1011"
    assert created["cash"]["code"] == "1001"
    assert created["card"]["code"] == "2051"
    assert created["gateway"]["code"] == "1021"

    # Full account numbers are refused.
    bad = await admin.post(
        f"{BASE}/banking/accounts",
        json={"kind": "bank", "name": "Bad", "account_number_last4": "123456789012"},
    )
    assert bad.status_code == 422

    # More than 9 bank sub-accounts never collide with 1020 (gateway template).
    for i in range(10):
        extra_bank = await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": f"Bank {i}"})
        assert extra_bank.status_code == 201, extra_bank.text
        assert extra_bank.json()["code"] != "1020"


async def test_gateway_and_card_accounts_usable_on_expenses_and_payments(admin, crm):
    card = (await admin.post(f"{BASE}/banking/accounts", json={"kind": "card", "name": "Corp Card"})).json()
    gateway = (await admin.post(f"{BASE}/banking/accounts", json={"kind": "gateway", "name": "Razorpay"})).json()

    cats = (await admin.get(f"{BASE}/expense-categories")).json()
    exp = await admin.post(
        f"{BASE}/expenses",
        json={
            "category_id": cats[0]["id"],
            "description": "Cloud bill on card",
            "expense_date": "2026-10-10",
            "amount": "1000.00",
            "tax_amount": "0.00",
            "payment_status": "paid",
            "paid_on": "2026-10-10",
            "paid_from_account_id": card["ledger_account_id"],
        },
    )
    assert exp.status_code == 201, exp.text

    # Card is a liability account: crediting it raises its balance.
    card_after = (await admin.get(f"{BASE}/banking/accounts/{card['id']}")).json()
    assert card_after["books_balance"] == "1000.00"

    # Cannot switch off a money account with a non-zero balance.
    off = await admin.patch(
        f"{BASE}/banking/accounts/{card['id']}",
        headers={"If-Match": '"1"'},
        json={"is_active": False},
    )
    assert off.status_code == 409, off.text
    assert off.json()["detail"]["code"] == "MONEY_ACCOUNT_IN_USE"

    # Record a payment into the gateway account (requires customer in FakeCrm).
    customer_id = crm.add_customer("Acme")
    pay = await admin.post(
        f"{BASE}/payments",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={
            "client_id": customer_id,
            "amount": {"amount": 500, "currency": "INR"},
            "method": "gateway",
            "received_on": "2026-10-11",
            "received_in_account_id": gateway["ledger_account_id"],
        },
    )
    assert pay.status_code == 201, pay.text
    gw_after = (await admin.get(f"{BASE}/banking/accounts/{gateway['id']}")).json()
    assert gw_after["books_balance"] == "500.00"


async def test_update_money_account_versioning_unreviewed_lock_and_tenant_isolation(admin, db_session, client_as):
    bank = (await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": "Axis Bank"})).json()

    # Missing If-Match -> 428.
    no_hdr = await admin.patch(f"{BASE}/banking/accounts/{bank['id']}", json={"bank_name": "Axis"})
    assert no_hdr.status_code == 428

    # Stale If-Match -> 412.
    stale = await admin.patch(
        f"{BASE}/banking/accounts/{bank['id']}", headers={"If-Match": '"99"'}, json={"bank_name": "Axis"}
    )
    assert stale.status_code == 412

    # Valid update bumps version.
    updated = await admin.patch(
        f"{BASE}/banking/accounts/{bank['id']}",
        headers={"If-Match": '"1"'},
        json={"bank_name": "Axis Bank Ltd", "notes": "Primary salary account"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2
    assert updated.json()["bank_name"] == "Axis Bank Ltd"

    # Cannot switch off when unreviewed statement lines exist.
    db_session.add(
        BankTransaction(
            id=uuid.uuid4(),
            organization_id=TEST_ORG_ID,
            money_account_id=uuid.UUID(bank["id"]),
            txn_date=date(2026, 10, 5),
            direction="in",
            amount=Decimal("250.00"),
            description="Test line",
            fingerprint="a" * 64,
            status="unreviewed",
        )
    )
    await db_session.commit()
    off = await admin.patch(
        f"{BASE}/banking/accounts/{bank['id']}", headers={"If-Match": '"2"'}, json={"is_active": False}
    )
    assert off.status_code == 409
    assert off.json()["detail"]["code"] == "MONEY_ACCOUNT_IN_USE"

    # Tenant isolation: another org cannot read or edit it.
    other = client_as(*permissions.ALL, org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/banking/accounts/{bank['id']}")).status_code == 404
    assert (
        await other.patch(
            f"{BASE}/banking/accounts/{bank['id']}", headers={"If-Match": '"2"'}, json={"name": "Nope"}
        )
    ).status_code == 404


async def test_default_account_cannot_be_switched_off_from_either_route(admin):
    bank = (await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": "Default HDFC"})).json()
    res = await admin.patch(f"{BASE}/settings", json={"default_money_account_id": bank["ledger_account_id"]})
    assert res.status_code == 200, res.text

    # R1.3 via /banking/accounts/{id}
    off_banking = await admin.patch(
        f"{BASE}/banking/accounts/{bank['id']}",
        headers={"If-Match": '"1"'},
        json={"is_active": False},
    )
    assert off_banking.status_code == 409, off_banking.text
    assert off_banking.json()["detail"]["code"] == "MONEY_ACCOUNT_IN_USE"

    # R1.3 via /ledger-accounts/{id}
    off_ledger = await admin.patch(
        f"{BASE}/ledger-accounts/{bank['ledger_account_id']}",
        json={"is_active": False},
    )
    assert off_ledger.status_code == 409, off_ledger.text
    assert off_ledger.json()["detail"]["code"] == "MONEY_ACCOUNT_IN_USE"


async def test_ifsc_validation_and_statement_mapping_not_editable_via_patch(admin):
    bad_ifsc = await admin.post(
        f"{BASE}/banking/accounts",
        json={"kind": "bank", "name": "Bad IFSC", "ifsc": "NOTANIFSC"},
    )
    assert bad_ifsc.status_code == 422

    bank = (await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": "Good Bank"})).json()
    # R1.6: PATCH does not accept/overwrite statement_mapping.
    patched = await admin.patch(
        f"{BASE}/banking/accounts/{bank['id']}",
        headers={"If-Match": '"1"'},
        json={"statement_mapping": {"garbage": "yes"}, "bank_name": "Updated"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["bank_name"] == "Updated"
    assert patched.json()["statement_mapping"] is None
