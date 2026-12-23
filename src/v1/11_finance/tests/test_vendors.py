"""Tests for Money's vendor master and outbox sync (step 4.2)."""
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.outbox import Outbox
from services import vendors
from services.outbox_worker import VENDOR_ASSETS_UPSERT, VENDOR_REVENUE_UPSERT
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_vendor_crud_versioning_and_outbox_sync(client_as, test_engine):
    client = client_as("finance.vendor.read", "finance.vendor.write")

    created = await client.post(f"{BASE}/vendors", json={
        "name": "Acme Hosting Pvt Ltd",
        "vendor_type": "cloud",
        "gstin": "29AABCA1234A1Z5",
        "is_msme": True,
        "udyam_no": "UDYAM-KA-01-0001234",
        "payment_terms_days": 30,
        "default_tds_section": "194J",
        "deductee_type": "company",
        "ifsc": "hdfc0001234",
        "account_last4": "4321",
        "email": "billing@acme.example",
    })
    assert created.status_code == 201, created.text
    v = created.json()
    assert v["code"] == "VND-0001"
    assert v["state_code"] == "29"
    assert v["pan"] == "AABCA1234A"
    assert v["ifsc"] == "HDFC0001234"
    assert v["version"] == 1
    assert created.headers["ETag"] == '"1"'

    # Duplicate name or code refused
    dup_name = await client.post(f"{BASE}/vendors", json={"name": "acme hosting pvt ltd"})
    assert dup_name.status_code == 409
    assert dup_name.json()["detail"]["code"] == "VENDOR_NAME_TAKEN"

    dup_code = await client.post(f"{BASE}/vendors", json={"name": "Other Vendor", "code": "VND-0001"})
    assert dup_code.status_code == 409
    assert dup_code.json()["detail"]["code"] == "VENDOR_CODE_TAKEN"

    # Update requires If-Match
    no_match = await client.patch(f"{BASE}/vendors/{v['id']}", json={"phone": "9999999999"})
    assert no_match.status_code == 428

    stale = await client.patch(
        f"{BASE}/vendors/{v['id']}",
        json={"phone": "9999999999"},
        headers={"If-Match": '"99"'},
    )
    assert stale.status_code == 412

    updated = await client.patch(
        f"{BASE}/vendors/{v['id']}",
        json={"phone": "9999999999"},
        headers={"If-Match": '"1"'},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    assert updated.headers["ETag"] == '"2"'

    # Delete marks inactive (no bills)
    deleted = await client.delete(f"{BASE}/vendors/{v['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "inactive"
    assert deleted.json()["version"] == 3

    # Outbox rows queued for create + update + deactivate (3 * 2 = 6)
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        rows = (await session.execute(select(Outbox))).scalars().all()
        assert len(rows) == 6
        event_types = {r.event_type for r in rows}
        assert event_types == {VENDOR_ASSETS_UPSERT, VENDOR_REVENUE_UPSERT}
        assert all(r.aggregate_id == uuid.UUID(v["id"]) for r in rows)


async def test_vendor_org_isolation_and_permissions(client_as):
    writer = client_as("finance.vendor.read", "finance.vendor.write")
    created = await writer.post(f"{BASE}/vendors", json={"name": "Org One Vendor"})
    assert created.status_code == 201
    vid = created.json()["id"]

    other = client_as("finance.vendor.read", "finance.vendor.write", org_id=OTHER_ORG_ID)
    listed = await other.get(f"{BASE}/vendors")
    assert listed.status_code == 200
    assert listed.json()["data"] == []
    assert (await other.get(f"{BASE}/vendors/{vid}")).status_code == 404

    reader = client_as("finance.vendor.read")
    assert (await reader.get(f"{BASE}/vendors")).status_code == 200
    assert (await reader.post(f"{BASE}/vendors", json={"name": "Nope"})).status_code == 403


async def test_renaming_to_a_name_taken_meanwhile_is_a_conflict(client_as, monkeypatch):
    """The name is taken between the check and the write, so the unique index is what refuses it."""
    client = client_as("finance.vendor.read", "finance.vendor.write")
    await client.post(f"{BASE}/vendors", json={"name": "First Vendor"})
    second = (await client.post(f"{BASE}/vendors", json={"name": "Second Vendor"})).json()

    async def nothing_taken(*args, **kwargs):
        return None

    monkeypatch.setattr(vendors, "_ensure_unique", nothing_taken)
    res = await client.patch(f"{BASE}/vendors/{second['id']}", json={"name": "First Vendor"}, headers={"If-Match": '"1"'})
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "VENDOR_NAME_TAKEN"
