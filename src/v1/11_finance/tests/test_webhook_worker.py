"""Webhook worker processing verified Razorpay events from webhook_inbox (Money plan steps 7.5 & 7.5R)."""
from datetime import datetime, timedelta, timezone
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
from exceptions import PeriodClosedError
from main import app
from models.outbox import Outbox
from models.payment import Payment
from models.payment_link import PaymentLink
from models.webhook import WebhookInbox
from services import crypto, outbox_worker, webhook_worker
from services.payment_service import PaymentService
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
    assert counts == {"processed": 2, "ignored": 0, "deferred": 0, "skipped": 0, "failed": 0}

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

    cancels = (
        await db_session.execute(select(Outbox).where(Outbox.event_type == outbox_worker.RAZORPAY_PAYMENT_LINK_CANCEL))
    ).scalars().all()
    assert cancels == []

    tb = (await async_client.get(f"{BASE}/trial-balance")).json()
    assert tb["total_debit"] == tb["total_credit"]


async def test_overpayment_cancelled_link_and_already_settled_invoice_keep_unapplied_advance(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    """P7R.10: never drop money paid on a cancelled link, overpaid link, or already-settled invoice."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    company_key = await _setup_org_rzp(async_client)
    cust_id = customer(crm, name="Late Pay Co")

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
    assert counts == {"processed": 2, "ignored": 0, "deferred": 0, "skipped": 0, "failed": 0}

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


async def test_disabled_company_does_not_block_enabled_company(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    """P7R.11: 60 older pending events of a disabled company must not block an enabled company."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    await _setup_org_rzp(async_client, wh_secret="whsec_dis", org_id=OTHER_ORG_ID)
    assert (
        await async_client.put(
            f"{BASE}/billing-settings/razorpay",
            headers={"X-Organization-Id": str(OTHER_ORG_ID)},
            json={"enabled": False},
        )
    ).status_code == 200

    base_time = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)
    for i in range(60):
        db_session.add(
            WebhookInbox(
                organization_id=OTHER_ORG_ID,
                provider="razorpay",
                provider_event_id=f"evt_dis_bulk_{i}",
                event_type="payment_link.paid",
                payload={"event": "payment_link.paid", "payload": {}},
                received_at=base_time + timedelta(seconds=i),
                status="pending",
            )
        )
    await db_session.commit()

    key_a = await _setup_org_rzp(async_client, wh_secret="whsec_a", org_id=TEST_ORG_ID)
    inv_a = await issue(async_client, await draft(async_client, customer(crm, name="Unblocked Co")))
    link_a = (await async_client.post(f"{BASE}/invoices/{inv_a['id']}/payment-link")).json()
    await _deliver_webhook(
        async_client,
        key_a,
        "whsec_a",
        "evt_en_after_60",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link_a["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_EN_1", "amount": 118000, "currency": "INR"}},
            },
        },
    )

    # First sweep must process the enabled company immediately!
    counts = await webhook_worker.process_pending_webhooks(factory)
    assert counts == {"processed": 1, "ignored": 0, "deferred": 0, "skipped": 0, "failed": 0}
    db_session.expire_all()
    assert (await async_client.get(f"{BASE}/invoices/{inv_a['id']}")).json()["status"] == "paid"


