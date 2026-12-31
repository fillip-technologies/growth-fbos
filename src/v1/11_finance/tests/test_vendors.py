"""Tests for Money's vendor master and outbox sync (step 4.2)."""
import logging
import uuid

from cryptography.fernet import Fernet
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import settings
from models.outbox import Outbox
from models.vendor import Vendor
from services import crypto, vendors
from services.outbox_worker import VENDOR_ASSETS_UPSERT, VENDOR_REVENUE_UPSERT
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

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


@pytest.fixture
def enc_key(monkeypatch):
    key_val = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "field_encryption_key", key_val)
    crypto._fernet_for.cache_clear()
    return key_val


async def test_vendor_bank_details_encryption_reveal_and_redaction(client_as, test_engine, enc_key, caplog):
    raw_input = "0012 - 3456 7890"
    full_number = "001234567890"
    writer = client_as("finance.vendor.read", "finance.vendor.write")

    created = await writer.post(f"{BASE}/vendors", json={
        "name": "Banked Vendor",
        "bank_name": "  HDFC Bank  ",
        "account_holder_name": "  Banked Vendor Pvt Ltd  ",
        "ifsc": "hdfc0000123",
        "account_number": raw_input,
        "account_last4": "9999",  # account_number wins
    })
    assert created.status_code == 201, created.text
    body = created.json()
    vid = body["id"]
    assert body["bank_name"] == "HDFC Bank"
    assert body["account_holder_name"] == "Banked Vendor Pvt Ltd"
    assert body["ifsc"] == "HDFC0000123"
    assert body["account_last4"] == "7890"
    assert body["has_account_number"] is True
    assert full_number not in created.text
    assert "account_number_encrypted" not in body
    assert "account_number" not in body

    listed = await writer.get(f"{BASE}/vendors")
    assert listed.status_code == 200
    assert full_number not in listed.text
    assert listed.json()["data"][0]["has_account_number"] is True
    assert "account_number_encrypted" not in listed.json()["data"][0]

    fetched = await writer.get(f"{BASE}/vendors/{vid}")
    assert fetched.status_code == 200
    assert full_number not in fetched.text
    assert fetched.json()["has_account_number"] is True
    assert "account_number_encrypted" not in fetched.json()

    # DB stores ciphertext, not plaintext
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        row = await session.get(Vendor, uuid.UUID(vid))
        assert row.account_number_encrypted is not None
        assert full_number not in row.account_number_encrypted
        assert crypto.decrypt(row.account_number_encrypted) == full_number
        outbox_rows = (await session.execute(select(Outbox))).scalars().all()
        assert len(outbox_rows) == 2
        for event in outbox_rows:
            payload_text = str(event.payload)
            assert full_number not in payload_text
            assert "account_number" not in event.payload
            assert "bank_name" not in event.payload
            assert "account_holder_name" not in event.payload
            assert "ifsc" not in event.payload
            assert "account_last4" not in event.payload

    # Reveal by writer logs ids only, never the number, and sets Cache-Control: no-store
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="finance.vendors"):
        revealed = await writer.get(f"{BASE}/vendors/{vid}/account-number")
    assert revealed.status_code == 200, revealed.text
    assert revealed.json() == {"account_number": full_number}
    assert revealed.headers["Cache-Control"] == "no-store"
    assert caplog.records
    log_text = " ".join(r.getMessage() for r in caplog.records)
    assert str(TEST_USER_ID) in log_text
    assert str(TEST_ORG_ID) in log_text
    assert vid in log_text
    assert full_number not in log_text

    # Reveal allowed with finance.bill.pay alone
    payer = client_as("finance.bill.pay")
    revealed_payer = await payer.get(f"{BASE}/vendors/{vid}/account-number")
    assert revealed_payer.status_code == 200
    assert revealed_payer.json() == {"account_number": full_number}
    assert revealed_payer.headers["Cache-Control"] == "no-store"

    # VENDOR_READ alone gets 403
    reader = client_as("finance.vendor.read")
    assert (await reader.get(f"{BASE}/vendors/{vid}/account-number")).status_code == 403

    # Another org gets 404
    other_org = client_as("finance.vendor.write", "finance.bill.pay", org_id=OTHER_ORG_ID)
    assert (await other_org.get(f"{BASE}/vendors/{vid}/account-number")).status_code == 404


@pytest.mark.parametrize("bad_number", ["12345678", "1234567890123456789", "12345abcd", "१२३४५६७८९"])
async def test_vendor_account_number_validation(client_as, enc_key, bad_number):
    writer = client_as("finance.vendor.read", "finance.vendor.write")
    res = await writer.post(f"{BASE}/vendors", json={"name": "Bad Num Co", "account_number": bad_number})
    assert res.status_code == 422, res.text
    assert "Account number must be 9 to 18 digits" in res.text


