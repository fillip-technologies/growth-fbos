"""Webhook worker processing verified Razorpay events from webhook_inbox (Money plan step 7.5)."""
from decimal import Decimal
import hashlib
import hmac
import json
import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import settings
from dependencies import get_razorpay_client
from main import app
from models.outbox import Outbox
from models.payment import Payment
from models.payment_link import PaymentLink
from models.webhook import WebhookInbox
from services import crypto, outbox_worker, webhook_worker
from services.razorpay_client import RazorpayClient
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, FakeCrm
from tests.test_finance_flow import customer, draft, issue, pay

pytestmark = pytest.mark.asyncio


def _sign(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


@pytest.fixture
def enc_key(monkeypatch):
    key_val = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "field_encryption_key", key_val)
    crypto._fernet_for.cache_clear()
    return key_val


@pytest.fixture
def fake_rzp():
    state = {"seq": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/payment_links":
            state["seq"] += 1
            n = state["seq"]
            return httpx.Response(200, json={"id": f"plink_{n}", "short_url": f"https://rzp.io/i/l{n}", "status": "created"})
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"status": "cancelled"})
        return httpx.Response(404)

    http = httpx.AsyncClient(base_url="https://api.razorpay.com", transport=httpx.MockTransport(handler))
    client = RazorpayClient(http)
    app.dependency_overrides[get_razorpay_client] = lambda: client
    yield client
    app.dependency_overrides.pop(get_razorpay_client, None)


async def _setup_org_rzp(client: httpx.AsyncClient, *, wh_secret: str = "whsec_w1", org_id: uuid.UUID | None = None) -> str:
    headers = {"X-Organization-Id": str(org_id)} if org_id else {}
    res = await client.put(
        f"{BASE}/billing-settings/razorpay",
        headers=headers,
        json={"enabled": True, "key_id": "rzp_test_w", "key_secret": "sec_w", "webhook_secret": wh_secret},
    )
    assert res.status_code == 200, res.text
    return res.json()["company_key"]


async def _deliver_webhook(client: httpx.AsyncClient, company_key: str, secret: str, event_id: str, payload: dict) -> None:
    raw = json.dumps(payload).encode("utf-8")
    res = await client.post(
        f"{BASE}/webhooks/razorpay/{company_key}",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Event-Id": event_id,
            "X-Razorpay-Signature": _sign(raw, secret),
        },
    )
    assert res.status_code == 200, res.text


async def _payments(db_session, org_id=TEST_ORG_ID):
    return list((await db_session.execute(select(Payment).where(Payment.organization_id == org_id))).scalars().all())


async def test_payment_link_paid_records_posts_and_dedupes_payment_captured(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    company_key = await _setup_org_rzp(async_client)

    # Create a Razorpay gateway money account (phase 3).
    gw = await async_client.post(f"{BASE}/banking/accounts", json={"kind": "gateway", "name": "Razorpay"})
    assert gw.status_code == 201, gw.text
    gw_ledger_id = uuid.UUID(gw.json()["ledger_account_id"])

    inv = await issue(async_client, await draft(async_client, customer(crm, name="WH Co")))
    link = (await async_client.post(f"{BASE}/invoices/{inv['id']}/payment-link")).json()

    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_pl_paid_1",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_RZP_001", "amount": 118000, "currency": "INR", "created_at": 1766400000}},
            },
        },
    )
    # Also deliver payment.captured for the exact same Razorpay payment id -> must NOT double-record!
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_cap_001",
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_RZP_001",
                        "amount": 118000,
                        "currency": "INR",
                        "notes": {"invoice_id": inv["id"]},
                    }
                }
            },
        },
    )

    counts = await webhook_worker.process_pending_webhooks(factory)
    assert counts == {"processed": 2, "ignored": 0, "skipped": 0, "failed": 0}

    db_session.expire_all()
    pays = await _payments(db_session)
    assert len(pays) == 1
    assert pays[0].gateway == "razorpay"
    assert pays[0].gateway_payment_id == "pay_RZP_001"
    assert Decimal(str(pays[0].amount)) == Decimal("1180.00")
    assert Decimal(str(pays[0].unapplied_amount)) == Decimal("0.00")
    assert pays[0].received_in_account_id == gw_ledger_id

    inv_after = (await async_client.get(f"{BASE}/invoices/{inv['id']}")).json()
    assert inv_after["status"] == "paid"
    assert inv_after["balance_due"]["amount"] == "0.00"

    link_row = await db_session.get(PaymentLink, uuid.UUID(link["id"]))
    assert link_row.status == "paid"

    # No bogus cancel queued for the link that was just paid!
    cancels = (
        await db_session.execute(select(Outbox).where(Outbox.event_type == outbox_worker.RAZORPAY_PAYMENT_LINK_CANCEL))
    ).scalars().all()
    assert cancels == []

    # Trial balance is balanced.
    tb = (await async_client.get(f"{BASE}/trial-balance")).json()
    assert tb["total_debit"] == tb["total_credit"]