async def test_unmatched_payment_captured_is_ignored_in_both_arrival_orders(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp
):
    """P7R.13: unmatched payment.captured is marked ignored (no failed noise) in both arrival orders."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    company_key = await _setup_org_rzp(async_client)
    cust_id = customer(crm, name="Order Co")

    # Order A: payment.captured (no link, no invoice_id note) arrives FIRST, then payment_link.paid.
    inv1 = await issue(async_client, await draft(async_client, cust_id))
    link1 = (await async_client.post(f"{BASE}/invoices/{inv1['id']}/payment-link")).json()
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_cap_first",
        {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_ORD_1", "amount": 118000, "currency": "INR"}}}},
    )
    assert (await webhook_worker.process_pending_webhooks(factory))["ignored"] == 1
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_link_second",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link1["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_ORD_1", "amount": 118000, "currency": "INR"}},
            },
        },
    )
    assert (await webhook_worker.process_pending_webhooks(factory))["processed"] == 1

    # Order B: payment_link.paid arrives FIRST, then unmatched payment.captured (different event id).
    inv2 = await issue(async_client, await draft(async_client, cust_id))
    link2 = (await async_client.post(f"{BASE}/invoices/{inv2['id']}/payment-link")).json()
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_link_first",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link2["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_ORD_2", "amount": 118000, "currency": "INR"}},
            },
        },
    )
    await _deliver_webhook(
        async_client,
        company_key,
        "whsec_w1",
        "evt_cap_second",
        {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_ORD_2_UNMATCHED", "amount": 118000, "currency": "INR"}}}},
    )
    counts = await webhook_worker.process_pending_webhooks(factory)
    assert counts == {"processed": 1, "ignored": 1, "deferred": 0, "skipped": 0, "failed": 0}

    events_res = await async_client.get(f"{BASE}/billing-settings/razorpay/events")
    assert events_res.status_code == 200
    assert events_res.json()["failed_count"] == 0


async def test_transient_retry_backoff_max_attempts_and_events_api(
    async_client, test_engine, db_session, crm: FakeCrm, enc_key, fake_rzp, monkeypatch
):
    """P7R.12: transient errors retry with backoff up to 10 attempts; bad payload fails at once;
    GET /billing-settings/razorpay/events and POST .../retry are org-scoped and work end to end."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    key_a = await _setup_org_rzp(async_client, wh_secret="whsec_a", org_id=TEST_ORG_ID)
    await _setup_org_rzp(async_client, wh_secret="whsec_b", org_id=OTHER_ORG_ID)

    inv = await issue(async_client, await draft(async_client, customer(crm, name="Retry Co")))
    link = (await async_client.post(f"{BASE}/invoices/{inv['id']}/payment-link")).json()

    # 1. Bad payload fails immediately on attempt 1.
    await _deliver_webhook(
        async_client, key_a, "whsec_a", "evt_bad_imm", {"event": "payment_link.paid", "payload": {"payment": {"entity": {"amount": 1000}}}}
    )
    assert (await webhook_worker.process_pending_webhooks(factory))["failed"] == 1

    # 2. Transient error (PeriodClosedError) defers with exponential backoff, fails after 10 attempts.
    await _deliver_webhook(
        async_client,
        key_a,
        "whsec_a",
        "evt_transient_1",
        {
            "event": "payment_link.paid",
            "payload": {
                "payment_link": {"entity": {"id": link["provider_link_id"], "currency": "INR"}},
                "payment": {"entity": {"id": "pay_TR_1", "amount": 118000, "currency": "INR"}},
            },
        },
    )
    real_record = PaymentService.record_payment

    async def closed_period(*args, **kwargs):
        raise PeriodClosedError("Dec 2026")

    monkeypatch.setattr(PaymentService, "record_payment", closed_period)
    t = datetime.now(timezone.utc).replace(tzinfo=None)
    for attempt in range(1, webhook_worker.MAX_ATTEMPTS):
        c = await webhook_worker.process_pending_webhooks(factory, now=t)
        assert c == {"processed": 0, "ignored": 0, "deferred": 1, "skipped": 0, "failed": 0}, attempt
        db_session.expire_all()
        ev = (await db_session.execute(select(WebhookInbox).where(WebhookInbox.provider_event_id == "evt_transient_1"))).scalars().first()
        assert ev.status == "pending" and ev.attempts == attempt
        assert ev.next_attempt_at is not None and ev.next_attempt_at > t
        t = ev.next_attempt_at

    # 10th attempt marks failed permanently.
    c_final = await webhook_worker.process_pending_webhooks(factory, now=t)
    assert c_final == {"processed": 0, "ignored": 0, "deferred": 0, "skipped": 0, "failed": 1}
    db_session.expire_all()

    # Check events list API (scoped to Org A, failed_count = 2).
    listed = await async_client.get(f"{BASE}/billing-settings/razorpay/events", params={"status": "failed"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["failed_count"] == 2
    by_eid = {e["provider_event_id"]: e for e in listed.json()["data"]}
    assert by_eid["evt_transient_1"]["attempts"] == webhook_worker.MAX_ATTEMPTS
    assert by_eid["evt_transient_1"]["amount"] == "1180.00"
    assert by_eid["evt_transient_1"]["invoice_no"] == inv["invoice_no"]
    assert by_eid["evt_transient_1"]["payment_id"] == "pay_TR_1"

    # Org B cannot see or retry Org A's failed event.
    other_headers = {"X-Organization-Id": str(OTHER_ORG_ID)}
    assert (await async_client.get(f"{BASE}/billing-settings/razorpay/events", headers=other_headers)).json()["failed_count"] == 0
    assert (
        await async_client.post(
            f"{BASE}/billing-settings/razorpay/events/{by_eid['evt_transient_1']['id']}/retry",
            headers=other_headers,
        )
    ).status_code == 404

    # Manual retry after month reopens succeeds!
    monkeypatch.setattr(PaymentService, "record_payment", real_record)
    retried = await async_client.post(f"{BASE}/billing-settings/razorpay/events/{by_eid['evt_transient_1']['id']}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "pending" and retried.json()["attempts"] == 0

    # Retrying a non-failed event returns 409.
    assert (
        await async_client.post(f"{BASE}/billing-settings/razorpay/events/{by_eid['evt_transient_1']['id']}/retry")
    ).status_code == 409

    assert (await webhook_worker.process_pending_webhooks(factory, now=t))["processed"] == 1
    assert (await async_client.get(f"{BASE}/invoices/{inv['id']}")).json()["status"] == "paid"


async def test_webhook_worker_defaults_off_in_config():
    assert settings.webhook_interval_seconds is None
    assert webhook_worker._retry_delay(1) == timedelta(seconds=60)
    assert webhook_worker._retry_delay(2) == timedelta(seconds=120)
    assert webhook_worker._retry_delay(20) == timedelta(seconds=6 * 3600)