async def test_vendor_account_number_update_cases_and_missing(client_as, test_engine, enc_key):
    writer = client_as("finance.vendor.read", "finance.vendor.write")

    # Vendor with only last4 saved -> reveal is 404 VENDOR_ACCOUNT_NUMBER_MISSING
    legacy = await writer.post(f"{BASE}/vendors", json={"name": "Legacy Vendor", "account_last4": "4321"})
    assert legacy.status_code == 201
    assert legacy.json()["has_account_number"] is False
    missing = await writer.get(f"{BASE}/vendors/{legacy.json()['id']}/account-number")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "VENDOR_ACCOUNT_NUMBER_MISSING"
    assert missing.json()["detail"]["message"] == "No full account number is saved for this vendor"

    # Create with full number
    first = "111122223333"
    second = "444455556666"
    created = await writer.post(f"{BASE}/vendors", json={"name": "Update Vendor", "account_number": first})
    assert created.status_code == 201
    vid = created.json()["id"]
    ver = created.json()["version"]

    # Omit account_number -> keeps full number
    omitted = await writer.patch(f"{BASE}/vendors/{vid}", json={"phone": "9876543210"}, headers={"If-Match": f'"{ver}"'})
    assert omitted.status_code == 200
    ver = omitted.json()["version"]
    assert omitted.json()["has_account_number"] is True
    assert omitted.json()["account_last4"] == "3333"
    assert (await writer.get(f"{BASE}/vendors/{vid}/account-number")).json() == {"account_number": first}

    # Older client sends same account_last4 -> keeps full number
    same_last4 = await writer.patch(f"{BASE}/vendors/{vid}", json={"account_last4": "3333"}, headers={"If-Match": f'"{ver}"'})
    assert same_last4.status_code == 200
    ver = same_last4.json()["version"]
    assert same_last4.json()["has_account_number"] is True
    assert (await writer.get(f"{BASE}/vendors/{vid}/account-number")).json() == {"account_number": first}

    # Replace account_number -> updates encrypted value and last4
    replaced = await writer.patch(
        f"{BASE}/vendors/{vid}",
        json={"account_number": f"  {second[:4]}-{second[4:8]} {second[8:]}  "},
        headers={"If-Match": f'"{ver}"'},
    )
    assert replaced.status_code == 200
    ver = replaced.json()["version"]
    assert replaced.json()["account_last4"] == "6666"
    assert replaced.json()["has_account_number"] is True
    assert second not in replaced.text
    assert (await writer.get(f"{BASE}/vendors/{vid}/account-number")).json() == {"account_number": second}

    # Older client sends different account_last4 -> saves new last4 and clears encrypted number
    diff_last4 = await writer.patch(f"{BASE}/vendors/{vid}", json={"account_last4": "8888"}, headers={"If-Match": f'"{ver}"'})
    assert diff_last4.status_code == 200
    ver = diff_last4.json()["version"]
    assert diff_last4.json()["account_last4"] == "8888"
    assert diff_last4.json()["has_account_number"] is False
    assert (await writer.get(f"{BASE}/vendors/{vid}/account-number")).status_code == 404

    # Set a full number again, then explicitly clear with account_number: null
    restored = await writer.patch(f"{BASE}/vendors/{vid}", json={"account_number": first}, headers={"If-Match": f'"{ver}"'})
    assert restored.status_code == 200
    ver = restored.json()["version"]
    assert restored.json()["has_account_number"] is True

    cleared = await writer.patch(f"{BASE}/vendors/{vid}", json={"account_number": None}, headers={"If-Match": f'"{ver}"'})
    assert cleared.status_code == 200
    assert cleared.json()["has_account_number"] is False
    assert cleared.json()["account_last4"] is None
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        row = await session.get(Vendor, uuid.UUID(vid))
        assert row.account_number_encrypted is None
        assert row.account_last4 is None


async def test_vendor_missing_encryption_key_returns_503_and_changes_nothing(client_as, monkeypatch):
    writer = client_as("finance.vendor.read", "finance.vendor.write")
    created = await writer.post(f"{BASE}/vendors", json={"name": "No Key Vendor", "phone": "1111111111"})
    assert created.status_code == 201
    vid = created.json()["id"]

    monkeypatch.setattr(settings, "field_encryption_key", "")
    crypto._fernet_for.cache_clear()

    # Create with account_number -> 503
    bad_create = await writer.post(f"{BASE}/vendors", json={"name": "Blocked Vendor", "account_number": "1234567890"})
    assert bad_create.status_code == 503
    assert bad_create.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"

    # Update with account_number AND phone -> 503 and phone/version unchanged
    bad_update = await writer.patch(
        f"{BASE}/vendors/{vid}",
        json={"phone": "2222222222", "account_number": "1234567890"},
        headers={"If-Match": '"1"'},
    )
    assert bad_update.status_code == 503
    assert bad_update.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"

    after = (await writer.get(f"{BASE}/vendors/{vid}")).json()
    assert after["phone"] == "1111111111"
    assert after["version"] == 1
    assert after["has_account_number"] is False
    assert after["account_last4"] is None
