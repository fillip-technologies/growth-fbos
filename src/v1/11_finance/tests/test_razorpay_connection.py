"""Razorpay per-company credentials, connection test, and webhook signature checks (Money plan step 7.1)."""
import hashlib
import hmac
import json

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from config import settings
from dependencies import get_razorpay_client
from main import app
from models.gateway import PaymentGatewaySettings
from models.webhook import WebhookInbox
import permissions
from services import crypto
from services.razorpay_client import RazorpayClient
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


def _sign(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


@pytest.fixture
def enc_key(monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "field_encryption_key", key)
    crypto._fernet_for.cache_clear()
    return key


@pytest.fixture
def mock_razorpay():
    calls: list[httpx.Request] = []
    state = {"status": 200, "error": None}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if state["error"] is not None:
            raise state["error"]
        return httpx.Response(state["status"], json={"entity": "collection", "count": 0, "items": []})

    http = httpx.AsyncClient(base_url="https://api.razorpay.com", transport=httpx.MockTransport(handler))
    client = RazorpayClient(http)
    app.dependency_overrides[get_razorpay_client] = lambda: client
    yield calls, state
    app.dependency_overrides.pop(get_razorpay_client, None)


async def _inbox_rows(db_session):
    return (await db_session.execute(select(WebhookInbox))).scalars().all()


async def test_settings_encrypt_secrets_never_return_them_and_require_fields_to_enable(client_as, db_session, enc_key):
    admin = client_as(permissions.GATEWAY_MANAGE)

    # Empty state before first save
    empty = await admin.get(f"{BASE}/billing-settings/razorpay")
    assert empty.status_code == 200
    assert empty.json()["enabled"] is False
    assert empty.json()["has_key_secret"] is False
    assert empty.json()["has_webhook_secret"] is False
    assert empty.json()["company_key"] is None

    # Cannot enable without key_id, key_secret and webhook_secret
    bad = await admin.put(f"{BASE}/billing-settings/razorpay", json={"enabled": True, "key_id": "rzp_test_1"})
    assert bad.status_code == 422

    # Save disabled with partial fields, then enable with secrets
    saved = await admin.put(
        f"{BASE}/billing-settings/razorpay",
        json={
            "enabled": True,
            "key_id": "rzp_test_abc",
            "key_secret": "super_secret_key",
            "webhook_secret": "super_webhook_secret",
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["enabled"] is True
    assert body["key_id"] == "rzp_test_abc"
    assert body["has_key_secret"] is True
    assert body["has_webhook_secret"] is True
    assert body["company_key"]
    assert body["webhook_path"] == f"/api/finance/v1/webhooks/razorpay/{body['company_key']}"
    assert "super_secret_key" not in saved.text
    assert "super_webhook_secret" not in saved.text
    assert "encrypted" not in saved.text

    # Stored ciphertext is encrypted at rest
    row = (await db_session.execute(select(PaymentGatewaySettings))).scalars().first()
    assert row is not None
    assert row.key_secret_encrypted != "super_secret_key"
    assert row.webhook_secret_encrypted != "super_webhook_secret"
    assert crypto.decrypt(row.key_secret_encrypted) == "super_secret_key"
    assert crypto.decrypt(row.webhook_secret_encrypted) == "super_webhook_secret"

    # GET never returns secrets
    fetched = await admin.get(f"{BASE}/billing-settings/razorpay")
    assert fetched.status_code == 200
    assert "super_secret_key" not in fetched.text
    assert "super_webhook_secret" not in fetched.text
    assert fetched.json()["company_key"] == body["company_key"]

    # Omitting secrets keeps stored values
    updated = await admin.put(f"{BASE}/billing-settings/razorpay", json={"key_id": "rzp_test_xyz"})
    assert updated.status_code == 200
    assert updated.json()["key_id"] == "rzp_test_xyz"
    assert updated.json()["has_key_secret"] is True
    assert updated.json()["has_webhook_secret"] is True
    assert updated.json()["company_key"] == body["company_key"]

    # Clearing secret while disabled works
    cleared = await admin.put(f"{BASE}/billing-settings/razorpay", json={"enabled": False, "key_secret": ""})
    assert cleared.status_code == 200
    assert cleared.json()["has_key_secret"] is False


async def test_missing_encryption_key_returns_503(client_as, monkeypatch):
    monkeypatch.setattr(settings, "field_encryption_key", "")
    crypto._fernet_for.cache_clear()
    admin = client_as(permissions.GATEWAY_MANAGE)
    res = await admin.put(
        f"{BASE}/billing-settings/razorpay",
        json={"key_id": "rzp_test_1", "key_secret": "sec", "webhook_secret": "whsec"},
    )
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"


async def test_connection_test_statuses_and_no_secret_leak(client_as, enc_key, mock_razorpay):
    calls, state = mock_razorpay
    admin = client_as(permissions.GATEWAY_MANAGE)

    # Not configured yet
    missing = await admin.post(f"{BASE}/billing-settings/razorpay/test")
    assert missing.status_code == 422

    await admin.put(
        f"{BASE}/billing-settings/razorpay",
        json={"enabled": True, "key_id": "rzp_test_ok", "key_secret": "my_secret_value", "webhook_secret": "wh_sec"},
    )

    # 200 OK
    ok_res = await admin.post(f"{BASE}/billing-settings/razorpay/test")
    assert ok_res.status_code == 200
    assert ok_res.json()["ok"] is True
    assert ok_res.json()["status"] == "ok"
    assert "my_secret_value" not in ok_res.text
    assert len(calls) == 1
    assert calls[0].url.path == "/v1/orders"
    assert calls[0].url.params["count"] == "1"
    assert calls[0].headers["authorization"].startswith("Basic ")

    # 401 rejected credentials
    state["status"] = 401
    bad_res = await admin.post(f"{BASE}/billing-settings/razorpay/test")
    assert bad_res.status_code == 200
    assert bad_res.json()["ok"] is False
    assert bad_res.json()["status"] == "failed"
    assert "my_secret_value" not in bad_res.text

    # Timeout
    state["error"] = httpx.ReadTimeout("boom")
    to_res = await admin.post(f"{BASE}/billing-settings/razorpay/test")
    assert to_res.status_code == 200
    assert to_res.json()["ok"] is False
    assert "in time" in to_res.json()["message"]

    cfg = await admin.get(f"{BASE}/billing-settings/razorpay")
    assert cfg.json()["last_test_status"] == "failed"
    assert cfg.json()["last_tested_at"] is not None


async def test_webhook_signature_checks_raw_body_and_cross_org_isolation(client_as, db_session, enc_key, monkeypatch):
    # Org A connection
    admin_a = client_as(permissions.GATEWAY_MANAGE, org_id=TEST_ORG_ID)
    cfg_a = (
        await admin_a.put(
            f"{BASE}/billing-settings/razorpay",
            json={"enabled": True, "key_id": "rzp_a", "key_secret": "sec_a", "webhook_secret": "whsec_org_a"},
        )
    ).json()
    key_a = cfg_a["company_key"]

    # Org B connection (cannot see Org A's config)
    admin_b = client_as(permissions.GATEWAY_MANAGE, org_id=OTHER_ORG_ID)
    other_get = await admin_b.get(f"{BASE}/billing-settings/razorpay")
    assert other_get.json()["company_key"] is None
    await admin_b.put(
        f"{BASE}/billing-settings/razorpay",
        json={"enabled": True, "key_id": "rzp_b", "key_secret": "sec_b", "webhook_secret": "whsec_org_b"},
    )

    # Raw body with deliberate non-canonical spacing
    raw_body = b'{ "event" : "payment.captured", "id" : "evt_raw_1", "payload" : {} }'
    canonical_body = json.dumps(json.loads(raw_body.decode())).encode("utf-8")

    # 1. Unsigned on per-company route -> 400, nothing stored
    r = await admin_a.post(f"{BASE}/webhooks/razorpay/{key_a}", content=raw_body, headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "INVALID_SIGNATURE"

    # 2. Wrong signature (signed with Org B's secret) -> 400, nothing stored
    r = await admin_a.post(
        f"{BASE}/webhooks/razorpay/{key_a}",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(raw_body, "whsec_org_b")},
    )
    assert r.status_code == 400

    # 3. Signature computed over re-serialized JSON instead of raw bytes -> 400, nothing stored
    r = await admin_a.post(
        f"{BASE}/webhooks/razorpay/{key_a}",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(canonical_body, "whsec_org_a")},
    )
    assert r.status_code == 400

    # 4. Unknown company key -> 400 INVALID_SIGNATURE, nothing stored
    r = await admin_a.post(
        f"{BASE}/webhooks/razorpay/does_not_exist",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(raw_body, "whsec_org_a")},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "INVALID_SIGNATURE"

    # 5. Legacy unscoped route refuses unsigned AND signed calls with 400
    r = await admin_a.post(f"{BASE}/webhooks/razorpay", content=raw_body, headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    r = await admin_a.post(
        f"{BASE}/webhooks/razorpay",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(raw_body, "whsec_org_a")},
    )
    assert r.status_code == 400
    assert await _inbox_rows(db_session) == []

    # 6. Malformed JSON with valid signature -> 400 VALIDATION_ERROR, nothing stored
    bad_json = b"{not-json"
    r = await admin_a.post(
        f"{BASE}/webhooks/razorpay/{key_a}",
        content=bad_json,
        headers={"Content-Type": "application/json", "X-Razorpay-Signature": _sign(bad_json, "whsec_org_a")},
    )
    assert r.status_code == 400 or r.status_code == 422
    assert await _inbox_rows(db_session) == []

    # 7. Valid signature on exact raw bytes -> 200, stored with Org A's organization_id
    r = await admin_a.post(
        f"{BASE}/webhooks/razorpay/{key_a}",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": _sign(raw_body, "whsec_org_a"),
            "X-Razorpay-Event-Id": "evt_raw_1",
        },
    )
    assert r.status_code == 200, r.text
    rows = await _inbox_rows(db_session)
    assert len(rows) == 1
    assert rows[0].organization_id == TEST_ORG_ID
    assert rows[0].status == "pending"
    assert rows[0].provider_event_id == "evt_raw_1"

    # 8. Two distinct events without event id use raw-body hash and do not collide
    b1 = b'{"event":"payment.captured","seq":1}'
    b2 = b'{"event":"payment.captured","seq":2}'
    assert (await admin_a.post(f"{BASE}/webhooks/razorpay/{key_a}", content=b1, headers={"X-Razorpay-Signature": _sign(b1, "whsec_org_a")})).status_code == 200
    assert (await admin_a.post(f"{BASE}/webhooks/razorpay/{key_a}", content=b2, headers={"X-Razorpay-Signature": _sign(b2, "whsec_org_a")})).status_code == 200
    assert len(await _inbox_rows(db_session)) == 3

    # 9. Wrong encryption key on server -> 503 ENCRYPTION_UNAVAILABLE, nothing stored
    monkeypatch.setattr(settings, "field_encryption_key", Fernet.generate_key().decode("ascii"))
    crypto._fernet_for.cache_clear()
    b3 = b'{"event":"payment.captured","seq":3}'
    r = await admin_a.post(f"{BASE}/webhooks/razorpay/{key_a}", content=b3, headers={"X-Razorpay-Signature": _sign(b3, "whsec_org_a")})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "ENCRYPTION_UNAVAILABLE"
    assert len(await _inbox_rows(db_session)) == 3

    # 10. Disabled connection -> 400 GATEWAY_DISABLED, nothing stored
    monkeypatch.setattr(settings, "field_encryption_key", enc_key)
    crypto._fernet_for.cache_clear()
    admin_a_again = client_as(permissions.GATEWAY_MANAGE, org_id=TEST_ORG_ID)
    assert (await admin_a_again.put(f"{BASE}/billing-settings/razorpay", json={"enabled": False})).status_code == 200
    r = await admin_a_again.post(f"{BASE}/webhooks/razorpay/{key_a}", content=b3, headers={"X-Razorpay-Signature": _sign(b3, "whsec_org_a")})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "GATEWAY_DISABLED"
    assert len(await _inbox_rows(db_session)) == 3
