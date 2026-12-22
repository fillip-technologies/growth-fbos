"""Razorpay Payment Links for open invoices (Money plan phase 7, step 7.4)."""
from decimal import Decimal
import json
import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from config import settings
from dependencies import get_razorpay_client
from main import app
from models.invoice import Invoice
from models.payment_link import PaymentLink
from services import crypto
from services.razorpay_client import RazorpayClient
from tests.conftest import BASE, OTHER_ORG_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue, key, pay

pytestmark = pytest.mark.asyncio


@pytest.fixture
def enc_key(monkeypatch):
    key_val = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "field_encryption_key", key_val)
    crypto._fernet_for.cache_clear()
    return key_val


@pytest.fixture
def fake_rzp():
    calls: list[tuple[str, str, dict | None]] = []
    state = {"seq": 0, "fail_create": None, "fail_cancel": None, "cancel_status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/v1/payment_links":
            if state["fail_create"] is not None:
                if isinstance(state["fail_create"], Exception):
                    raise state["fail_create"]
                return httpx.Response(state["fail_create"], json={"error": {"description": "Bad amount"}})
            state["seq"] += 1
            n = state["seq"]
            return httpx.Response(
                200,
                json={"id": f"plink_{n}", "short_url": f"https://rzp.io/i/link{n}", "status": "created"},
            )
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            if state["fail_cancel"] is not None:
                if isinstance(state["fail_cancel"], Exception):
                    raise state["fail_cancel"]
                return httpx.Response(state["fail_cancel"], json={"error": {"description": "Gateway error"}})
            return httpx.Response(state["cancel_status"], json={"id": request.url.path.split("/")[-2], "status": "cancelled"})
        return httpx.Response(404)

    http = httpx.AsyncClient(base_url="https://api.razorpay.com", transport=httpx.MockTransport(handler))
    client = RazorpayClient(http)
    app.dependency_overrides[get_razorpay_client] = lambda: client
    yield calls, state
    app.dependency_overrides.pop(get_razorpay_client, None)


async def _enable_rzp(client: httpx.AsyncClient):
    res = await client.put(
        f"{BASE}/billing-settings/razorpay",
        json={"enabled": True, "key_id": "rzp_test_pl", "key_secret": "sec_pl", "webhook_secret": "whsec_pl"},
    )
    assert res.status_code == 200, res.text


async def test_payment_link_lifecycle_reuse_tds_and_cross_org(async_client, db_session, crm: FakeCrm, enc_key, fake_rzp):
    calls, _ = fake_rzp
    cust_id = customer(crm, name="Link Co")
    d = await draft(async_client, cust_id)

    # Draft invoice cannot have a payment link.
    refused_draft = await async_client.post(f"{BASE}/invoices/{d['id']}/payment-link")
    assert refused_draft.status_code == 409
    assert refused_draft.json()["detail"]["code"] == "PAYMENT_LINK_NOT_ALLOWED"

    # Issued invoice without Razorpay configured -> 409 GATEWAY_NOT_CONFIGURED.
    issued = await issue(async_client, d)
    unconfigured = await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert unconfigured.status_code == 409
    assert unconfigured.json()["detail"]["code"] == "GATEWAY_NOT_CONFIGURED"

    # GET before creation returns null.
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link")).json() is None

    # Enable Razorpay and set ₹100.00 expected TDS on ₹1,180.00 invoice -> link for ₹1,080.00 (108000 paise).
    await _enable_rzp(async_client)
    inv_row = await db_session.get(Invoice, uuid.UUID(issued["id"]))
    inv_row.expected_withholding = Decimal("100.00")
    await db_session.commit()

    created = await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert created.status_code == 200, created.text
    link = created.json()
    assert link["provider_link_id"] == "plink_1"
    assert link["short_url"] == "https://rzp.io/i/link1"
    assert link["amount"] == "1080.00"
    assert link["status"] == "active"
    assert len(link["reference_id"]) <= 40

    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/v1/payment_links")
    assert body["amount"] == 108000
    assert body["currency"] == "INR"
    assert body["accept_partial"] is False
    assert body["notify"] == {"sms": False, "email": False}
    assert body["notes"]["invoice_id"] == issued["id"]

    # Calling POST again while balance is unchanged reuses the same active link.
    reused = await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert reused.status_code == 200
    assert reused.json()["provider_link_id"] == "plink_1"
    assert len(calls) == 1

    # GET returns the active link.
    got = await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert got.status_code == 200 and got.json()["id"] == link["id"]

    # Other org gets 404 on GET/POST/DELETE.
    other_headers = {"X-Organization-Id": str(OTHER_ORG_ID)}
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link", headers=other_headers)).status_code == 404
    assert (await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link", headers=other_headers)).status_code == 404
    assert (await async_client.delete(f"{BASE}/invoices/{issued['id']}/payment-link", headers=other_headers)).status_code == 404


async def test_manual_cancel_and_gateway_failure_keeps_link_active(async_client, crm: FakeCrm, enc_key, fake_rzp):
    _, state = fake_rzp
    await _enable_rzp(async_client)
    issued = await issue(async_client, await draft(async_client, customer(crm, name="Cancel Co")))
    await async_client.post(f"{BASE}/invoices/{issued['id']}/payment-link")

    # Gateway failure on manual cancel -> 502 and link stays active.
    state["fail_cancel"] = httpx.ReadTimeout("timeout")
    failed = await async_client.delete(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert failed.status_code == 502
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link")).json()["status"] == "active"

    # Successful manual cancel -> cancelled.
    state["fail_cancel"] = None
    cancelled = await async_client.delete(f"{BASE}/invoices/{issued['id']}/payment-link")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["cancel_reason"] == "manual_cancel"
    assert (await async_client.get(f"{BASE}/invoices/{issued['id']}/payment-link")).json() is None

    # Cancelling again when none active -> 404.
    assert (await async_client.delete(f"{BASE}/invoices/{issued['id']}/payment-link")).status_code == 404


async def test_auto_cancel_on_partial_payment_full_payment_credit_note_and_write_off(
    async_client, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    calls, state = fake_rzp
    await _enable_rzp(async_client)
    cust_id = customer(crm, name="AutoCancel Co")

    # 1. Partial payment cancels link; remake creates new link for remaining balance.
    inv1 = await issue(async_client, await draft(async_client, cust_id))
    assert (await async_client.post(f"{BASE}/invoices/{inv1['id']}/payment-link")).json()["amount"] == "1180.00"
    await pay(async_client, cust_id, 400.0, inv1["id"])
    assert (await async_client.get(f"{BASE}/invoices/{inv1['id']}/payment-link")).json() is None
    assert any(path == "/v1/payment_links/plink_1/cancel" for _, path, _ in calls)
    remade = (await async_client.post(f"{BASE}/invoices/{inv1['id']}/payment-link")).json()
    assert remade["provider_link_id"] == "plink_2"
    assert remade["amount"] == "780.00"

    # 2. Full payment cancels link even if Razorpay is unreachable.
    state["fail_cancel"] = httpx.ConnectError("down")
    await pay(async_client, cust_id, 780.0, inv1["id"])
    state["fail_cancel"] = None
    assert (await async_client.get(f"{BASE}/invoices/{inv1['id']}/payment-link")).json() is None
    plink2 = (await db_session.execute(select(PaymentLink).where(PaymentLink.provider_link_id == "plink_2"))).scalars().first()
    assert plink2.status == "cancelled" and plink2.cancel_reason == "paid"

    # 3. Credit note auto-cancels active link.
    inv2 = await issue(async_client, await draft(async_client, cust_id))
    await async_client.post(f"{BASE}/invoices/{inv2['id']}/payment-link")
    cn = await async_client.post(
        f"{BASE}/invoices/{inv2['id']}/credit-notes",
        json={"reason": "cancellation", "note": "cancel"},
        headers=key(),
    )
    assert cn.status_code == 201, cn.text
    assert (await async_client.get(f"{BASE}/invoices/{inv2['id']}/payment-link")).json() is None
    assert any(path == "/v1/payment_links/plink_3/cancel" for _, path, _ in calls)

    # 4. Write-off auto-cancels active link.
    inv3 = await issue(async_client, await draft(async_client, cust_id))
    await async_client.post(f"{BASE}/invoices/{inv3['id']}/payment-link")
    wo = await async_client.post(
        f"{BASE}/invoices/{inv3['id']}/write-offs",
        headers={**key(), "If-Match": f'"{inv3["version"]}"'},
        json={"amount": {"amount": 100.0, "currency": "INR"}, "reason": "Small rounding difference"},
    )
    assert wo.status_code == 201, wo.text
    assert (await async_client.get(f"{BASE}/invoices/{inv3['id']}/payment-link")).json() is None
    assert any(path == "/v1/payment_links/plink_4/cancel" for _, path, _ in calls)