async def test_overpayment_cancelled_link_and_already_settled_invoice_keep_unapplied_advance(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    """P7R.10: never drop money paid on a cancelled link, overpaid link, or already-settled invoice."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    company_key = await _setup_org_rzp(async_client)
    cust_id = customer(crm, name="Late Pay Co")

    # 1. Overpayment on open invoice: ₹1,500 paid on ₹1,180 invoice -> ₹320 unapplied advance.
    inv1 = await issue(async_client, await draft(async_client, cust_id))
    link1 = (await async_client.post(f"{BASE}/invoices/{inv1['id']}/payment-link")).json()
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_overpay_1",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link1["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_OVER_1", "amount": 150000, "currency": "INR"}},
            },
        },
    )

    # 2. Locally cancelled link + already-paid invoice -> full ₹1,180 kept as unapplied advance.
    inv2 = await issue(async_client, await draft(async_client, cust_id))
    link2 = (await async_client.post(f"{BASE}/invoices/{inv2['id']}/payment-link")).json()
    await pay(async_client, cust_id, 1180.0, inv2["id"])
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_late_2",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link2["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_LATE_2", "amount": 118000, "currency": "INR"}},
            },
        },
    )

    counts = await webhook_worker.process_pending_webhooks(factory)
    assert counts == {"processed": 2, "ignored": 0, "skipped": 0, "failed": 0}

    db_session.expire_all()
    by_id = {p.gateway_payment_id: p for p in await _payments(db_session) if p.gateway_payment_id}
    assert Decimal(str(by_id["pay_OVER_1"].amount)) == Decimal("1500.00")
    assert Decimal(str(by_id["pay_OVER_1"].unapplied_amount)) == Decimal("320.00")
    assert Decimal(str(by_id["pay_LATE_2"].amount)) == Decimal("1180.00")
    assert Decimal(str(by_id["pay_LATE_2"].unapplied_amount)) == Decimal("1180.00")

    link2_row = await db_session.get(PaymentLink, uuid.UUID(link2["id"]))
    assert link2_row.status == "cancelled"

    tb = (await async_client.get(f"{BASE}/trial-balance")).json()
    assert tb["total_debit"] == tb["total_credit"]


async def test_disabled_company_stays_pending_then_processes_and_failures_stay_visible(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    key_a = await _setup_org_rzp(async_client, wh_secret="whsec_a", org_id=TEST_ORG_ID)
    key_b = await _setup_org_rzp(async_client, wh_secret="whsec_b", org_id=OTHER_ORG_ID)

    inv_a = await issue(async_client, await draft(async_client, customer(crm, name="Toggle Co")))
    link_a = (await async_client.post(f"{BASE}/invoices/{inv_a['id']}/payment-link")).json()

    # Disable Org A after link creation -> event accepted (200) and kept pending (P7R.2).
    assert (await async_client.put(f"{BASE}/billing-settings/razorpay", json={"enabled": False})).status_code == 200
    await _deliver_webhook(
        async_client,
        key_a,
        "whsec_a",
        "evt_disabled_1",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link_a["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_DIS_1", "amount": 118000, "currency": "INR"}},
            },
        },
    )
    assert await webhook_worker.process_pending_webhooks(factory) == {"processed": 0, "ignored": 0, "skipped": 1, "failed": 0}
    row = (await db_session.execute(select(WebhookInbox).where(WebhookInbox.provider_event_id == "evt_disabled_1"))).scalars().first()
    row_id = row.id
    assert row.status == "pending"

    # Re-enable Org A -> now processed!
    assert (await async_client.put(f"{BASE}/billing-settings/razorpay", json={"enabled": True})).status_code == 200
    assert await webhook_worker.process_pending_webhooks(factory) == {"processed": 1, "ignored": 0, "skipped": 0, "failed": 0}
    db_session.expire_all()
    assert (await db_session.get(WebhookInbox, row_id)).status == "processed"

    # Unhandled event -> ignored.
    await _deliver_webhook(async_client, key_a, "whsec_a", "evt_ign_1", {"event": "order.paid", "payload": {}})

    # Cross-org: Org B webhook claiming Org A's invoice_id -> failed (not found in Org B).
    await _deliver_webhook(
        async_client,
        key_b,
        "whsec_b",
        "evt_xorg_1",
        {
            "event": "payment.captured",
            "payload": {
                "payment": {"entity": {"id": "pay_XORG_1", "amount": 1000, "currency": "INR", "notes": {"invoice_id": inv_a["id"]}}}
            },
        },
    )

    # Bad payload (missing payment id) -> failed with last_error.
    await _deliver_webhook(
        async_client,
        key_a,
        "whsec_a",
        "evt_bad_1",
        {"event": "payment.captured", "payload": {"payment": {"entity": {"amount": 1000}}}},
    )

    # Currency mismatch: USD payment on INR invoice -> recorded as unapplied USD advance.
    await _deliver_webhook(
        async_client,
        key_a,
        "whsec_a",
        "evt_fx_1",
        {
            "event": "payment.captured",
            "payload": {
                "payment": {"entity": {"id": "pay_FX_1", "amount": 5000, "currency": "USD", "notes": {"invoice_id": inv_a["id"]}}}
            },
        },
    )

    counts = await webhook_worker.process_pending_webhooks(factory)
    assert counts == {"processed": 1, "ignored": 1, "skipped": 0, "failed": 2}

    db_session.expire_all()
    statuses = {
        r.provider_event_id: (r.status, r.last_error)
        for r in (await db_session.execute(select(WebhookInbox))).scalars().all()
    }
    assert statuses["evt_ign_1"][0] == "ignored"
    assert statuses["evt_xorg_1"][0] == "failed" and statuses["evt_xorg_1"][1]
    assert statuses["evt_bad_1"][0] == "failed" and statuses["evt_bad_1"][1]
    assert statuses["evt_fx_1"][0] == "processed"

    fx_pay = (await db_session.execute(select(Payment).where(Payment.gateway_payment_id == "pay_FX_1"))).scalars().first()
    assert fx_pay.currency == "USD"
    assert Decimal(str(fx_pay.amount)) == Decimal("50.00")
    assert Decimal(str(fx_pay.unapplied_amount)) == Decimal("50.00")


async def test_webhook_worker_defaults_off_in_config():
    assert settings.webhook_interval_seconds is None
