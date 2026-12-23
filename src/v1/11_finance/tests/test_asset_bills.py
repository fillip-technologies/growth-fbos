"""Tests for asset-bill lookup (Money plan step 4.12, P4-j)."""
import uuid

import pytest

from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_asset_bills_lookup(admin, client_as):
    asset_id = str(uuid.uuid4())
    vendor = (await admin.post(f"{BASE}/vendors", json={"name": "Apple India"})).json()
    bill = (await admin.post(f"{BASE}/bills", json={
        "vendor_id": vendor["id"],
        "bill_date": "2026-11-10",
        "lines": [{
            "line_kind": "asset",
            "description": "MacBook Pro",
            "quantity": 1,
            "unit_price": "150000.00",
            "asset_id": asset_id,
        }],
    })).json()

    rows = (await admin.get(f"{BASE}/internal/assets/{asset_id}/bills", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert len(rows) == 1
    assert rows[0]["bill_id"] == bill["id"]
    assert rows[0]["bill_no"] == bill["bill_no"]
    assert rows[0]["vendor_name"] == "Apple India"

    # Org isolation
    empty = (await admin.get(f"{BASE}/internal/assets/{asset_id}/bills", params={"organization_id": str(OTHER_ORG_ID)})).json()
    assert empty == []

    # Public list filter
    listed = (await admin.get(f"{BASE}/bills", params={"asset_id": asset_id})).json()["data"]
    assert [b["id"] for b in listed] == [bill["id"]]
