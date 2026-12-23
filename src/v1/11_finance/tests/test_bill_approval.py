"""Tests for bill approval through Control (step 4.6, P4-o)."""
import uuid

import pytest

import permissions
from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def _account_id(admin, key: str) -> str:
    rows = (await admin.get(f"{BASE}/ledger-accounts")).json()
    items = rows["data"] if isinstance(rows, dict) else rows
    return next(a["id"] for a in items if a.get("system_key") == key)


async def test_bill_approval_threshold_self_approval_and_reapproval(admin, client_as, control):
    # Set bill approval threshold to 5,000
    s = await admin.patch(f"{BASE}/settings", json={"bill_approval_threshold": "5000.00"})
    assert s.status_code == 200, s.text
    assert s.json()["bill_approval_threshold"] == "5000.00"

    acct = await _account_id(admin, "expense_other")
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Approvals Vendor"})).json()

    # Under threshold -> opens immediately, no Control request
    low = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "lines": [{"line_kind": "expense", "ledger_account_id": acct, "description": "Small", "quantity": 1, "unit_price": "1000.00"}],
    })
    assert low.status_code == 201
    assert low.json()["status"] == "open"
    assert len(control.raised) == 0

    # Over threshold -> awaiting_approval, Control request raised
    high = await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "lines": [{"line_kind": "expense", "ledger_account_id": acct, "description": "Big", "quantity": 1, "unit_price": "10000.00"}],
    })
    assert high.status_code == 201
    bill = high.json()
    assert bill["status"] == "awaiting_approval"
    assert len(control.raised) == 1
    assert control.raised[0]["subject_id"] == uuid.UUID(bill["id"])

    # Recorder cannot approve own bill
    self_dec = await admin.post(f"{BASE}/bills/{bill['id']}/decisions", json={"decision": "approve"})
    assert self_dec.status_code == 403
    assert self_dec.json()["detail"]["code"] == "SELF_APPROVAL_NOT_ALLOWED"

    # Another approver approves -> open
    approver = client_as(permissions.BILL_READ, permissions.BILL_APPROVE, user_id=uuid.uuid4())
    approved = await approver.post(f"{BASE}/bills/{bill['id']}/decisions", json={"decision": "approve", "comment": "OK"})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "open"

    # Editing money on an open bill above threshold sends it back for approval
    writer = client_as(*permissions.ALL)
    edited = await writer.patch(
        f"{BASE}/bills/{bill['id']}",
        headers={"If-Match": approved.headers["ETag"]},
        json={"lines": [{"line_kind": "expense", "ledger_account_id": acct, "description": "Bigger", "quantity": 1, "unit_price": "15000.00"}]},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "awaiting_approval"
    assert len(control.raised) == 2

    # Voiding withdraws the open Control request
    voided = await writer.post(f"{BASE}/bills/{bill['id']}/void", json={"reason": "Wrong vendor"})
    assert voided.status_code == 200
    assert voided.json()["status"] == "void"
    assert len(control.withdrawn) == 1
